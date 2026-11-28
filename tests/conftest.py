from __future__ import annotations

import time
from typing import Any

import pytest
from fastapi.testclient import TestClient

from package_index.app import create_app
from package_index.config import Config
from package_index.store import Store

INGEST_TOKEN = "ingest-secret"
READ_TOKEN = "read-secret"


def make_config(tmp_path, **overrides: Any) -> Config:
    defaults = dict(
        db_path=str(tmp_path / "test.db"),
        ingest_token=INGEST_TOKEN,
        read_token=READ_TOKEN,
        host="127.0.0.1",
        port=8000,
        max_body_bytes=8_000_000,
        max_decompressed_bytes=33_554_432,
        stale_seconds=36 * 3600,
    )
    defaults.update(overrides)
    return Config(**defaults)


def report(
    hostname: str,
    packages: list[tuple[str, str]] | list[dict[str, Any]] | None = None,
    *,
    os_family: str = "freebsd",
    pkg_manager: str = "pkg",
    images: list[dict[str, Any]] | None = None,
    docker_present: bool = False,
    docker_error: str | None = None,
) -> dict[str, Any]:
    pkgs = []
    for p in packages or []:
        if isinstance(p, dict):
            pkgs.append({"arch": "", "origin": None, **p})
        else:
            pkgs.append(
                {"name": p[0], "version": p[1], "arch": "", "origin": None}
            )
    return {
        "schema": 1,
        "hostname": hostname,
        "os_family": os_family,
        "os_release": "test-release",
        "arch": "amd64",
        "pkg_manager": pkg_manager,
        "client_version": "1",
        "collected_at": "2026-11-28T05:17:03Z",
        "packages": pkgs,
        "docker": {
            "present": docker_present or bool(images),
            "error": docker_error,
            "images": images or [],
        },
    }


def image(
    repository: str,
    tag: str,
    image_id: str,
    digest: str | None = None,
    **kw: Any,
) -> dict[str, Any]:
    return {
        "repository": repository,
        "tag": tag,
        "image_id": image_id,
        "digest": digest,
        "size": kw.get("size", "148MB"),
        "created_at": kw.get("created_at", "2026-09-26 19:09:11 -0400 EDT"),
    }


@pytest.fixture
def store(tmp_path) -> Store:
    s = Store(tmp_path / "store.db")
    yield s
    s.close()


@pytest.fixture
def fleet(store: Store) -> Store:
    """Three hosts: two FreeBSD on differing versions, one Debian with Docker."""
    store.replace_host_manifest(
        report("fbsd-a", [("nginx", "1.28.0"), ("python311", "3.11.14")])
    )
    store.replace_host_manifest(
        report("fbsd-b", [("nginx", "1.28.0"), ("python311", "3.11.9")])
    )
    store.replace_host_manifest(
        report(
            "deb-a",
            [
                {"name": "nginx", "version": "1.18.0-6ubuntu14.6", "arch": "amd64"},
                {"name": "libfoo", "version": "1.0", "arch": "amd64"},
                {"name": "libfoo", "version": "1.0", "arch": "i386"},
            ],
            os_family="ubuntu",
            pkg_manager="dpkg",
            images=[
                image("example.test/app", "latest", "sha256:aaa", "sha256:d1"),
                image("<none>", "<none>", "sha256:bbb", None),
            ],
        )
    )
    return store


@pytest.fixture
def client(tmp_path) -> TestClient:
    cfg = make_config(tmp_path)
    app = create_app(cfg)
    with TestClient(app) as c:
        # The store the app built, so tests can backdate a report time without
        # sleeping. `app` is the BearerAuth wrapper; `app.app` is the FastAPI.
        c.store = app.app.state.store
        yield c


@pytest.fixture
def read_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {READ_TOKEN}"}


@pytest.fixture
def ingest_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {INGEST_TOKEN}"}


def age_host(store: Store, hostname: str, seconds: int) -> None:
    """Backdate a host's server-clock report time."""
    with store.tx() as c:
        c.execute(
            "UPDATE hosts SET reported_at=? WHERE hostname=?",
            (int(time.time()) - seconds, hostname),
        )


@pytest.fixture
def anyio_backend():
    """Run the async MCP tests on asyncio only, not trio as well."""
    return "asyncio"
