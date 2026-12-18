"""Errors from a service the app depends on (the model, SWP, AWS): the details go to the server log, the caller
gets a short message. Raw exception text can carry host names, response snippets and AWS details."""
import logging

from fastapi import HTTPException

from app.services.common.circuit_breaker import CircuitOpenError

log = logging.getLogger("app.errors")


def upstream_error(status_code: int, message: str, exc: BaseException) -> HTTPException:
    """The HTTPException to raise (`raise upstream_error(...) from exc`); `exc` is logged in full here."""
    if isinstance(exc, CircuitOpenError):
        log.warning("Circuit open for %s (%s): %s", exc.service, message, exc)
        return HTTPException(
            status_code=503,
            detail="This AI or external service is temporarily unavailable. Please try again shortly.",
            headers={"Retry-After": str(max(1, int(exc.retry_after)))},
        )
    log.error("%s: %s", message, exc, exc_info=exc)
    return HTTPException(status_code=status_code, detail=message)
