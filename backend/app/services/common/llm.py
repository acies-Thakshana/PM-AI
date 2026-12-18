"""The one LLM client: Amazon Bedrock, via the Converse API.

Every LLM call in the app -- Planner, Feature Agent, Analysis Agent, Drilldown, Audit,
Overall Analysis, Report summary -- goes through `chat_text` / `chat_json` here. Converse
gives one request/response shape for every Bedrock model, so swapping a model is just
changing the id in config.MODEL_BY_CALL (or a `MODEL_<CALL_NAME>` env var).

Compared with the OpenAI-style client this replaces:
  * there is no `response_format=json_object` mode, so JSON-returning prompts rely on the
    prompt text plus `strip_json_fence` (models often wrap JSON in ```json fences);
  * usage comes back as `usage.inputTokens / outputTokens / totalTokens`.

Prompts: `system_prompt(name, fallback, **vars)` returns the Bedrock Prompt Management text
for `name` when one is configured (BEDROCK_PROMPT_IDS), else `fallback` -- the text that
lives in the source. Any lookup failure also falls back, so a Prompt Management outage can
never take the app down.
"""
from __future__ import annotations

import json
import logging
import random
import re
import threading
import time

from app import config
from app.config import (
    BEDROCK_PROMPT_IDS,
    DEFAULT_MAX_TOKENS,
    LLM_MODEL,
    NOVA_MAX_OUTPUT_TOKENS,
    GROQ_API_KEY,
    GROQ_MODEL,
    OPENROUTER_API_KEY,
    OPENROUTER_MODEL,
    PROMPT_CACHE_SECONDS,
    PROMPTS_BEDROCK_ONLY,
    model_for,
    uses_groq,
    uses_openrouter,
)
from app.services.common import aws_clients, circuit_breaker, prompt_files, token_usage

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- fences
_JSON_FENCE = re.compile(r"^```[a-zA-Z]*\s*(.*?)\s*```$", re.DOTALL)
_CODE_FENCE = re.compile(r"^```[a-zA-Z0-9_+-]*\s*\n?(.*?)\n?```\s*$", re.DOTALL)


_ANY_FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\s*(.*?)```", re.DOTALL)


_MAX_JSON_START_TRIES = 5  # prose can hold stray braces; never scan a whole answer for a place to start


def _first_json_value(text: str) -> str | None:
    """The first complete JSON object or array in `text`, with whatever follows it (a second object, a closing
    sentence) left out. None when no JSON value can be read from it."""
    decoder = json.JSONDecoder()
    tries = 0
    for match in re.finditer(r"[{\[]", text):
        try:
            _, end = decoder.raw_decode(text, match.start())
        except ValueError:
            tries += 1
            if tries >= _MAX_JSON_START_TRIES:
                break
            continue
        return text[match.start() : end]
    return None


def strip_json_fence(text: str) -> str:
    """Models such as Claude often wrap JSON in ```json fences -- and sometimes add a sentence
    before or after it ("Here is the plan: ..."), or a second JSON object after the first. Return the first
    complete JSON value in all of those cases; text that is not recognisably JSON is returned unchanged
    (the caller's json.loads reports it)."""
    t = (text or "").strip()
    m = _JSON_FENCE.match(t)
    if m:
        inner = m.group(1).strip()
        return _first_json_value(inner) or inner
    if t[:1] in ("{", "["):
        try:
            json.loads(t)
            return t
        except ValueError:
            pass
    for block in _ANY_FENCE.findall(t):  # a fenced block with prose around it
        block = block.strip()
        if block[:1] in ("{", "["):
            return _first_json_value(block) or block
    return _first_json_value(t) or t


def strip_code_fence(text: str) -> str:
    """Same for code answers (```python ... ```), including a fenced block surrounded by prose."""
    t = (text or "").strip()
    m = _CODE_FENCE.match(t)
    if m:
        return m.group(1).strip()
    m = _ANY_FENCE.search(t)
    return m.group(1).strip() if m else t


# --------------------------------------------------------------------------- Converse
# Models that rejected a temperature setting (filled in at runtime; see _converse).
_NO_TEMPERATURE: set[str] = set()


class LLMError(RuntimeError):
    """The model call succeeded at the API level but its answer is unusable (blocked by a
    content filter / guardrail, or cut off mid-JSON)."""


_BEDROCK_RETRYABLE_CODES = {
    "ThrottlingException",
    "TooManyRequestsException",
    "ServiceUnavailableException",
    "InternalServerException",
    "ModelTimeoutException",
    "RequestLimitExceeded",
}
_HTTP_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}


