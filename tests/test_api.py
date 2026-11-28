from __future__ import annotations

import gzip
import json

from conftest import INGEST_TOKEN, READ_TOKEN, age_host, image, report


def put(client, hostname, body, headers, **kw):
    return client.put(f"/v1/hosts/{hostname}/manifest", json=body, headers=headers, **kw)


# -- auth -----------------------------------------------------------------


def test_healthz_needs_no_auth(client):
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "hosts": 0,
        "packages": 0,
        "unique_packages": 0,
        "images": 0,
        "unique_repositories": 0,
        "oldest_report": None,
        "newest_report": None,
    }


def test_openapi_schema_is_open(client):
    assert client.get("/openapi.json").status_code == 200


def test_reads_require_a_token(client):
    assert client.get("/v1/hosts").status_code == 401
    assert client.get("/v1/hosts", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/v1/hosts", headers={"Authorization": READ_TOKEN}).status_code == 401
    assert client.get("/v1/hosts", headers={"Authorization": f"Bearer {READ_TOKEN}"}).status_code == 200


def test_ingest_token_also_reads(client, ingest_headers):
    assert client.get("/v1/hosts", headers=ingest_headers).status_code == 200


def test_read_token_cannot_write(client, read_headers, ingest_headers):
    """The read token goes to MCP clients; a model must not overwrite a manifest."""
    assert put(client, "h1", report("h1", [("a", "1")]), read_headers).status_code == 401
    assert put(client, "h1", report("h1", [("a", "1")]), ingest_headers).status_code == 200
    assert client.delete("/v1/hosts/h1", headers=read_headers).status_code == 401
    assert client.delete("/v1/hosts/h1", headers=ingest_headers).status_code == 204


# -- ingest ---------------------------------------------------------------


def test_ingest_happy_path(client, ingest_headers, read_headers):
    body = report(
        "h1",
        [("nginx", "1.28.0")],
        images=[image("r/app", "latest", "sha256:a", "sha256:d")],
    )
    r = put(client, "h1", body, ingest_headers)
    assert r.status_code == 200
    assert r.json()["packages"] == 1
    assert r.json()["images"] == 1
    assert r.json()["previous_reported_at"] is None

    host = client.get("/v1/hosts/h1", headers=read_headers).json()
    assert host["package_count"] == 1
    assert host["stale"] is False


def test_gzip_body_matches_plain_body(client, ingest_headers, read_headers):
    body = report("h1", [("a", "1"), ("b", "2")])
    raw = json.dumps(body).encode()

    r = client.put(
        "/v1/hosts/h1/manifest",
        content=gzip.compress(raw, mtime=0),
        headers={
            **ingest_headers,
            "Content-Encoding": "gzip",
            "Content-Type": "application/json",
        },
    )
    assert r.status_code == 200
    assert r.json()["packages"] == 2
    assert len(client.get("/v1/hosts/h1/packages", headers=read_headers).json()["packages"]) == 2


def test_oversized_raw_body_rejected(tmp_path, ingest_headers):
    from fastapi.testclient import TestClient

    from conftest import make_config
    from package_index.app import create_app

    with TestClient(create_app(make_config(tmp_path, max_body_bytes=500))) as c:
        body = report("h1", [(f"pkg{i}", "1") for i in range(100)])
        assert put(c, "h1", body, ingest_headers).status_code == 413


def test_gzip_bomb_rejected_without_inflating_it(tmp_path, ingest_headers):
    """A small compressed body must not be allowed to inflate without bound."""
    from fastapi.testclient import TestClient

    from conftest import make_config
    from package_index.app import create_app

    cfg = make_config(tmp_path, max_decompressed_bytes=1_000_000)
    bomb = gzip.compress(b"\0" * 200_000_000, mtime=0)
    assert len(bomb) < 250_000, "the point is that it is small on the wire"

    with TestClient(create_app(cfg)) as c:
        r = c.put(
            "/v1/hosts/h1/manifest",
            content=bomb,
            headers={
                **ingest_headers,
                "Content-Encoding": "gzip",
                "Content-Type": "application/json",
            },
        )
    assert r.status_code == 413


def test_malformed_gzip_rejected(client, ingest_headers):
    r = client.put(
        "/v1/hosts/h1/manifest",
        content=b"not actually gzip",
        headers={**ingest_headers, "Content-Encoding": "gzip"},
    )
    assert r.status_code == 400


def test_non_json_body_rejected(client, ingest_headers):
    r = client.put(
        "/v1/hosts/h1/manifest",
        content=b"{definitely not json",
        headers={**ingest_headers, "Content-Type": "application/json"},
    )
    assert r.status_code == 400


def test_unknown_schema_rejected(client, ingest_headers):
    body = report("h1", [("a", "1")])
    body["schema"] = 2
    assert put(client, "h1", body, ingest_headers).status_code == 400


def test_path_body_hostname_mismatch_rejected(client, ingest_headers):
    assert put(client, "h1", report("h2", [("a", "1")]), ingest_headers).status_code == 409


def test_invalid_shape_rejected(client, ingest_headers):
    assert put(client, "h1", {"schema": 1}, ingest_headers).status_code == 422
    bad = report("h1", [("a", "1")])
    bad["packages"][0].pop("version")
    assert put(client, "h1", bad, ingest_headers).status_code == 422


# -- reads ----------------------------------------------------------------


def seed(client, ingest_headers):
    put(client, "fbsd-a", report("fbsd-a", [("nginx", "1.28.0"), ("py", "3.11.14")]), ingest_headers)
    put(client, "fbsd-b", report("fbsd-b", [("nginx", "1.28.0"), ("py", "3.11.9")]), ingest_headers)
    put(
        client,
        "deb-a",
        report(
            "deb-a",
            [{"name": "nginx", "version": "1.18.0", "arch": "amd64"}],
            os_family="ubuntu",
            pkg_manager="dpkg",
            images=[image("ghcr.io/foo/bar", "latest", "sha256:a", "sha256:d")],
        ),
        ingest_headers,
    )


def test_unknown_host_is_404(client, read_headers):
    assert client.get("/v1/hosts/nope", headers=read_headers).status_code == 404
    assert client.get("/v1/hosts/nope/packages", headers=read_headers).status_code == 404
    assert client.get("/v1/hosts/nope/images", headers=read_headers).status_code == 404
    assert client.delete("/v1/hosts/nope", headers={"Authorization": f"Bearer {INGEST_TOKEN}"}).status_code == 404


def test_cross_fleet_package_lookup(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    pkg = client.get("/v1/packages/nginx", headers=read_headers).json()
    assert pkg["host_count"] == 3
    assert pkg["by_pkg_manager"]["pkg"]["versions"] == {"1.28.0": ["fbsd-a", "fbsd-b"]}
    assert client.get("/v1/packages/absent", headers=read_headers).status_code == 404


def test_skew_endpoint(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    rows = client.get("/v1/skew", headers=read_headers).json()
    assert [(r["name"], r["pkg_manager"]) for r in rows] == [("py", "pkg")]

    filtered = client.get("/v1/skew?pkg_manager=dpkg", headers=read_headers).json()
    assert filtered == []


def test_package_search_and_pagination(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    assert [p["name"] for p in client.get("/v1/packages?q=ngin", headers=read_headers).json()] == ["nginx"]
    page = client.get("/v1/packages?limit=1&offset=1", headers=read_headers).json()
    assert len(page) == 1
    assert client.get("/v1/packages?limit=0", headers=read_headers).status_code == 422


def test_stale_endpoint(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    assert client.get("/v1/stale", headers=read_headers).json()["overdue"] == []

    age_host(client.store, "fbsd-b", 40 * 3600)
    overdue = client.get("/v1/stale", headers=read_headers).json()
    assert [h["hostname"] for h in overdue["overdue"]] == ["fbsd-b"]
    assert overdue["max_age_hours"] == 36

    # An explicit window overrides the configured default.
    tight = client.get("/v1/stale?hours=1", headers=read_headers).json()
    assert [h["hostname"] for h in tight["overdue"]] == ["fbsd-b"]
    assert client.get("/v1/stale?hours=100", headers=read_headers).json()["overdue"] == []


def test_image_repository_with_slashes_in_path(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    r = client.get("/v1/images/ghcr.io/foo/bar", headers=read_headers)
    assert r.status_code == 200
    assert r.json()["repository"] == "ghcr.io/foo/bar"
    assert r.json()["tags"]["latest"]["image_skew"] is False


def test_image_listing_filters(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    assert len(client.get("/v1/images", headers=read_headers).json()) == 1
    assert len(client.get("/v1/images?repository=ghcr", headers=read_headers).json()) == 1
    assert len(client.get("/v1/images?tag=nope", headers=read_headers).json()) == 0


def test_stats_and_healthz_agree(client, ingest_headers, read_headers):
    seed(client, ingest_headers)
    stats = client.get("/v1/stats", headers=read_headers).json()
    health = client.get("/healthz").json()
    assert stats["hosts"] == health["hosts"] == 3
    assert stats["unique_packages"] == 2
    assert stats["images"] == 1
