"""REST routes.

Reads return whatever the store produced. The ingest route is the only unusual
one: it takes a raw `Request` rather than a declared body model, because the
client sends `Content-Encoding: gzip` and Starlette does not decompress request
bodies. Declaring a pydantic body parameter *and* sending gzip is the most likely
bug here, and it surfaces as a confusing 422.
"""

from __future__ import annotations

import gzip
import json
import zlib
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ValidationError

from .models import Report
from .store import Store


def _store(request: Request) -> Store:
    return request.app.state.store


def _cfg(request: Request) -> Any:
    return request.app.state.cfg


def _inflate(raw: bytes, limit: int) -> bytes:
    """Gunzip with a hard cap on the inflated size.

    Checking the compressed length is not enough: 40 KB of zeros inflates to
    hundreds of megabytes, which would take out a memory-limited container. So
    inflate incrementally and give up the moment the cap is passed.
    """
    obj = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = bytearray()
    for i in range(0, len(raw), 65536):
        try:
            out += obj.decompress(raw[i : i + 65536], limit - len(out) + 1)
        except zlib.error as exc:
            raise HTTPException(400, f"malformed gzip body: {exc}") from exc
        if len(out) > limit:
            raise HTTPException(413, "decompressed body too large")
    return bytes(out)


router = APIRouter(prefix="/v1")


@router.put("/hosts/{hostname}/manifest")
async def put_manifest(hostname: str, request: Request) -> dict[str, Any]:
    """Replace a host's manifest. PUT because it is an idempotent full replace."""
    cfg = _cfg(request)
    raw = await request.body()
    if len(raw) > cfg.max_body_bytes:
        raise HTTPException(413, "request body too large")

    if request.headers.get("content-encoding", "").lower() == "gzip":
        raw = _inflate(raw, cfg.max_decompressed_bytes)

    try:
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(400, f"body is not valid JSON: {exc}") from exc

    try:
        report = Report.model_validate(payload)
    except ValidationError as exc:
        raise HTTPException(422, json.loads(exc.json())) from exc

    if report.schema_version != 1:
        raise HTTPException(400, f"unsupported schema {report.schema_version}")
    if report.hostname != hostname:
        raise HTTPException(
            409,
            f"hostname in path ({hostname}) does not match body ({report.hostname})",
        )

    return _store(request).replace_host_manifest(
        report.model_dump(by_alias=False)
    )


@router.delete("/hosts/{hostname}", status_code=204)
def delete_host(hostname: str, request: Request) -> None:
    if not _store(request).delete_host(hostname):
        raise HTTPException(404, f"no such host: {hostname}")


@router.get("/stats")
def stats(request: Request) -> dict[str, Any]:
    return _store(request).summary()


@router.get("/hosts")
def list_hosts(request: Request) -> list[dict[str, Any]]:
    return _store(request).hosts(_cfg(request).stale_seconds)


@router.get("/hosts/{hostname}")
def get_host(hostname: str, request: Request) -> dict[str, Any]:
    host = _store(request).host(hostname, _cfg(request).stale_seconds)
    if host is None:
        raise HTTPException(404, f"no such host: {hostname}")
    return host


@router.get("/hosts/{hostname}/packages")
def host_packages(
    hostname: str,
    request: Request,
    q: Annotated[str | None, Query(max_length=256)] = None,
) -> dict[str, Any]:
    store = _store(request)
    if store.host(hostname, _cfg(request).stale_seconds) is None:
        raise HTTPException(404, f"no such host: {hostname}")
    packages = store.host_packages(hostname, q)
    return {"hostname": hostname, "total": len(packages), "packages": packages}


@router.get("/hosts/{hostname}/images")
def host_images(hostname: str, request: Request) -> dict[str, Any]:
    store = _store(request)
    if store.host(hostname, _cfg(request).stale_seconds) is None:
        raise HTTPException(404, f"no such host: {hostname}")
    images = store.host_images(hostname)
    return {"hostname": hostname, "total": len(images), "images": images}


@router.get("/packages")
def list_packages(
    request: Request,
    q: Annotated[str | None, Query(max_length=256)] = None,
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    return _store(request).packages(q, limit, offset)


@router.get("/packages/{name}")
def get_package(name: str, request: Request) -> dict[str, Any]:
    pkg = _store(request).package(name)
    if pkg is None:
        raise HTTPException(404, f"no host reports a package named {name}")
    return pkg


@router.get("/skew")
def skew(
    request: Request,
    min_hosts: Annotated[int, Query(ge=1)] = 2,
    pkg_manager: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 50,
) -> list[dict[str, Any]]:
    return _store(request).skew(min_hosts, pkg_manager, limit)


@router.get("/stale")
def stale(
    request: Request,
    hours: Annotated[int | None, Query(ge=0)] = None,
) -> dict[str, Any]:
    cfg = _cfg(request)
    seconds = cfg.stale_seconds if hours is None else hours * 3600
    hosts = _store(request).stale_hosts(seconds)
    return {"max_age_hours": seconds // 3600, "overdue": hosts}


@router.get("/images")
def list_images(
    request: Request,
    repository: Annotated[str | None, Query(max_length=512)] = None,
    tag: Annotated[str | None, Query(max_length=256)] = None,
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[dict[str, Any]]:
    return _store(request).images(repository, tag, limit, offset)


# `:path` so an unescaped `ghcr.io/foo/bar` works as a path parameter.
@router.get("/images/{repository:path}")
def get_image_repository(repository: str, request: Request) -> dict[str, Any]:
    repo = _store(request).image_repository(repository)
    if repo is None:
        raise HTTPException(404, f"no host reports an image named {repository}")
    return repo
