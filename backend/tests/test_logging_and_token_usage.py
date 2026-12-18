"""Tests for Pillar 1: structured logging, trace propagation, token usage, and code_run_log errors."""
from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from app import config, logging_config
from app.main import app
from app.routers import deps
from app.services.common import audit_log, code_run_log, jobs, request_context, token_usage


@pytest.fixture(autouse=True)
def _isolated_logs(tmp_path, monkeypatch):
    monkeypatch.setattr(token_usage, "LOG_PATH", tmp_path / "token_usage.jsonl")
    monkeypatch.setattr(audit_log, "LOCAL_LOG_PATH", tmp_path / "audit_log.jsonl")
    monkeypatch.setattr(audit_log, "DDB_AUDIT", "")
    with token_usage._lock:
        saved_records = list(token_usage._records)
        token_usage._records.clear()
    try:
        yield
    finally:
        with token_usage._lock:
            token_usage._records[:] = saved_records


def test_configure_logging_emits_json_with_context(capsys, monkeypatch):
    monkeypatch.setattr(config, "LOG_LEVEL", "INFO")
    monkeypatch.setattr(config, "LOG_FORMAT", "json")
    logging_config.configure_logging()

    t_tok = request_context.current_trace_id.set("trace-123")
    u_tok = request_context.current_user_id.set("user-abc")
    s_tok = request_context.current_session_id.set("sess-xyz")
    c_tok = request_context.current_chat_id.set("chat-1")
    n_tok = request_context.current_turn_id.set("turn-2")
    try:
        logging.getLogger("app.test").info("hello world")
    finally:
        request_context.current_turn_id.reset(n_tok)
        request_context.current_chat_id.reset(c_tok)
        request_context.current_session_id.reset(s_tok)
        request_context.current_user_id.reset(u_tok)
        request_context.current_trace_id.reset(t_tok)

    line = capsys.readouterr().out.strip().splitlines()[-1]
    data = json.loads(line)
    assert data["level"] == "INFO"
    assert data["logger"] == "app.test"
    assert data["message"] == "hello world"
    assert data["trace_id"] == "trace-123"
    assert data["user_id"] == "user-abc"
    assert data["session_id"] == "sess-xyz"
    assert data["chat_id"] == "chat-1"
    assert data["turn_id"] == "turn-2"


def test_configure_logging_is_idempotent_and_supports_text(capsys, monkeypatch):
    monkeypatch.setattr(config, "LOG_LEVEL", "INFO")
    monkeypatch.setattr(config, "LOG_FORMAT", "text")
    logger = logging_config.configure_logging()
    logging_config.configure_logging()
    ours = [h for h in logger.handlers if getattr(h, logging_config._HANDLER_ATTR, False)]
    assert len(ours) == 1
    assert logger.propagate is False

    t_tok = request_context.current_trace_id.set("t-text")
    try:
        logging.getLogger("app.textcheck").info("plain line")
    finally:
        request_context.current_trace_id.reset(t_tok)

    out = capsys.readouterr().out
    assert "[trace=t-text user=- session=-] plain line" in out

    monkeypatch.setattr(config, "LOG_FORMAT", "json")
    logging_config.configure_logging()


def test_request_context_wrap_and_jobs_propagate_trace_id():
    tok = request_context.current_trace_id.set("trace-worker-99")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            seen_wrap = pool.submit(request_context.wrap(lambda: request_context.current_trace_id.get())).result()
        assert seen_wrap == "trace-worker-99"

        seen_job: dict[str, str | None] = {}

        async def work():
            seen_job["trace_id"] = request_context.current_trace_id.get()
            return jobs.StoredResponse(200, {"content-type": "application/json"}, b'{"ok":true}'), "u1"

        job = jobs.start("/api/test", work)
        deadline = time.monotonic() + 5.0
        while job.result is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert job.result is not None
        assert seen_job["trace_id"] == "trace-worker-99"
    finally:
        request_context.current_trace_id.reset(tok)


def test_token_usage_records_user_latency_trace_and_audit_differentiation(monkeypatch):
    monkeypatch.setattr(deps, "AUTH_ENABLED", False)
    monkeypatch.setattr(deps, "USE_AWS_STORAGE", False)

    u_tok = request_context.current_user_id.set("local")
    t_tok = request_context.current_trace_id.set("trace-tu-1")
    s_tok = request_context.current_session_id.set("sess-tu-1")
    try:
        rec = token_usage.record(
            "planner_agent",
            "gpt-oss",
            {"inputTokens": 12, "outputTokens": 8, "totalTokens": 20},
            latency_ms=450,
        )
        assert rec is not None
        assert rec.user_id == "local"
        assert rec.latency_ms == 450
        assert rec.trace_id == "trace-tu-1"

        # 3-positional-arg backward compatibility
        chat_rec = token_usage.record(
            "chat_agent",
            "claude-sonnet",
            {"inputTokens": 30, "outputTokens": 10},
        )
        assert chat_rec is not None
        assert chat_rec.total_tokens == 40
        assert chat_rec.latency_ms is None
    finally:
        request_context.current_session_id.reset(s_tok)
        request_context.current_trace_id.reset(t_tok)
        request_context.current_user_id.reset(u_tok)

    assert len(token_usage.get_records("local")) == 2
    assert token_usage.get_records("someone-else") == []

    events = audit_log.events_for_session("sess-tu-1")
    llm_events = [e for e in events if e["event_type"] == "llm_call"]
    assert len(llm_events) == 2

    planner_ev, chat_ev = llm_events
    assert planner_ev["step"] == 2
    assert planner_ev["target"] == "PLAN"
    assert planner_ev["payload"]["call_kind"] == "pipeline"
    assert planner_ev["payload"]["latency_ms"] == 450
    assert planner_ev["payload"]["trace_id"] == "trace-tu-1"
    assert planner_ev["payload"]["output_ref"] == "PLAN"

    assert chat_ev["step"] == 0
    assert chat_ev["payload"]["call_kind"] == "chat"
    assert chat_ev["payload"]["output_ref"] is None

    client = TestClient(app)
    res = client.get("/token-usage", headers={"X-Request-Id": "req-abc-123"})
    assert res.status_code == 200
    assert res.headers["X-Request-Id"] == "req-abc-123"
    body = res.json()
    assert body["summary_by_call"]["planner_agent"]["total_tokens"] == 20
    assert len(body["records"]) == 2
    assert all(r["user_id"] == "local" for r in body["records"])


def test_code_run_log_attempt_includes_clipped_error():
    s_tok = request_context.current_session_id.set("sess-code-1")
    u_tok = request_context.current_user_id.set("u1")
    try:
        code_run_log.attempt(
            "feature",
            {"id": "f1", "name": "Temp Delta"},
            path="fixed_formula",
            attempt_no=1,
            status="failed",
            stage="execute",
            error="KeyError: 'MissingCol'",
        )
    finally:
        request_context.current_user_id.reset(u_tok)
        request_context.current_session_id.reset(s_tok)

    events = audit_log.events_for_session("sess-code-1")
    assert len(events) == 1
    assert events[0]["result"] == "failed"
    assert events[0]["payload"]["error"] == "KeyError: 'MissingCol'"