def _backoff_sleep(attempt: int, base: float, max_s: float, retry_after: float | None = None) -> float:
    """Sleep for jittered exponential backoff (or Retry-After + small jitter) and return wait seconds."""
    if retry_after is not None:
        wait = min(max_s, max(0.0, retry_after) + random.uniform(0, min(1.0, max(0.0, base))))
    else:
        cap = min(max_s, max(0.0, base) * (2 ** attempt))
        wait = random.uniform(0, max(0.0, cap))
    time.sleep(wait)
    return wait


def _parse_retry_after(headers) -> float | None:
    raw = headers.get("retry-after") if headers else None
    if not raw:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val >= 0 else None


def _is_retryable_bedrock(exc: BaseException) -> bool:
    """True only for transient Bedrock throttling, 5xx, and connection/timeout errors."""
    from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError, ReadTimeoutError

    if isinstance(exc, (EndpointConnectionError, ConnectTimeoutError, ReadTimeoutError)):
        return True
    if isinstance(exc, ClientError):
        code = (exc.response.get("Error") or {}).get("Code", "")
        status = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        return code in _BEDROCK_RETRYABLE_CODES or status in _HTTP_RETRYABLE_STATUSES
    return False


def _groq(system_prompt: str, user_prompt: str, temperature: float, max_tokens: int, call_name: str) -> tuple[str, str | None]:
    """One Groq chat-completions call (OpenAI-compatible). Returns (text, stopReason) like _converse."""
    import requests

    body = {
        "model": GROQ_MODEL,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    started = time.monotonic()
    max_attempts = max(config.LLM_RETRY_ATTEMPTS, 4)
    response = None
    # The free tier limits tokens per minute and says how long to wait ("try again in 21.4s"): wait that
    # long and retry rather than failing the step. Also retry transient 5xx and network/timeout errors.
    for attempt in range(max_attempts):
        try:
            response = requests.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json=body,
                timeout=120,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt + 1 < max_attempts:
                wait_s = _backoff_sleep(attempt, config.LLM_RETRY_BASE_SECONDS, config.LLM_RETRY_MAX_SECONDS)
                log.warning(
                    "%s: Groq network error on attempt %d/%d; retried after %.2fs: %s",
                    call_name, attempt + 1, max_attempts, wait_s, exc,
                )
                continue
            circuit_breaker.record_failure("groq", str(exc))
            raise LLMError(f"{call_name}: Groq request failed: {exc}") from exc

        if response.status_code == 429 and attempt + 1 < max_attempts:
            found = re.search(r"try again in ([0-9.]+)s", response.text)
            base_wait = float(found.group(1)) + 1 if found else (_parse_retry_after(response.headers) or 10.0)
            wait = min(base_wait + random.uniform(0, 1.0), 60.0)
            log.warning(
                "%s: Groq rate limit (attempt %d/%d), retrying in %.1fs",
                call_name, attempt + 1, max_attempts, wait,
            )
            time.sleep(wait)
            continue
        if response.status_code in {500, 502, 503, 504} and attempt + 1 < max_attempts:
            wait_s = _backoff_sleep(
                attempt,
                config.LLM_RETRY_BASE_SECONDS,
                config.LLM_RETRY_MAX_SECONDS,
                retry_after=_parse_retry_after(response.headers),
            )
            log.warning(
                "%s: Groq %s on attempt %d/%d; retried after %.2fs",
                call_name, response.status_code, attempt + 1, max_attempts, wait_s,
            )
            continue
        break

    assert response is not None
    if response.status_code != 200:
        if response.status_code in _HTTP_RETRYABLE_STATUSES:
            circuit_breaker.record_failure("groq", f"HTTP {response.status_code}")
        raise LLMError(f"{call_name}: Groq returned {response.status_code}: {response.text[:300]}")
    circuit_breaker.record_success("groq")
    data = response.json()
    usage = data.get("usage") or {}
    latency_ms = int((time.monotonic() - started) * 1000)
    token_usage.record(call_name, GROQ_MODEL, {
        "inputTokens": usage.get("prompt_tokens", 0), "outputTokens": usage.get("completion_tokens", 0),
        "totalTokens": usage.get("total_tokens", 0),
    }, latency_ms=latency_ms)
    choice = (data.get("choices") or [{}])[0]
    stop = "max_tokens" if choice.get("finish_reason") == "length" else choice.get("finish_reason")
    return (choice.get("message") or {}).get("content") or "", stop


def _openrouter(system_prompt: str, user_prompt: str, temperature: float, max_tokens: int, call_name: str) -> tuple[str, str | None]:
    """One OpenRouter chat-completions call (OpenAI-compatible). Returns (text, stopReason) like _converse."""
    import requests

    body = {
        "model": OPENROUTER_MODEL,
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_prompt}],
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    started = time.monotonic()
    max_attempts = max(config.LLM_RETRY_ATTEMPTS, 1)
    response = None
    for attempt in range(max_attempts):
        try:
            response = requests.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}", "X-Title": "Program Manager AI"},
                json=body,
                timeout=90,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            if attempt + 1 < max_attempts:
                wait_s = _backoff_sleep(attempt, config.LLM_RETRY_BASE_SECONDS, config.LLM_RETRY_MAX_SECONDS)
                log.warning(
                    "%s: OpenRouter network error on attempt %d/%d; retried after %.2fs: %s",
                    call_name, attempt + 1, max_attempts, wait_s, exc,
                )
                continue
            circuit_breaker.record_failure("openrouter", str(exc))
            raise LLMError(f"{call_name}: OpenRouter request failed: {exc}") from exc

        if response.status_code in _HTTP_RETRYABLE_STATUSES and attempt + 1 < max_attempts:
            wait_s = _backoff_sleep(
                attempt,
                config.LLM_RETRY_BASE_SECONDS,
                config.LLM_RETRY_MAX_SECONDS,
                retry_after=_parse_retry_after(response.headers),
            )
            log.warning(
                "%s: OpenRouter %s on attempt %d/%d; retried after %.2fs",
                call_name, response.status_code, attempt + 1, max_attempts, wait_s,
            )
            continue
        break

    assert response is not None
    if response.status_code != 200:
        if response.status_code in _HTTP_RETRYABLE_STATUSES:
            circuit_breaker.record_failure("openrouter", f"HTTP {response.status_code}")
        raise LLMError(f"{call_name}: OpenRouter returned {response.status_code}: {response.text[:300]}")
    data = response.json()
    if data.get("error"):
        raise LLMError(f"{call_name}: OpenRouter error: {str(data['error'])[:300]}")
    circuit_breaker.record_success("openrouter")
    usage = data.get("usage") or {}
    latency_ms = int((time.monotonic() - started) * 1000)
    token_usage.record(call_name, OPENROUTER_MODEL, {
        "inputTokens": usage.get("prompt_tokens", 0), "outputTokens": usage.get("completion_tokens", 0),
        "totalTokens": usage.get("total_tokens", 0),
    }, latency_ms=latency_ms)
    choice = (data.get("choices") or [{}])[0]
    stop = "max_tokens" if choice.get("finish_reason") == "length" else choice.get("finish_reason")
    return (choice.get("message") or {}).get("content") or "", stop


