"""Internal FastAPI service (docs/02 §4, §6; SEC-18, SEC-24, SEC-27).

Only the Worker talks to it. Every /internal route checks `X-Internal-Token` *before* looking
at the body, so a request without a valid token always gets 401. Errors are generic JSON with
a `request_id`; details only go to the (redacted) logs. No OpenAPI or docs routes.

    uv run uvicorn --factory atalaya_agent.api.main:create_app --port 8080
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import json
import logging
import os
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from atalaya_agent import __version__
from atalaya_agent.api.auth import InternalClaims, InvalidInternalTokenError, verify_internal_token
from atalaya_agent.api.models import ResumeRequest, RetryRequest, StartRunRequest
from atalaya_agent.core.runner import (
    Decision,
    RunCapacityError,
    RunConfigError,
    RunConflictError,
    RunError,
    RunHandle,
    RunManager,
    RunNotFoundError,
    RunTargetError,
    RunUnavailableError,
)
from atalaya_agent.core.settings import Settings, load_settings
from atalaya_agent.db import PostgresRunStore, RunScopedPostgresSaver, make_pool
from atalaya_agent.mcp import config as mcp_config
from atalaya_agent.mcp.indices import keep_updated
from atalaya_agent.mcp.toolbox import McpToolbox
from atalaya_agent.security.redact import Redactor
from atalaya_agent.security.urls import UnsafeUrlError, validate_public_url

log = logging.getLogger("atalaya.api")
MAX_BODY_BYTES = 64 * 1024
Token = Annotated[str | None, Header(alias="X-Internal-Token")]
_REQUEST_ID = re.compile(r"^[A-Za-z0-9-]{8,64}$")
request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")

MESSAGES = {
    400: ("bad_request", "Petición no válida."),
    401: ("unauthorized", "No autorizado."),
    404: ("not_found", "Recurso no encontrado."),
    409: ("conflict", "La ejecución no admite esta operación en su estado actual."),
    413: ("payload_too_large", "Petición demasiado grande."),
    422: ("invalid_request", "Petición no válida."),
    503: ("unavailable", "Servicio no disponible en este momento."),
    500: ("internal_error", "Error interno."),
}
TARGET_MESSAGES = {
    "natural_person": (
        "Este caso de uso solo analiza empresas (personas jurídicas). No se evalúan personas "
        "físicas."
    ),
    "invalid_target": "El nombre de la empresa no es válido.",
}


class RedactingFilter(logging.Filter):
    """Last line of defence for logs: key patterns are removed from every record (SEC-05)."""

    _redactor = Redactor()

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._redactor.redact_text(str(record.msg))
        if record.args:
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            record.args = tuple(
                self._redactor.redact_text(a) if isinstance(a, str) else a for a in args
            )
        record.request_id = request_id_var.get()
        return True


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s [%(request_id)s] %(message)s")
    )
    handler.addFilter(RedactingFilter())
    root = logging.getLogger("atalaya")
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    root.propagate = False


class ApiError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(status)
        self.status = status


def error_response(status: int) -> JSONResponse:
    code, message = MESSAGES.get(status, MESSAGES[500])
    rid = request_id_var.get()
    return JSONResponse(
        {"error": code, "message": message, "request_id": rid},
        status_code=status,
        headers={"X-Request-Id": rid},
    )


async def read_json(request: Request) -> Any:
    declared = request.headers.get("content-length")
    if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
        raise ApiError(413)
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > MAX_BODY_BYTES:
            raise ApiError(413)
    try:
        return json.loads(body or b"null")
    except ValueError:
        return None


def _start_index_updates(
    cfg: Settings, data_dirs: dict[str, Path | None]
) -> asyncio.Task[None] | None:
    """Signed indices for the MCP servers (SEC-33): a background task, so /healthz and runs
    of skills without MCP never wait for it; tools answer "índice no disponible" meanwhile."""
    base, key = mcp_config.INDEX_BASE_URL, mcp_config.INDEX_PUBLIC_KEY
    if not cfg.index_updates or base is None or key is None:
        return None
    if all(folder is None for folder in data_dirs.values()):
        return None
    return asyncio.create_task(
        keep_updated(data_dirs, base_url=base, public_key=base64.b64decode(key)),
        name="mcp-index-updates",
    )


async def ping_while_active(
    manager: RunManager,
    ping: Callable[[], Awaitable[Any]],
    *,
    interval_s: float = 240.0,
) -> None:
    """Render's free plan stops a service 15 minutes after its last incoming request, and an
    open SSE stream does not count: long runs died at 15 minutes, reported as cancelled."""
    while True:
        await asyncio.sleep(interval_s)
        if manager.active() == 0:
            continue
        try:
            await ping()
        except httpx.HTTPError as exc:
            log.warning("keep-awake ping failed: %s", type(exc).__name__)


def _keep_awake(manager: RunManager) -> asyncio.Task[None] | None:
    """The service's own public address: set by Render, and by hand on Cloud Run (ADR-011)."""
    url = os.environ.get("ATALAYA_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL")
    if not url:
        return None

    async def ping() -> None:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.get(f"{url}/health")

    return asyncio.create_task(ping_while_active(manager, ping), name="keep-awake")


