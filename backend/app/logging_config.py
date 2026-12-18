"""Structured logging setup with request/session/chat correlation fields."""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

from app import config
from app.services.common import request_context

_HANDLER_ATTR = "_pmai_configured"


class ContextFilter(logging.Filter):
    """Attach correlation IDs from request_context onto every LogRecord."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.trace_id = request_context.current_trace_id.get() or "-"
        record.user_id = request_context.current_user_id.get() or "-"
        record.session_id = request_context.current_session_id.get() or "-"
        record.chat_id = request_context.current_chat_id.get() or "-"
        record.turn_id = request_context.current_turn_id.get() or "-"
        return True


class _JsonFormatter(logging.Formatter):
    """Format log records as single-line JSON with correlation metadata."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        payload: dict[str, object] = {
            "ts": ts,
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "trace_id": getattr(record, "trace_id", "-"),
            "user_id": getattr(record, "user_id", "-"),
            "session_id": getattr(record, "session_id", "-"),
        }
        chat_id = getattr(record, "chat_id", "-")
        turn_id = getattr(record, "turn_id", "-")
        if chat_id and chat_id != "-":
            payload["chat_id"] = chat_id
        if turn_id and turn_id != "-":
            payload["turn_id"] = turn_id
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class _TextFormatter(logging.Formatter):
    """Human-readable log formatter including correlation IDs."""

    def __init__(self) -> None:
        super().__init__(
            fmt="%(asctime)s %(levelname)s %(name)s [trace=%(trace_id)s user=%(user_id)s session=%(session_id)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )


def configure_logging() -> logging.Logger:
    """Idempotently configure the `app` logger hierarchy."""
    app_logger = logging.getLogger("app")
    level = getattr(logging, config.LOG_LEVEL, None)
    app_logger.setLevel(level if isinstance(level, int) else logging.INFO)
    app_logger.propagate = False

    for existing in list(app_logger.handlers):
        if getattr(existing, _HANDLER_ATTR, False):
            app_logger.removeHandler(existing)

    handler = logging.StreamHandler(sys.stdout)
    setattr(handler, _HANDLER_ATTR, True)
    handler.addFilter(ContextFilter())
    handler.setFormatter(_TextFormatter() if config.LOG_FORMAT == "text" else _JsonFormatter())
    app_logger.addHandler(handler)
    return app_logger