def _converse(
    system_prompt: str,
    user_prompt: str,
    model: str,
    temperature: float,
    max_tokens: int,
    call_name: str,
) -> tuple[str, str | None]:
    """One Converse call. Returns (text, stopReason)."""
    provider = "openrouter" if uses_openrouter(call_name) else "groq" if uses_groq(call_name) else "bedrock"
    circuit_breaker.before_call(provider)
    if provider == "openrouter":
        return _openrouter(system_prompt, user_prompt, temperature, max_tokens, call_name)
    if provider == "groq":
        return _groq(system_prompt, user_prompt, temperature, max_tokens, call_name)
    if "amazon.nova" in model:
        max_tokens = min(max_tokens, NOVA_MAX_OUTPUT_TOKENS)  # Nova rejects longer answers
    client = aws_clients.bedrock_runtime()
    inference: dict = {"maxTokens": max_tokens}
    if model not in _NO_TEMPERATURE:
        inference["temperature"] = temperature
    request = dict(
        modelId=model,
        system=[{"text": system_prompt}],
        messages=[{"role": "user", "content": [{"text": user_prompt}]}],
        inferenceConfig=inference,
    )
    started = time.monotonic()
    max_attempts = max(config.LLM_RETRY_ATTEMPTS, 1)
    response = None
    for attempt in range(max_attempts):
        try:
            response = client.converse(**request)
            break
        except Exception as exc:  # noqa: BLE001 - inspected below, re-raised unless retryable or temperature case
            # Some reasoning models (e.g. OpenAI's) accept only their default temperature and reject
            # the field. Remember that for the model and retry once without it.
            if "temperature" in inference and "temperature" in str(exc).lower() and "validation" in str(exc).lower():
                log.warning("%s rejects the temperature setting; retrying without it", model)
                _NO_TEMPERATURE.add(model)
                inference.pop("temperature")
                try:
                    response = client.converse(**request)
                    break
                except Exception as inner_exc:  # noqa: BLE001
                    exc = inner_exc
            if _is_retryable_bedrock(exc):
                if attempt + 1 < max_attempts:
                    wait_s = _backoff_sleep(attempt, config.LLM_RETRY_BASE_SECONDS, config.LLM_RETRY_MAX_SECONDS)
                    log.warning(
                        "%s (%s): Bedrock transient error on attempt %d/%d; retried after %.2fs: %s",
                        call_name, model, attempt + 1, max_attempts, wait_s, exc,
                    )
                    continue
                circuit_breaker.record_failure("bedrock", str(exc))
            raise
    assert response is not None
    circuit_breaker.record_success("bedrock")
    latency_ms = int((time.monotonic() - started) * 1000)
    token_usage.record(call_name, model, response.get("usage"), latency_ms=latency_ms)
    stop = response.get("stopReason")
    if stop in ("content_filtered", "guardrail_intervened"):
        raise LLMError(f"{call_name}: the model's answer was blocked ({stop}).")
    blocks = response.get("output", {}).get("message", {}).get("content", [])
    return "".join(b.get("text", "") for b in blocks if "text" in b), stop


