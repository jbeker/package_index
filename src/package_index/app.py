"""Builds the combined ASGI app: REST under /v1, MCP under /mcp."""

from __future__ import annotations

import hmac
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI

from .api import router
from .config import Config
from .mcp import build_mcp
from .store import Store

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]

# Unauthenticated. /healthz is used by the container healthcheck; the OpenAPI
# schema describes the API without exposing any inventory data.
OPEN_PATHS = frozenset({"/healthz", "/docs", "/redoc", "/openapi.json"})

WRITE_METHODS = frozenset({"PUT", "POST", "PATCH", "DELETE"})


class BearerAuth:
    """Raw ASGI bearer-token auth.

    Raw ASGI rather than BaseHTTPMiddleware or a FastAPI dependency, for two
    reasons: a mounted Starlette app (the MCP endpoint) is invisible to FastAPI's
    dependency injection, and BaseHTTPMiddleware buffers responses in a way that
    breaks the MCP event stream.
    """

    def __init__(self, app: Any, cfg: Config) -> None:
        self.app = app
        self.cfg = cfg

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if path.rstrip("/") in OPEN_PATHS or path in OPEN_PATHS:
            await self.app(scope, receive, send)
            return

        presented = _bearer(scope)
        # A write needs the ingest token specifically, so a read token handed to
        # an MCP client cannot overwrite a host's manifest.
        writing = scope.get("method", "GET") in WRITE_METHODS and not path.startswith(
            "/mcp"
        )
        accepted = (
            [self.cfg.ingest_token]
            if writing
            else [self.cfg.read_token, self.cfg.ingest_token]
        )

        if presented is None or not any(
            hmac.compare_digest(presented, t) for t in accepted
        ):
            await _json_error(send, 401, "missing or invalid bearer token")
            return

        await self.app(scope, receive, send)


def _bearer(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            decoded = value.decode("latin-1")
            scheme, _, token = decoded.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            return None
    return None


async def _json_error(send: Send, status: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def create_app(cfg: Config) -> Any:
    store = Store(cfg.db_path)
    mcp_app = build_mcp(store, cfg.stale_seconds).http_app(path="/")

    # Adopting the MCP app's lifespan is required, not cosmetic: it starts the
    # streamable-HTTP session manager. app.mount() does not run a mounted app's
    # lifespan, and without this the first MCP request fails with
    # "Task group is not initialized".
    app = FastAPI(
        title="package-index",
        description="Current installed packages and Docker images per host.",
        lifespan=mcp_app.lifespan,
    )
    app.state.store = store
    app.state.cfg = cfg

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        summary = store.summary()
        return {"status": "ok", **summary}

    app.include_router(router)
    app.mount("/mcp", mcp_app)

    # No GZipMiddleware: it would wrap the mounted MCP event stream, and the
    # largest read response is ~100 KB of name/version text on a LAN.
    return BearerAuth(app, cfg)
