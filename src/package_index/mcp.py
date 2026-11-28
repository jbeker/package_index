"""MCP tool surface.

Every tool is a thin wrapper over a `Store` method — the same method the matching
REST route calls. There is deliberately no second implementation of any query, so
the two surfaces cannot drift apart.
"""

from __future__ import annotations

from typing import Any

from fastmcp import FastMCP

from .store import Store

INSTRUCTIONS = """\
Inventory of installed packages and Docker images across a fleet of FreeBSD and
Linux hosts.

What this data is NOT, so you do not infer it:
  - Current state only. There is no history and no change log, so you cannot
    answer "when did this change" or "what changed last week".
  - No upgrade availability and no vulnerability data. A package being old here
    says nothing about whether a newer version exists.
  - Only system packages (pkg on FreeBSD, dpkg on Debian/Ubuntu). Not pip, npm,
    snap or flatpak.
  - Docker image `size` is the human string docker prints ("1.37GB"), not a
    number. Running containers are not tracked, only images.

Every host carries `reported_at` (server clock, when its last report landed) and
`age_seconds`. Qualify answers with that age: a `stale` host's manifest describes
what it had when it last reported, not what it has now. Use `stale_hosts` before
concluding a package is absent from the fleet — it may just be an unreported host.

Package versions are grouped per package manager and never compared across them.
FreeBSD's `nginx 1.28.0` and Ubuntu's `nginx 1.18.0-6ubuntu14.6` are not a version
disagreement.
"""


def build_mcp(store: Store, stale_seconds: int) -> FastMCP:
    mcp: FastMCP = FastMCP(name="package-index", instructions=INSTRUCTIONS)

    @mcp.tool
    def fleet_summary() -> dict[str, Any]:
        """Counts across the whole fleet: hosts, packages, images, report ages."""
        return store.summary()

    @mcp.tool
    def list_hosts() -> list[dict[str, Any]]:
        """Every host that has reported, with counts, report age and staleness."""
        return store.hosts(stale_seconds)

    @mcp.tool
    def get_host(hostname: str) -> dict[str, Any] | None:
        """One host's metadata, including any Docker collection error."""
        return store.host(hostname, stale_seconds)

    @mcp.tool
    def list_packages(
        hostname: str, name_contains: str | None = None
    ) -> list[dict[str, Any]]:
        """Packages installed on one host, optionally filtered by name substring."""
        return store.host_packages(hostname, name_contains)

    @mcp.tool
    def find_package(name: str) -> dict[str, Any] | None:
        """Which hosts have a package, at which versions, grouped by manager.

        Takes an exact package name. Use search_packages for substring matching.
        """
        return store.package(name)

    @mcp.tool
    def search_packages(
        name_contains: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """Package names matching a substring, with host and version counts."""
        return store.packages(name_contains, limit=limit)

    @mcp.tool
    def version_skew(
        min_hosts: int = 2, pkg_manager: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Packages on several hosts that disagree on version, within one manager.

        The main drift query: it finds software that has been upgraded on some
        hosts but not others.
        """
        return store.skew(min_hosts, pkg_manager, limit)

    @mcp.tool
    def stale_hosts(hours: int | None = None) -> list[dict[str, Any]]:
        """Hosts whose last report is older than `hours` (default: server config).

        A host missing from this list is reporting normally. A host that never
        installed the client never appears anywhere, including here.
        """
        seconds = stale_seconds if hours is None else hours * 3600
        return store.stale_hosts(seconds)

    @mcp.tool
    def list_docker_images(
        hostname: str | None = None,
        repository_contains: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Docker images across the fleet, or on one host."""
        if hostname:
            return store.host_images(hostname)
        return store.images(repository_contains, limit=limit)

    @mcp.tool
    def find_docker_image(repository: str) -> dict[str, Any] | None:
        """One image repository across hosts, with per-tag build disagreement.

        `image_skew` on a tag means two hosts hold different builds of the same
        `repository:tag` — usually a host that has not re-pulled `latest`.
        """
        return store.image_repository(repository)

    return mcp
