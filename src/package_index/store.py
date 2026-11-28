"""SQLite store for the current package and Docker image state of each host.

Current state only: a submission replaces that host's manifest wholesale. There is
no change log and no snapshot history, so every query here answers "what is true
now", qualified by the host's `reported_at`.

Two schema choices worth knowing about:

`reported_at` is an integer epoch on the *server* clock, not a string. SQLite's
`datetime('now')` renders `YYYY-MM-DD HH:MM:SS` while clients send
`YYYY-MM-DDTHH:MM:SSZ`; comparing those as strings is wrong, and wrong silently,
because 'T' sorts above ' '. All age arithmetic is therefore integer. The client's
own `collected_at` is kept as an opaque string for display only — client clocks
drift and must never drive a comparison.

`packages.arch` is `NOT NULL DEFAULT ''` and part of the primary key, because dpkg
multi-arch legitimately installs `libfoo:amd64` and `libfoo:i386` side by side. A
`(host_id, name)` key would silently drop one of them.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1"

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS hosts (
    id             INTEGER PRIMARY KEY,
    hostname       TEXT NOT NULL UNIQUE,
    os_family      TEXT,                   -- freebsd | debian | ubuntu | ...
    os_release     TEXT,
    arch           TEXT,
    pkg_manager    TEXT,                   -- pkg | dpkg
    client_version TEXT,
    docker_present INTEGER NOT NULL DEFAULT 0,
    docker_error   TEXT,                   -- set when docker exists but failed
    collected_at   TEXT,                   -- client clock, ISO-8601. DISPLAY ONLY.
    reported_at    INTEGER NOT NULL,       -- server clock, unix seconds
    package_count  INTEGER NOT NULL DEFAULT 0,
    image_count    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS packages (
    host_id INTEGER NOT NULL REFERENCES hosts(id) ON DELETE CASCADE,
    name    TEXT NOT NULL,
    version TEXT NOT NULL,
    arch    TEXT NOT NULL DEFAULT '',     -- dpkg multi-arch; ABI string on FreeBSD
    origin  TEXT,                         -- FreeBSD pkg origin; source pkg on dpkg
    PRIMARY KEY (host_id, name, arch)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS packages_name ON packages(name);

CREATE TABLE IF NOT EXISTS docker_images (
    id          INTEGER PRIMARY KEY,
    host_id     INTEGER NOT NULL REFERENCES hosts(id) ON DELETE CASCADE,
    repository  TEXT NOT NULL,            -- docker's string verbatim, incl. '<none>'
    tag         TEXT NOT NULL,            -- verbatim, incl. '<none>'
    image_id    TEXT NOT NULL,            -- config digest, full (--no-trunc)
    digest      TEXT,                     -- manifest digest; NULL when '<none>'
    size        TEXT,                     -- docker's human string, not parsed
    created_at  TEXT,
    -- digest is part of the key because `docker image ls --digests` emits one
    -- row per manifest digest: a multi-arch image such as postgres:18-alpine
    -- appears twice with the same ID, repository and tag, differing only here.
    UNIQUE (host_id, image_id, repository, tag, digest)
);
CREATE INDEX IF NOT EXISTS docker_images_host ON docker_images(host_id);
CREATE INDEX IF NOT EXISTS docker_images_repo ON docker_images(repository, tag);
"""


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False because uvicorn runs sync endpoints in a
        # threadpool; `self.lock` is what actually serialises access.
        # isolation_level=None hands transaction control to tx(), which needs it
        # to issue BEGIN IMMEDIATE.
        self.conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None
        )
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
            "ON CONFLICT(key) DO NOTHING",
            (SCHEMA_VERSION,),
        )

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """A write transaction.

        BEGIN IMMEDIATE, not the default deferred begin: two clients reporting at
        the same moment would otherwise both take a read lock and then deadlock
        trying to upgrade it, surfacing as SQLITE_BUSY after the busy_timeout.
        Taking the write lock up front makes the second writer simply wait.
        """
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            yield self.conn

    # -- ingest ---------------------------------------------------------

    def replace_host_manifest(self, report: dict[str, Any]) -> dict[str, Any]:
        """Replace one host's packages and images in a single transaction.

        A failure anywhere rolls the whole thing back, leaving the previous
        manifest in place. For a current-state-only store that is the right
        failure mode: a stale manifest beats a half-written one. It is also why
        the client must never submit a partial collection — see its docstring.
        """
        packages = report.get("packages") or []
        docker = report.get("docker") or {}
        images = docker.get("images") or []
        reported_at = int(time.time())

        with self.tx() as c:
            prev = c.execute(
                "SELECT reported_at FROM hosts WHERE hostname=?",
                (report["hostname"],),
            ).fetchone()

            # ON CONFLICT DO UPDATE rather than INSERT OR REPLACE: REPLACE would
            # delete the conflicting row, firing ON DELETE CASCADE and reassigning
            # hosts.id. The child rows do need clearing, but explicitly, below.
            host_id = c.execute(
                """INSERT INTO hosts
                     (hostname, os_family, os_release, arch, pkg_manager,
                      client_version, docker_present, docker_error, collected_at,
                      reported_at, package_count, image_count)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(hostname) DO UPDATE SET
                     os_family=excluded.os_family,
                     os_release=excluded.os_release,
                     arch=excluded.arch,
                     pkg_manager=excluded.pkg_manager,
                     client_version=excluded.client_version,
                     docker_present=excluded.docker_present,
                     docker_error=excluded.docker_error,
                     collected_at=excluded.collected_at,
                     reported_at=excluded.reported_at,
                     package_count=excluded.package_count,
                     image_count=excluded.image_count
                   RETURNING id""",
                (
                    report["hostname"],
                    report.get("os_family"),
                    report.get("os_release"),
                    report.get("arch"),
                    report.get("pkg_manager"),
                    report.get("client_version"),
                    1 if docker.get("present") else 0,
                    docker.get("error"),
                    report.get("collected_at"),
                    reported_at,
                    len(packages),
                    len(images),
                ),
            ).fetchone()[0]

            c.execute("DELETE FROM packages WHERE host_id=?", (host_id,))
            c.execute("DELETE FROM docker_images WHERE host_id=?", (host_id,))
            c.executemany(
                "INSERT INTO packages (host_id, name, version, arch, origin) "
                "VALUES (?,?,?,?,?)",
                [
                    (
                        host_id,
                        p["name"],
                        p["version"],
                        p.get("arch") or "",
                        p.get("origin"),
                    )
                    for p in packages
                ],
            )
            c.executemany(
                """INSERT INTO docker_images
                     (host_id, repository, tag, image_id, digest, size, created_at)
                   VALUES (?,?,?,?,?,?,?)""",
                [
                    (
                        host_id,
                        i["repository"],
                        i["tag"],
                        i["image_id"],
                        i.get("digest"),
                        i.get("size"),
                        i.get("created_at"),
                    )
                    for i in images
                ],
            )

        return {
            "hostname": report["hostname"],
            "packages": len(packages),
            "images": len(images),
            "reported_at": reported_at,
            "previous_reported_at": prev["reported_at"] if prev else None,
        }

    def delete_host(self, hostname: str) -> bool:
        with self.tx() as c:
            cur = c.execute("DELETE FROM hosts WHERE hostname=?", (hostname,))
            return cur.rowcount > 0

    # -- hosts ----------------------------------------------------------

    def summary(self) -> dict[str, Any]:
        with self.read() as c:
            row = c.execute(
                """SELECT (SELECT COUNT(*) FROM hosts)         AS hosts,
                          (SELECT COUNT(*) FROM packages)      AS packages,
                          (SELECT COUNT(DISTINCT name) FROM packages)
                                                               AS unique_packages,
                          (SELECT COUNT(*) FROM docker_images) AS images,
                          (SELECT COUNT(DISTINCT repository) FROM docker_images)
                                                               AS unique_repositories,
                          (SELECT MIN(reported_at) FROM hosts) AS oldest_report,
                          (SELECT MAX(reported_at) FROM hosts) AS newest_report"""
            ).fetchone()
        return dict(row)

    def hosts(self, stale_seconds: int) -> list[dict[str, Any]]:
        with self.read() as c:
            rows = c.execute("SELECT * FROM hosts ORDER BY hostname").fetchall()
        return [self._host_dict(r, stale_seconds) for r in rows]

    def host(self, hostname: str, stale_seconds: int) -> dict[str, Any] | None:
        with self.read() as c:
            row = c.execute(
                "SELECT * FROM hosts WHERE hostname=?", (hostname,)
            ).fetchone()
        return self._host_dict(row, stale_seconds) if row else None

    def stale_hosts(self, stale_seconds: int) -> list[dict[str, Any]]:
        return [h for h in self.hosts(stale_seconds) if h["stale"]]

    @staticmethod
    def _host_dict(row: sqlite3.Row, stale_seconds: int) -> dict[str, Any]:
        d = dict(row)
        d.pop("id", None)
        d["docker_present"] = bool(d["docker_present"])
        age = int(time.time()) - d["reported_at"]
        d["age_seconds"] = age
        d["stale"] = age > stale_seconds
        return d

    # -- packages -------------------------------------------------------

    def host_packages(
        self, hostname: str, q: str | None = None
    ) -> list[dict[str, Any]]:
        sql = """SELECT p.name, p.version, p.arch, p.origin
                   FROM packages p JOIN hosts h ON h.id = p.host_id
                  WHERE h.hostname = ?"""
        params: list[Any] = [hostname]
        if q:
            sql += " AND p.name LIKE ? ESCAPE '\\'"
            params.append(f"%{_escape_like(q)}%")
        sql += " ORDER BY p.name, p.arch"
        with self.read() as c:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

    def packages(
        self, q: str | None = None, limit: int = 500, offset: int = 0
    ) -> list[dict[str, Any]]:
        sql = """SELECT name,
                        COUNT(DISTINCT host_id) AS host_count,
                        COUNT(DISTINCT version) AS version_count
                   FROM packages"""
        params: list[Any] = []
        if q:
            sql += " WHERE name LIKE ? ESCAPE '\\'"
            params.append(f"%{_escape_like(q)}%")
        sql += " GROUP BY name ORDER BY name LIMIT ? OFFSET ?"
        params += [limit, offset]
        with self.read() as c:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

    def package(self, name: str) -> dict[str, Any] | None:
        """Where one package is installed, grouped by package manager.

        Versions are grouped per manager and never across them: FreeBSD's
        `nginx 1.28.0` and Ubuntu's `nginx 1.18.0-6ubuntu14.6` are not a version
        disagreement, and reporting them as one would make `skew` useless on a
        mixed fleet.
        """
        with self.read() as c:
            rows = c.execute(
                """SELECT h.hostname, h.pkg_manager, p.version, p.arch, p.origin
                     FROM packages p JOIN hosts h ON h.id = p.host_id
                    WHERE p.name = ? ORDER BY h.hostname, p.arch""",
                (name,),
            ).fetchall()
        if not rows:
            return None
        by_manager: dict[str, dict[str, Any]] = {}
        for r in rows:
            mgr = r["pkg_manager"] or "unknown"
            versions = by_manager.setdefault(mgr, {"versions": {}})["versions"]
            versions.setdefault(r["version"], []).append(r["hostname"])
        for info in by_manager.values():
            info["version_count"] = len(info["versions"])
            info["skew"] = info["version_count"] > 1
        return {
            "name": name,
            "host_count": len({r["hostname"] for r in rows}),
            "hosts": [dict(r) for r in rows],
            "by_pkg_manager": by_manager,
        }

    def skew(
        self, min_hosts: int = 2, pkg_manager: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """Packages on >= min_hosts hosts carrying more than one version.

        Grouped by (pkg_manager, name) for the reason given in `package`.
        """
        sql = """SELECT h.pkg_manager                AS pkg_manager,
                        p.name                       AS name,
                        COUNT(DISTINCT p.host_id)    AS host_count,
                        COUNT(DISTINCT p.version)    AS version_count
                   FROM packages p JOIN hosts h ON h.id = p.host_id"""
        params: list[Any] = []
        if pkg_manager:
            sql += " WHERE h.pkg_manager = ?"
            params.append(pkg_manager)
        sql += """ GROUP BY h.pkg_manager, p.name
                  HAVING host_count >= ? AND version_count > 1
                   ORDER BY version_count DESC, p.name
                   LIMIT ?"""
        params += [min_hosts, limit]

        with self.read() as c:
            groups = c.execute(sql, params).fetchall()
            out = []
            for g in groups:
                rows = c.execute(
                    """SELECT h.hostname, p.version
                         FROM packages p JOIN hosts h ON h.id = p.host_id
                        WHERE p.name = ? AND h.pkg_manager IS ?
                        ORDER BY h.hostname""",
                    (g["name"], g["pkg_manager"]),
                ).fetchall()
                versions: dict[str, list[str]] = {}
                for r in rows:
                    versions.setdefault(r["version"], []).append(r["hostname"])
                out.append(
                    {
                        "name": g["name"],
                        "pkg_manager": g["pkg_manager"],
                        "host_count": g["host_count"],
                        "version_count": g["version_count"],
                        "versions": versions,
                    }
                )
        return out

    # -- docker ---------------------------------------------------------

    def host_images(self, hostname: str) -> list[dict[str, Any]]:
        with self.read() as c:
            rows = c.execute(
                """SELECT i.repository, i.tag, i.image_id, i.digest, i.size,
                          i.created_at
                     FROM docker_images i JOIN hosts h ON h.id = i.host_id
                    WHERE h.hostname = ? ORDER BY i.repository, i.tag""",
                (hostname,),
            ).fetchall()
        return [dict(r) for r in rows]

    def images(
        self,
        repository: str | None = None,
        tag: str | None = None,
        limit: int = 500,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        sql = """SELECT h.hostname, i.repository, i.tag, i.image_id, i.digest,
                        i.size, i.created_at
                   FROM docker_images i JOIN hosts h ON h.id = i.host_id
                  WHERE 1=1"""
        params: list[Any] = []
        if repository:
            sql += " AND i.repository LIKE ? ESCAPE '\\'"
            params.append(f"%{_escape_like(repository)}%")
        if tag:
            sql += " AND i.tag = ?"
            params.append(tag)
        sql += " ORDER BY i.repository, i.tag, h.hostname LIMIT ? OFFSET ?"
        params += [limit, offset]
        with self.read() as c:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

    def image_repository(self, repository: str) -> dict[str, Any] | None:
        """One repository across the fleet, with per-tag build disagreement.

        `image_skew` is the useful bit: the same `repository:tag` resolving to
        more than one image ID means hosts are running different builds of what
        looks like the same image — usually one that has not re-pulled `latest`.

        Skew is computed on the image ID, not the manifest digest. A single host
        legitimately holds several digests for one tag (one per platform in a
        multi-arch manifest list), so comparing digests would report skew for a
        one-host repository. The image ID is the local build identity, which is
        what the question is actually about.
        """
        with self.read() as c:
            rows = c.execute(
                """SELECT h.hostname, i.tag, i.image_id, i.digest, i.size,
                          i.created_at
                     FROM docker_images i JOIN hosts h ON h.id = i.host_id
                    WHERE i.repository = ? ORDER BY i.tag, h.hostname""",
                (repository,),
            ).fetchall()
        if not rows:
            return None

        tags: dict[str, dict[str, Any]] = {}
        for r in rows:
            entry = tags.setdefault(r["tag"], {"_by_build": {}})
            # Collapse the per-digest rows back into one entry per host+build.
            build = entry["_by_build"].setdefault(
                (r["hostname"], r["image_id"]),
                {
                    "hostname": r["hostname"],
                    "image_id": r["image_id"],
                    "digests": [],
                    "size": r["size"],
                    "created_at": r["created_at"],
                },
            )
            if r["digest"]:
                build["digests"].append(r["digest"])

        for entry in tags.values():
            builds = list(entry.pop("_by_build").values())
            entry["hosts"] = builds
            entry["image_skew"] = len({b["image_id"] for b in builds}) > 1

        return {
            "repository": repository,
            "host_count": len({r["hostname"] for r in rows}),
            "tags": tags,
        }


def _escape_like(s: str) -> str:
    """Escape LIKE wildcards so a user-supplied `q` matches literally."""
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