def create_app(
    settings: Settings | None = None,
    *,
    manager: RunManager | None = None,
    resolve: Callable[[str], Awaitable[list[str]]] | None = None,
) -> FastAPI:
    configure_logging()
    cfg = settings or load_settings()
    if cfg.internal_token_secret is None:
        raise RuntimeError("ATALAYA_INTERNAL_TOKEN_SECRET is required")
    if cfg.environment == "production" and cfg.database_url is None and manager is None:
        raise RuntimeError("ATALAYA_DATABASE_URL is required in production")
    secret = cfg.internal_token_secret
    models = {cfg.coordinator_model, cfg.worker_model} | ({cfg.summary_model} - {None})
    unpriced = [m for m in models if m and not any(cfg.price_for(m))]
    if unpriced and cfg.environment == "production":
        # Model names only. Without prices the per-run cost cap cannot act.
        log.warning(
            "owner cost cap inactive: no price for %s (ATALAYA_LLM_PRICES)", ", ".join(unpriced)
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if manager is not None:
            app.state.manager = manager
            try:
                yield
            finally:
                await manager.shutdown()
            return
        # The MCP toolbox lives as long as the service and is closed by the same task (anyio).
        data_dirs = {"placsp": cfg.placsp_data, "sanciones": cfg.sanciones_data}
        async with AsyncExitStack() as stack:
            mcp = (
                await stack.enter_async_context(McpToolbox(data_dirs)) if cfg.mcp_enabled else None
            )
            if mcp is not None and mcp.errors:
                log.error("MCP servers unavailable: %s", sorted(mcp.errors))
            updater = _start_index_updates(cfg, data_dirs) if mcp is not None else None
            if updater is not None:
                stack.callback(updater.cancel)
            pool = None
            if cfg.database_url is not None:
                pool = make_pool(cfg.database_url, assume_role=cfg.database_assume_role)
                await pool.open(wait=True, timeout=15)
                store = PostgresRunStore(pool)
                await store.check_role()
                app.state.manager = RunManager(
                    cfg,
                    store=store,
                    checkpointer_factory=lambda run_id: RunScopedPostgresSaver(pool, run_id),
                    mcp=mcp,
                )
            else:
                saver = InMemorySaver()
                app.state.manager = RunManager(
                    cfg, store=None, checkpointer_factory=lambda _: saver, mcp=mcp
                )
            awake = _keep_awake(app.state.manager)
            try:
                yield
            finally:
                if awake is not None:
                    awake.cancel()
                await app.state.manager.shutdown()
                if pool is not None:
                    await pool.close()

    app = FastAPI(
        title="atalaya-agent",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get("x-request-id", "")
        rid = incoming if _REQUEST_ID.match(incoming) else str(uuid.uuid4())
        token = request_id_var.set(rid)
        try:
            response = await call_next(request)
        except Exception as exc:  # noqa: BLE001 - never let the server print the traceback
            log.error("unhandled error: %s", type(exc).__name__)
            response = error_response(500)
        finally:
            request_id_var.reset(token)
        response.headers["X-Request-Id"] = rid
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return error_response(exc.status)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return error_response(exc.status_code if exc.status_code in MESSAGES else 400)

    @app.exception_handler(RequestValidationError)
    @app.exception_handler(ValidationError)
    async def validation_error(
        _: Request, exc: ValidationError | RequestValidationError
    ) -> JSONResponse:
        # Never echo the input back (it may hold credentials): field paths only, in the log.
        fields = sorted({".".join(map(str, e["loc"])) for e in exc.errors()})
        log.info("invalid request body (fields: %s)", ", ".join(fields[:10]))
        return error_response(422)

    @app.exception_handler(RunError)
    async def run_error(_: Request, exc: RunError) -> JSONResponse:
        if isinstance(exc, RunTargetError) and exc.code in TARGET_MESSAGES:
            log.info("run request refused: %s", exc.code)
            rid = request_id_var.get()
            return JSONResponse(
                {"error": exc.code, "message": TARGET_MESSAGES[exc.code], "request_id": rid},
                status_code=422,
                headers={"X-Request-Id": rid},
            )
        status = {
            RunNotFoundError: 404,
            RunConflictError: 409,
            RunCapacityError: 429,
            RunConfigError: 422,
            RunUnavailableError: 503,
        }.get(type(exc), 500)
        log.info("run request refused: %s", type(exc).__name__)
        return error_response(status)

    def authorize(token: str | None, run_id: Any) -> InternalClaims:
        try:
            return verify_internal_token(token, secret=secret, run_id=str(run_id or ""))
        except InvalidInternalTokenError:
            log.info("rejected internal token")
            raise ApiError(401) from None

    def get_manager(request: Request) -> RunManager:
        manager_: RunManager = request.app.state.manager
        return manager_

    # Cloud Run reserves some paths ending in z (ADR-011): /health works everywhere.
    @app.get("/health")
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.post("/internal/runs", status_code=202)
    async def create_run(request: Request, x_internal_token: Token = None) -> dict[str, str]:
        body = await read_json(request)
        run_id = body.get("run_id") if isinstance(body, dict) else None
        claims = authorize(x_internal_token, run_id)
        if body.get("mode") != claims.mode:
            raise ApiError(401)
        req = StartRunRequest.model_validate(body)
        target = req.target.model_dump()
        if req.target.url is not None:
            try:
                if resolve is not None:
                    target["url"] = await validate_public_url(req.target.url, resolve=resolve)
                else:
                    target["url"] = await validate_public_url(req.target.url)
            except UnsafeUrlError:
                raise ApiError(422) from None
        mgr = get_manager(request)
        spec = mgr.spec_for(
            run_id=str(req.run_id),
            user_id=str(claims.user_id),
            skill=req.skill,
            target=target,
            mode=req.mode,
            limits=req.limits,
            coordinator=(
                req.models.coordinator.to_ref() if req.models and req.models.coordinator else None
            ),
            workers=req.models.workers.to_ref() if req.models and req.models.workers else None,
        )
        await mgr.start(spec, req.credentials)
        return {"run_id": str(req.run_id), "status": "accepted"}

    def stream_handle(
        run_id: str,
        request: Request,
        x_internal_token: Token = None,
    ) -> RunHandle:
        # A dependency: resolved before the response starts, so a bad token is a real 401.
        claims = authorize(x_internal_token, run_id)
        handle = get_manager(request).runs.get(run_id)
        if handle is None or handle.spec.user_id != str(claims.user_id):
            raise ApiError(404)
        return handle

    @app.get("/internal/runs/{run_id}/stream", response_class=EventSourceResponse)
    async def stream(
        handle: RunHandle = Depends(stream_handle),  # noqa: B008 - local dependency
        after_seq: Annotated[int, Query(ge=0)] = 0,
        last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
    ) -> AsyncIterator[ServerSentEvent]:
        start = after_seq
        if last_event_id and last_event_id.isdigit():
            start = max(start, int(last_event_id))
        async for event in handle.sink.subscribe(start):
            yield ServerSentEvent(
                raw_data=json.dumps(event, ensure_ascii=False, separators=(",", ":")),
                id=str(event["seq"]),
            )

    @app.get("/internal/runs/{run_id}/status")
    async def status(
        run_id: str, request: Request, x_internal_token: Token = None
    ) -> dict[str, bool]:
        # Asked by the Durable Object before an idle container goes to sleep (docs/03 §B5):
        # a run waiting for approval or working with the browser disconnected is still alive.
        claims = authorize(x_internal_token, run_id)
        handle = get_manager(request).runs.get(run_id)
        alive = (
            handle is not None
            and handle.spec.user_id == str(claims.user_id)
            and not handle.done.is_set()
        )
        return {"active": alive}

    @app.post("/internal/runs/{run_id}/resume", status_code=202)
    async def resume(
        run_id: str, request: Request, x_internal_token: Token = None
    ) -> dict[str, str]:
        claims = authorize(x_internal_token, run_id)
        req = ResumeRequest.model_validate(await read_json(request))
        await get_manager(request).resume(
            run_id, str(claims.user_id), Decision.from_request(req), req.credentials
        )
        return {"run_id": run_id, "status": "accepted"}

    @app.post("/internal/runs/{run_id}/retry", status_code=202)
    async def retry(
        run_id: str, request: Request, x_internal_token: Token = None
    ) -> dict[str, str]:
        claims = authorize(x_internal_token, run_id)
        req = RetryRequest.model_validate(await read_json(request))
        await get_manager(request).retry(run_id, str(claims.user_id), req)
        return {"run_id": run_id, "status": "accepted"}

    @app.post("/internal/runs/{run_id}/cancel", status_code=202)
    async def cancel(
        run_id: str, request: Request, x_internal_token: Token = None
    ) -> dict[str, str]:
        claims = authorize(x_internal_token, run_id)
        await get_manager(request).cancel(run_id, str(claims.user_id))
        return {"run_id": run_id, "status": "accepted"}

    return app
