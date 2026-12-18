import logging
import re
import time

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app import config
from app.logging_config import configure_logging
from app.routers import analysis, analysis_paths, audit, brief, chat, chat_turns, features, jobs, planner, report, swp
from app.routers.deps import User, get_user
from app.services.audit.audit_store import SessionConflict
from app.services.common import doc_store, request_context, session_repo, token_usage
from app.services.common.circuit_breaker import CircuitOpenError

configure_logging()
_http_log = logging.getLogger("app.http")
_REQUEST_ID_RE = re.compile(r"[^A-Za-z0-9._-]")

app = FastAPI(
    title="Cold Chain Data Audit API",
    # Not public when deployed: they list every endpoint (see config.API_DOCS_ENABLED).
    docs_url="/docs" if config.API_DOCS_ENABLED else None,
    redoc_url="/redoc" if config.API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if config.API_DOCS_ENABLED else None,
)

# Browsers may call this API from the origins in CORS_ORIGINS (the deployed frontend, set
# explicitly). In local development Vite's dev server auto-increments past a taken port
# (5173 -> 5174 -> ...), which drifts past any fixed list, so any localhost/127.0.0.1 port is
# also allowed while CORS_ALLOW_LOCALHOST is on (set it to 0 in production). Authentication
# is an `Authorization: Bearer` header, not cookies, so credentials are not allowed.
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_origin_regex=r"http://(localhost|127\.0\.0\.1):\d+" if config.CORS_ALLOW_LOCALHOST else None,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def _trace_and_log_middleware(request: Request, call_next):
    raw_id = _REQUEST_ID_RE.sub("", request.headers.get("X-Request-Id", "").strip())[:64]
    trace_id = raw_id or request_context.new_trace_id()
    token = request_context.current_trace_id.set(trace_id)
    started = time.monotonic()
    try:
        response = await call_next(request)
    finally:
        request_context.current_trace_id.reset(token)
    duration_ms = int((time.monotonic() - started) * 1000)
    if request.url.path == "/health":
        _http_log.debug("%s %s -> %s (%dms)", request.method, request.url.path, response.status_code, duration_ms)
    else:
        _http_log.info("%s %s -> %s (%dms)", request.method, request.url.path, response.status_code, duration_ms)
    response.headers["X-Request-Id"] = trace_id
    return response


@app.exception_handler(SessionConflict)
async def _session_conflict_handler(request: Request, exc: SessionConflict):
    return JSONResponse(
        status_code=409,
        content={"detail": "This session was changed by another request. Reload and try again."},
    )


@app.exception_handler(session_repo.FramesUnavailable)
async def _frames_unavailable_handler(request: Request, exc: session_repo.FramesUnavailable):
    # The session's data lived in memory and is gone (restart, or another task served it).
    return JSONResponse(status_code=410, content={"detail": str(exc)})


@app.exception_handler(doc_store.VersionConflict)
async def _doc_conflict_handler(request: Request, exc: doc_store.VersionConflict):
    return JSONResponse(
        status_code=409,
        content={"detail": "This data was changed by another request. Reload and try again."},
    )


@app.exception_handler(CircuitOpenError)
async def _circuit_open_handler(request: Request, exc: CircuitOpenError):
    return JSONResponse(
        status_code=503,
        content={"detail": "This AI or external service is temporarily unavailable. Please try again shortly."},
        headers={"Retry-After": str(max(1, int(exc.retry_after)))},
    )


# Every /api route requires a signed-in user (a no-op while auth is disabled locally).
_auth = [Depends(get_user)]
app.include_router(brief.router, dependencies=_auth)
app.include_router(chat.router, dependencies=_auth)
app.include_router(chat_turns.router, dependencies=_auth)
app.include_router(audit.router, dependencies=_auth)
app.include_router(planner.router, dependencies=_auth)
app.include_router(features.router, dependencies=_auth)
app.include_router(analysis.router, dependencies=_auth)
app.include_router(analysis_paths.router, dependencies=_auth)
app.include_router(report.router, dependencies=_auth)
app.include_router(swp.router, dependencies=_auth)
app.include_router(jobs.router, dependencies=_auth)

# Bundled example files for the Upload page's "Add all samples" button (see
# UploadPage.tsx) -- fetched as plain static bytes and turned into File
# objects client-side, so trying the app end to end never requires hunting
# down real source files first. Not meant for anything past that: nothing
# server-side reads from this mount. Public (no auth).
app.mount("/samples", StaticFiles(directory=config.DATA_DIR / "samples"), name="samples")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/token-usage")
def token_usage_report(user: User = Depends(get_user)):
    """Per-call token usage (input/output/total) recorded by this process for
    the signed-in user, aggregated by which of the LLM calls made them."""
    return {
        "summary_by_call": token_usage.summary_by_call(user.id),
        "records": [vars(r) for r in token_usage.get_records(user.id)],
    }