_NO_ANSWER = (
    "{call}: the model used all {limit} output tokens before it wrote an answer "
    "(reasoning models spend tokens thinking). Raise LLM_MAX_TOKENS."
)


def _limit(max_tokens: int | None) -> int:
    """The output limit for a call: LLM_MAX_TOKENS is a floor, so raising it always takes effect,
    even for calls that ask for a smaller number of their own."""
    return max(max_tokens or 0, DEFAULT_MAX_TOKENS)


def chat_text(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    temperature: float = 0.3,
    call_name: str = "unnamed_chat_text",
    max_tokens: int | None = None,
) -> str:
    """Single-shot call returning plain prose (or code -- strip it with strip_code_fence)."""
    model = model or model_for(call_name, LLM_MODEL)
    limit = _limit(max_tokens)
    text, stop = _converse(system_prompt, user_prompt, model, temperature, limit, call_name)
    if stop == "max_tokens":
        if not (text or "").strip():
            raise LLMError(_NO_ANSWER.format(call=call_name, limit=limit))
        log.warning("%s: answer cut off at max_tokens (%s); raise LLM_MAX_TOKENS if this recurs", call_name, limit)
    return text


def chat_json(
    system_prompt: str,
    user_prompt: str,
    model: str | None = None,
    temperature: float = 0.4,
    call_name: str = "unnamed_chat_json",
    max_tokens: int | None = None,
) -> str:
    """Single-shot call expecting a JSON object. Returns the JSON text with any code fence
    removed ("{}" if the model said nothing); the caller does `json.loads`. Raises LLMError
    when the answer was cut off at max_tokens and is no longer valid JSON, so a truncated
    answer is reported instead of being mistaken for an empty result."""
    model = model or model_for(call_name, LLM_MODEL)
    limit = _limit(max_tokens)
    text, stop = _converse(system_prompt, user_prompt, model, temperature, limit, call_name)
    if stop == "max_tokens" and not (text or "").strip():
        # A reasoning model can spend every token thinking and answer nothing. That must not
        # pass for an empty result ("{}"): the caller would show "0 suggestions".
        raise LLMError(_NO_ANSWER.format(call=call_name, limit=limit))
    cleaned = strip_json_fence(text or "{}")
    if stop == "max_tokens":
        try:
            json.loads(cleaned)
        except ValueError as exc:
            raise LLMError(
                f"{call_name}: the answer was cut off at {limit} tokens (raise LLM_MAX_TOKENS)."
            ) from exc
    return cleaned


