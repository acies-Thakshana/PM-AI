"""Tests for Pillar 2 & 3: LLM retries, circuit breaker transitions, kill switch, and downstream guards."""
from __future__ import annotations

import pandas as pd
import pytest
import requests
from botocore.exceptions import ClientError, ReadTimeoutError
from fastapi.testclient import TestClient

from app import config
from app.main import app
from app.routers import deps
from app.routers._errors import upstream_error
from app.services.analysis import analysis_agent, analysis_cache, analysis_engine
from app.services.common import circuit_breaker, llm, token_usage
from app.services.features import feature_agent


def _client_error(code: str, message: str = "err", status: int = 400) -> ClientError:
    return ClientError(
        {"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "Converse",
    )


class _FakeHttpResponse:
    def __init__(self, status_code: int, body: dict | None = None, text: str = "", headers: dict | None = None):
        self.status_code = status_code
        self._body = body or {}
        self.text = text
        self.headers = headers or {}

    def json(self):
        return self._body


@pytest.fixture(autouse=True)
def _reset_llm_and_cb(monkeypatch, tmp_path):
    circuit_breaker.reset()
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    monkeypatch.setattr(config, "AI_KILL_SWITCH", False)
    monkeypatch.setattr(config, "LLM_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(config, "LLM_RETRY_BASE_SECONDS", 0.1)
    monkeypatch.setattr(config, "LLM_RETRY_MAX_SECONDS", 1.0)
    monkeypatch.setattr(config, "CB_FAILURE_THRESHOLD", 5)
    monkeypatch.setattr(config, "CB_COOLDOWN_SECONDS", 60.0)
    monkeypatch.setattr(config, "CB_HALF_OPEN_MAX_CALLS", 1)
    monkeypatch.setattr(llm, "uses_openrouter", lambda call_name: False)
    monkeypatch.setattr(llm, "uses_groq", lambda call_name: False)
    monkeypatch.setattr(token_usage, "LOG_PATH", tmp_path / "token_usage.jsonl")
    llm._NO_TEMPERATURE.clear()
    yield
    circuit_breaker.reset()
    llm._NO_TEMPERATURE.clear()


def test_bedrock_retries_throttling_and_timeout_then_succeeds(monkeypatch):
    calls = []

    class FakeBedrock:
        def converse(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise _client_error("ThrottlingException", "Rate exceeded", status=429)
            if len(calls) == 2:
                raise ReadTimeoutError(endpoint_url="https://bedrock.example")
            return {
                "output": {"message": {"content": [{"text": "ok"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 5, "outputTokens": 2, "totalTokens": 7},
            }

    monkeypatch.setattr(llm.aws_clients, "bedrock_runtime", lambda: FakeBedrock())
    out = llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")
    assert out == "ok"
    assert len(calls) == 3
    assert circuit_breaker.status()["bedrock"]["failures"] == 0


def test_bedrock_does_not_retry_validation_or_content_filtered(monkeypatch):
    calls = []

    class FakeValidation:
        def converse(self, **kwargs):
            calls.append(kwargs)
            raise _client_error("ValidationException", "invalid model input", status=400)

    monkeypatch.setattr(llm.aws_clients, "bedrock_runtime", lambda: FakeValidation())
    with pytest.raises(ClientError):
        llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")
    assert len(calls) == 1
    assert circuit_breaker.status()["bedrock"]["failures"] == 0

    filtered_calls = []

    class FakeFiltered:
        def converse(self, **kwargs):
            filtered_calls.append(kwargs)
            return {
                "output": {"message": {"content": []}},
                "stopReason": "content_filtered",
                "usage": {"inputTokens": 5, "outputTokens": 0, "totalTokens": 5},
            }

    monkeypatch.setattr(llm.aws_clients, "bedrock_runtime", lambda: FakeFiltered())
    with pytest.raises(llm.LLMError, match="content_filtered"):
        llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")
    assert len(filtered_calls) == 1
    assert circuit_breaker.status()["bedrock"]["failures"] == 0


def test_openrouter_retries_502_and_429_but_not_400_or_401(monkeypatch):
    monkeypatch.setattr(llm, "uses_openrouter", lambda call_name: True)
    monkeypatch.setattr(llm, "OPENROUTER_API_KEY", "or-key")

    answers = [
        _FakeHttpResponse(502, text="bad gateway"),
        _FakeHttpResponse(429, text="rate limit", headers={"retry-after": "0.1"}),
        _FakeHttpResponse(200, body={"choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}),
    ]
    seen = []

    def fake_post(*args, **kwargs):
        seen.append(1)
        return answers.pop(0)

    monkeypatch.setattr(requests, "post", fake_post)
    assert llm.chat_text("sys", "usr", call_name="planner_agent") == "hello"
    assert len(seen) == 3

    for code in (400, 401):
        seen.clear()
        answers[:] = [_FakeHttpResponse(code, text="bad")]
        with pytest.raises(llm.LLMError, match=str(code)):
            llm.chat_text("sys", "usr", call_name="planner_agent")
        assert len(seen) == 1
        assert circuit_breaker.status()["openrouter"]["failures"] == 0


def test_groq_retries_429_and_503(monkeypatch):
    monkeypatch.setattr(llm, "uses_groq", lambda call_name: True)
    monkeypatch.setattr(llm, "GROQ_API_KEY", "g-key")

    answers = [
        _FakeHttpResponse(429, text="try again in 0.2s"),
        _FakeHttpResponse(503, text="unavailable"),
        _FakeHttpResponse(200, body={"choices": [{"message": {"content": "groq-ok"}, "finish_reason": "stop"}], "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}}),
    ]
    seen = []

    def fake_post(*args, **kwargs):
        seen.append(1)
        return answers.pop(0)

    monkeypatch.setattr(requests, "post", fake_post)
    assert llm.chat_text("sys", "usr", call_name="planner_agent") == "groq-ok"
    assert len(seen) == 3


def test_circuit_breaker_lifecycle_and_kill_switch(monkeypatch):
    monkeypatch.setattr(config, "CB_FAILURE_THRESHOLD", 2)
    monkeypatch.setattr(config, "CB_COOLDOWN_SECONDS", 10.0)
    monkeypatch.setattr(config, "LLM_RETRY_ATTEMPTS", 3)

    now = [100.0]
    monkeypatch.setattr(circuit_breaker.time, "monotonic", lambda: now[0])

    # Exhausting 3 retry attempts counts as 1 logical failure, not 3.
    bedrock_calls = []

    class AlwaysThrottle:
        def converse(self, **kwargs):
            bedrock_calls.append(1)
            raise _client_error("ThrottlingException", "busy", status=429)

    monkeypatch.setattr(llm.aws_clients, "bedrock_runtime", lambda: AlwaysThrottle())
    with pytest.raises(ClientError):
        llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")
    assert len(bedrock_calls) == 3
    assert circuit_breaker.status()["bedrock"]["state"] == "closed"
    assert circuit_breaker.status()["bedrock"]["failures"] == 1

    # Second exhausted call opens the circuit.
    with pytest.raises(ClientError):
        llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")
    assert circuit_breaker.status()["bedrock"]["state"] == "open"

    # Next call fast-fails without touching Bedrock.
    before = len(bedrock_calls)
    with pytest.raises(circuit_breaker.CircuitOpenError) as exc_info:
        llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")
    assert len(bedrock_calls) == before
    http_exc = upstream_error(502, "down", exc_info.value)
    assert http_exc.status_code == 503
    assert "Retry-After" in http_exc.headers

    # After cooldown elapses, one probe succeeds -> HALF_OPEN -> CLOSED.
    now[0] += 11.0

    class HealthyBedrock:
        def converse(self, **kwargs):
            return {
                "output": {"message": {"content": [{"text": "recovered"}]}},
                "stopReason": "end_turn",
                "usage": {"inputTokens": 1, "outputTokens": 1, "totalTokens": 2},
            }

    monkeypatch.setattr(llm.aws_clients, "bedrock_runtime", lambda: HealthyBedrock())
    assert llm.chat_text("sys", "usr", model="m1", call_name="planner_agent") == "recovered"
    assert circuit_breaker.status()["bedrock"]["state"] == "closed"
    assert circuit_breaker.status()["bedrock"]["failures"] == 0

    # AI_KILL_SWITCH=1 blocks AI services immediately.
    monkeypatch.setattr(config, "AI_KILL_SWITCH", True)
    with pytest.raises(circuit_breaker.CircuitOpenError):
        llm.chat_text("sys", "usr", model="m1", call_name="planner_agent")


def test_circuit_open_propagates_without_looping_or_invalidating_cache(monkeypatch):
    monkeypatch.setattr(config, "AI_KILL_SWITCH", True)
    df = pd.DataFrame({"Trip ID": ["1", "2"], "Mean Value": [1.0, 2.0]})

    # Feature agent does not loop 6 times when circuit is open.
    think_calls = []
    monkeypatch.setattr(
        feature_agent,
        "think",
        lambda *a, **k: (think_calls.append(1), llm.chat_json("s", "u", call_name="feature_agent_think"))[1],
    )
    with pytest.raises(circuit_breaker.CircuitOpenError):
        feature_agent.compute_feature({"id": "f1", "name": "Test Feature", "calculation_intent": "x"}, df)
    assert len(think_calls) == 1

    # Analysis agent does not loop 6 times when circuit is open.
    a_calls = []
    monkeypatch.setattr(
        analysis_agent,
        "think",
        lambda *a, **k: (a_calls.append(1), llm.chat_json("s", "u", call_name="analysis_agent_think"))[1],
    )
    with pytest.raises(circuit_breaker.CircuitOpenError):
        analysis_agent.compute_analysis({"id": "a1", "name": "Test Analysis", "calculation_intent": "x"}, df)
    assert len(a_calls) == 1

    # Analysis engine preserves analysis_cache when CircuitOpenError occurs during replay.
    invalidated = []
    monkeypatch.setattr(
        analysis_cache,
        "get",
        lambda sid, entry: {
            "plan_text": "sum",
            "generated_code": "result = df[['Trip ID', 'Mean Value']]",
            "chart_recommendation": {"chart_type": "bar"},
        },
    )
    monkeypatch.setattr(analysis_cache, "invalidate", lambda sid, eid: invalidated.append((sid, eid)))
    with pytest.raises(circuit_breaker.CircuitOpenError):
        analysis_engine.run_analysis(
            "sess-1",
            {"id": "a1", "name": "Test Analysis", "calculation_intent": "x"},
            df,
        )
    assert invalidated == []


def test_main_circuit_open_exception_handler_returns_503(monkeypatch):
    monkeypatch.setattr(deps, "AUTH_ENABLED", False)
    monkeypatch.setattr(deps, "USE_AWS_STORAGE", False)
    monkeypatch.setattr(config, "AI_KILL_SWITCH", True)

    client = TestClient(app, raise_server_exceptions=False)
    res = client.post(
        "/api/chat/turn",
        json={"brief": "Track cold chain excursions", "messages": [{"role": "user", "content": "Hi"}], "state": {}},
    )
    assert res.status_code == 503
    assert "Retry-After" in res.headers
