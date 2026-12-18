"""Thread-safe in-process 3-state circuit breaker registry and AI kill switch."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from app import config

log = logging.getLogger(__name__)

AI_SERVICES = frozenset({"bedrock", "groq", "openrouter"})
KNOWN_SERVICES = ("bedrock", "groq", "openrouter", "swp")


class CircuitOpenError(RuntimeError):
    """Raised when a service's circuit breaker is open or the AI kill switch is active."""

    def __init__(self, service: str, retry_after: float = 60.0) -> None:
        self.service = service
        self.retry_after = float(retry_after)
        super().__init__(
            f"Service '{service}' is temporarily unavailable; retry in {int(max(1, self.retry_after))}s."
        )


@dataclass
class _CircuitState:
    state: str = "closed"  # "closed" | "open" | "half_open"
    failures: int = 0
    opened_at: float = 0.0
    half_open_in_flight: int = 0


_lock = threading.Lock()
_circuits: dict[str, _CircuitState] = {name: _CircuitState() for name in KNOWN_SERVICES}


def _entry(service: str) -> _CircuitState:
    entry = _circuits.get(service)
    if entry is None:
        entry = _CircuitState()
        _circuits[service] = entry
    return entry


def before_call(service: str) -> None:
    """Check whether `service` may attempt an upstream call; raises CircuitOpenError if blocked."""
    if service in AI_SERVICES and config.AI_KILL_SWITCH:
        raise CircuitOpenError(service, retry_after=60.0)

    with _lock:
        entry = _entry(service)
        if entry.state == "open":
            elapsed = time.monotonic() - entry.opened_at
            cooldown = config.CB_COOLDOWN_SECONDS
            if elapsed < cooldown:
                raise CircuitOpenError(service, retry_after=max(1.0, cooldown - elapsed))
            entry.state = "half_open"
            entry.half_open_in_flight = 0
            log.warning("Circuit breaker '%s': OPEN -> HALF_OPEN (cooldown %.1fs elapsed)", service, elapsed)

        if entry.state == "half_open":
            if entry.half_open_in_flight >= max(config.CB_HALF_OPEN_MAX_CALLS, 1):
                raise CircuitOpenError(service, retry_after=5.0)
            entry.half_open_in_flight += 1


def record_success(service: str) -> None:
    """Record a successful upstream response for `service` and close any half-open probe."""
    with _lock:
        entry = _entry(service)
        entry.failures = 0
        entry.half_open_in_flight = max(0, entry.half_open_in_flight - 1)
        if entry.state == "half_open":
            entry.state = "closed"
            log.warning("Circuit breaker '%s': HALF_OPEN -> CLOSED", service)


def record_failure(service: str, reason: str = "") -> None:
    """Record one exhausted upstream availability failure for `service`."""
    now = time.monotonic()
    snippet = (reason or "")[:200]
    with _lock:
        entry = _entry(service)
        entry.half_open_in_flight = max(0, entry.half_open_in_flight - 1)
        if entry.state == "half_open":
            entry.state = "open"
            entry.opened_at = now
            log.error("Circuit breaker '%s': HALF_OPEN -> OPEN (%s)", service, snippet)
            return
        if entry.state == "closed":
            entry.failures += 1
            if entry.failures >= max(config.CB_FAILURE_THRESHOLD, 1):
                entry.state = "open"
                entry.opened_at = now
                log.error(
                    "Circuit breaker '%s': CLOSED -> OPEN after %d failures (%s)",
                    service,
                    entry.failures,
                    snippet,
                )


def reset(service: str | None = None) -> None:
    """Reset one or all circuit breakers back to closed (primarily for tests)."""
    with _lock:
        if service is not None:
            _circuits[service] = _CircuitState()
        else:
            for name in list(_circuits):
                _circuits[name] = _CircuitState()


def status() -> dict[str, dict]:
    """Return a snapshot of all circuit breaker states for diagnostics and tests."""
    with _lock:
        return {
            name: {
                "state": entry.state,
                "failures": entry.failures,
                "opened_at": entry.opened_at,
                "half_open_in_flight": entry.half_open_in_flight,
            }
            for name, entry in _circuits.items()
        }