# --------------------------------------------------------------------------- prompts
_prompt_lock = threading.Lock()
_prompt_cache: dict[str, tuple[float, str | None]] = {}
_prompt_ids: dict[str, str] | None = None


def _configured_prompts() -> dict[str, str]:
    global _prompt_ids
    if _prompt_ids is None:
        try:
            parsed = json.loads(BEDROCK_PROMPT_IDS) if BEDROCK_PROMPT_IDS.strip() else {}
            _prompt_ids = parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            log.warning("BEDROCK_PROMPT_IDS is not valid JSON; using in-source prompts")
            _prompt_ids = {}
    return _prompt_ids


def _fetch_prompt_text(identifier: str) -> str | None:
    """Fetch a Prompt Management prompt ("<ID>" or "<ID>:<VERSION>") and return its text."""
    prompt_id, _, version = identifier.partition(":")
    kwargs = {"promptIdentifier": prompt_id}
    if version:
        kwargs["promptVersion"] = version
    resp = aws_clients.bedrock_agent().get_prompt(**kwargs)
    variants = resp.get("variants") or []
    if not variants:
        return None
    cfg = variants[0].get("templateConfiguration", {})
    if "text" in cfg:
        return cfg["text"].get("text")
    if "chat" in cfg:
        system = cfg["chat"].get("system") or []
        return "\n".join(s.get("text", "") for s in system if "text" in s) or None
    return None


class PromptNotFound(LLMError):
    """No system prompt could be found for a call (not in Bedrock, and no local file)."""


def _bedrock_prompt(name: str) -> str | None:
    """The prompt text from Prompt Management, or None if `name` is not configured or the
    lookup failed (cached for PROMPT_CACHE_SECONDS; a failed lookup only briefly)."""
    identifier = _configured_prompts().get(name)
    if not identifier:
        return None
    now = time.time()
    with _prompt_lock:
        cached = _prompt_cache.get(name)
    if cached and now - cached[0] < PROMPT_CACHE_SECONDS:
        return cached[1]
    failed = False
    try:
        text = _fetch_prompt_text(identifier)
    except Exception as exc:  # noqa: BLE001
        log.warning("Prompt Management lookup for %s failed: %s", name, exc)
        text = None
        failed = True
    with _prompt_lock:
        # A failed lookup is only remembered briefly, so a transient error does not pin the
        # fallback for the whole cache period.
        _prompt_cache[name] = (now - PROMPT_CACHE_SECONDS + 30 if failed else now, text)
    return text


def _fill(text: str, variables: dict) -> str:
    if not variables:
        return text
    # One pass, so a substituted value that itself contains "{{other}}" is left alone.
    return re.sub(
        r"\{\{(\w+)\}\}",
        lambda m: str(variables[m.group(1)]) if m.group(1) in variables else m.group(0),
        text,
    )


def system_prompt(name: str, fallback: str | None = None, **variables: object) -> str:
    """The system prompt for the call `name`, with `{{variable}}` placeholders filled from
    `variables`.

    Order: Amazon Bedrock Prompt Management (when `name` is in BEDROCK_PROMPT_IDS) -> `fallback`
    if the caller gave one -> backend/prompts/<name>.txt. With PROMPTS_BEDROCK_ONLY=1 only
    Bedrock counts. If none has it, PromptNotFound says what to set.
    """
    text = _bedrock_prompt(name)
    if not text and not PROMPTS_BEDROCK_ONLY:
        text = fallback or prompt_files.load(name)
    if not text:
        configured = name in _configured_prompts()
        raise PromptNotFound(
            f"No system prompt for '{name}': "
            + (
                "Bedrock Prompt Management could not be read for it (check the id/version in "
                "BEDROCK_PROMPT_IDS and the task role's bedrock:GetPrompt)."
                if configured
                else "add it to BEDROCK_PROMPT_IDS (create the prompts with "
                "`python scripts/bedrock_prompts.py create`)."
            )
        )
    return _fill(text, variables)
