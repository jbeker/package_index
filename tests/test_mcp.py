from __future__ import annotations

import json

import pytest
from conftest import age_host, image, report
from fastmcp import Client

from package_index.mcp import build_mcp

EXPECTED_TOOLS = {
    "fleet_summary",
    "list_hosts",
    "get_host",
    "list_packages",
    "find_package",
    "search_packages",
    "version_skew",
    "stale_hosts",
    "list_docker_images",
    "find_docker_image",
}


@pytest.fixture
def mcp(fleet):
    return build_mcp(fleet, stale_seconds=36 * 3600)


async def call(mcp, _tool, /, **kwargs):
    # Positional-only so a tool argument named `name` cannot collide with it.
    async with Client(mcp) as c:
        result = await c.call_tool(_tool, kwargs)
    return result.data


@pytest.mark.anyio
async def test_tool_surface_is_exactly_as_documented(mcp):
    async with Client(mcp) as c:
        tools = await c.list_tools()
    assert {t.name for t in tools} == EXPECTED_TOOLS
    # Every tool carries a description, or a model has to guess what it does.
    assert all(t.description for t in tools)


@pytest.mark.anyio
async def test_instructions_state_what_the_data_is_not(mcp):
    text = mcp.instructions
    for claim in ["Current state only", "no history", "vulnerability"]:
        assert claim in text


@pytest.mark.anyio
async def test_fleet_summary(mcp):
    assert (await call(mcp, "fleet_summary"))["hosts"] == 3


@pytest.mark.anyio
async def test_find_package_matches_rest_implementation(mcp, fleet):
    """The one test that keeps 'one implementation' honest."""
    via_mcp = await call(mcp, "find_package", name="nginx")
    via_store = fleet.package("nginx")
    assert json.loads(json.dumps(via_mcp)) == json.loads(json.dumps(via_store))


@pytest.mark.anyio
async def test_version_skew_is_per_package_manager(mcp):
    rows = await call(mcp, "version_skew")
    assert [(r["name"], r["pkg_manager"]) for r in rows] == [("python311", "pkg")]


@pytest.mark.anyio
async def test_stale_hosts(mcp, fleet):
    assert await call(mcp, "stale_hosts") == []
    age_host(fleet, "fbsd-b", 40 * 3600)
    assert [h["hostname"] for h in await call(mcp, "stale_hosts")] == ["fbsd-b"]
    assert await call(mcp, "stale_hosts", hours=100) == []


@pytest.mark.anyio
async def test_docker_tools(mcp, fleet):
    on_host = await call(mcp, "list_docker_images", hostname="deb-a")
    assert len(on_host) == 2

    fleet.replace_host_manifest(
        report(
            "deb-b",
            images=[image("example.test/app", "latest", "sha256:ccc", "sha256:d2")],
            os_family="ubuntu",
            pkg_manager="dpkg",
        )
    )
    repo = await call(mcp, "find_docker_image", repository="example.test/app")
    assert repo["tags"]["latest"]["image_skew"] is True


@pytest.mark.anyio
async def test_search_and_list_packages(mcp):
    assert [p["name"] for p in await call(mcp, "search_packages", name_contains="ngin")] == ["nginx"]
    assert len(await call(mcp, "list_packages", hostname="deb-a")) == 3
    assert len(await call(mcp, "list_packages", hostname="deb-a", name_contains="libfoo")) == 2


@pytest.mark.anyio
async def test_get_host_absent_returns_none(mcp):
    assert await call(mcp, "get_host", hostname="nope") is None


def test_mounted_mcp_endpoint_serves_over_http(client, read_headers):
    """Guards the lifespan wiring in create_app.

    app.mount() does not run a mounted app's lifespan. Without adopting
    mcp_app.lifespan, this returns a "Task group is not initialized" error
    instead of a session.
    """
    r = client.post(
        "/mcp/",
        headers={
            **read_headers,
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
    )
    assert r.status_code == 200
    assert r.headers.get("mcp-session-id")
    assert "Task group is not initialized" not in r.text


def test_mcp_endpoint_requires_a_token(client):
    r = client.post(
        "/mcp/",
        headers={
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        },
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    )
    assert r.status_code == 401
