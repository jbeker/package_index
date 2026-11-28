from __future__ import annotations

import sqlite3
import threading

import pytest
from conftest import age_host, image, report

from package_index.store import Store


def test_schema_applies_twice_and_sets_pragmas(tmp_path):
    path = tmp_path / "s.db"
    Store(path).close()
    s = Store(path)  # re-opening must not fail on existing objects
    assert s.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert s.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert (
        s.conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[
            0
        ]
        == "1"
    )
    s.close()


def test_replace_drops_packages_absent_from_new_manifest(store: Store):
    store.replace_host_manifest(report("h1", [("a", "1"), ("b", "1")]))
    store.replace_host_manifest(report("h1", [("a", "2")]))

    pkgs = store.host_packages("h1")
    assert [(p["name"], p["version"]) for p in pkgs] == [("a", "2")]
    assert store.host("h1", 3600)["package_count"] == 1


def test_replace_leaves_other_hosts_untouched(store: Store):
    store.replace_host_manifest(report("h1", [("a", "1")]))
    store.replace_host_manifest(report("h2", [("b", "1")]))
    store.replace_host_manifest(report("h1", [("a", "2"), ("c", "9")]))

    assert [(p["name"], p["version"]) for p in store.host_packages("h2")] == [
        ("b", "1")
    ]


def test_failed_replace_rolls_back_to_previous_manifest(store: Store, monkeypatch):
    store.replace_host_manifest(report("h1", [("a", "1"), ("b", "1")]))

    # A package row missing its version fails the INSERT partway through, after
    # the DELETE has already run inside the same transaction.
    bad = report("h1", [("c", "3")])
    bad["packages"].append({"name": "d", "arch": "", "origin": None})

    with pytest.raises(KeyError):
        store.replace_host_manifest(bad)

    pkgs = {(p["name"], p["version"]) for p in store.host_packages("h1")}
    assert pkgs == {("a", "1"), ("b", "1")}, "previous manifest must survive"


def test_delete_host_cascades(store: Store):
    store.replace_host_manifest(
        report("h1", [("a", "1")], images=[image("r", "t", "sha256:x")])
    )
    assert store.delete_host("h1") is True
    assert store.host("h1", 3600) is None
    assert store.summary() == {
        "hosts": 0,
        "packages": 0,
        "unique_packages": 0,
        "images": 0,
        "unique_repositories": 0,
        "oldest_report": None,
        "newest_report": None,
    }
    assert store.delete_host("h1") is False


def test_multiarch_packages_coexist(store: Store):
    store.replace_host_manifest(
        report(
            "h1",
            [
                {"name": "libfoo", "version": "1.0", "arch": "amd64"},
                {"name": "libfoo", "version": "1.0", "arch": "i386"},
            ],
            pkg_manager="dpkg",
        )
    )
    assert len(store.host_packages("h1")) == 2


def test_resubmitting_identical_manifest_updates_reported_at(store: Store):
    first = store.replace_host_manifest(report("h1", [("a", "1")]))
    age_host(store, "h1", 600)
    second = store.replace_host_manifest(report("h1", [("a", "1")]))

    assert second["previous_reported_at"] == first["reported_at"] - 600
    assert second["reported_at"] >= first["reported_at"]


def test_staleness_uses_server_clock_integers(store: Store):
    store.replace_host_manifest(report("fresh", [("a", "1")]))
    store.replace_host_manifest(report("old", [("a", "1")]))
    age_host(store, "old", 40 * 3600)

    stale = {h["hostname"] for h in store.stale_hosts(36 * 3600)}
    assert stale == {"old"}
    assert store.host("fresh", 36 * 3600)["stale"] is False


def test_skew_never_groups_across_package_managers(fleet: Store):
    rows = {(r["name"], r["pkg_manager"]): r for r in fleet.skew(min_hosts=2)}

    # python311 differs between the two FreeBSD hosts -> real skew.
    assert ("python311", "pkg") in rows
    assert rows[("python311", "pkg")]["version_count"] == 2

    # nginx is 1.28.0 on both FreeBSD hosts and a Debian version on the third.
    # Grouped per manager that is no disagreement at all.
    assert ("nginx", "pkg") not in rows
    assert ("nginx", "dpkg") not in rows


def test_package_groups_versions_by_manager(fleet: Store):
    pkg = fleet.package("nginx")
    assert pkg["host_count"] == 3
    assert pkg["by_pkg_manager"]["pkg"]["skew"] is False
    assert pkg["by_pkg_manager"]["pkg"]["versions"] == {
        "1.28.0": ["fbsd-a", "fbsd-b"]
    }
    assert pkg["by_pkg_manager"]["dpkg"]["versions"] == {
        "1.18.0-6ubuntu14.6": ["deb-a"]
    }
    assert fleet.package("nonexistent") is None


def test_query_substring_treats_wildcards_literally(fleet: Store):
    assert fleet.host_packages("fbsd-a", "%") == []
    assert len(fleet.host_packages("fbsd-a", "ngin")) == 1


def test_image_skew_detected_across_hosts(store: Store):
    store.replace_host_manifest(
        report("h1", images=[image("r/app", "latest", "sha256:a", "sha256:d1")])
    )
    store.replace_host_manifest(
        report("h2", images=[image("r/app", "latest", "sha256:b", "sha256:d2")])
    )
    store.replace_host_manifest(
        report("h3", images=[image("r/same", "latest", "sha256:c", "sha256:dd")])
    )
    store.replace_host_manifest(
        report("h4", images=[image("r/same", "latest", "sha256:c", "sha256:dd")])
    )

    assert store.image_repository("r/app")["tags"]["latest"]["image_skew"] is True
    assert store.image_repository("r/same")["tags"]["latest"]["image_skew"] is False
    assert store.image_repository("r/absent") is None


def test_dangling_images_are_kept_verbatim(fleet: Store):
    images = fleet.host_images("deb-a")
    assert any(i["repository"] == "<none>" and i["tag"] == "<none>" for i in images)


def test_docker_error_recorded(store: Store):
    store.replace_host_manifest(
        report(
            "h1",
            [("a", "1")],
            docker_present=True,
            docker_error="Cannot connect to the Docker daemon",
        )
    )
    host = store.host("h1", 3600)
    assert host["docker_present"] is True
    assert "Cannot connect" in host["docker_error"]
    assert host["package_count"] == 1, "packages still land when docker fails"


def test_concurrent_writes_to_different_hosts(store: Store):
    """Ten cron jobs landing together must not deadlock. Justifies BEGIN IMMEDIATE."""
    errors: list[Exception] = []

    def worker(name: str) -> None:
        try:
            for i in range(25):
                store.replace_host_manifest(report(name, [("p", str(i))]))
        except Exception as exc:  # pragma: no cover - only on a real failure
            errors.append(exc)

    threads = [
        threading.Thread(target=worker, args=(f"h{i}",)) for i in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert store.summary()["hosts"] == 4


def test_foreign_keys_enforced(store: Store):
    with pytest.raises(sqlite3.IntegrityError):
        with store.tx() as c:
            c.execute(
                "INSERT INTO packages (host_id,name,version,arch) VALUES (999,'x','1','')"
            )


def test_multiarch_digests_on_one_host_are_not_skew(store: Store):
    """`docker image ls --digests` emits one row per manifest digest.

    A multi-arch image such as postgres:18-alpine therefore appears twice on a
    single host with the same ID, repository and tag. That must insert cleanly
    and must not read as hosts disagreeing about the build.
    """
    store.replace_host_manifest(
        report(
            "h1",
            images=[
                image("postgres", "18-alpine", "sha256:same", "sha256:arm64digest"),
                image("postgres", "18-alpine", "sha256:same", "sha256:amd64digest"),
            ],
        )
    )
    repo = store.image_repository("postgres")
    tag = repo["tags"]["18-alpine"]

    assert tag["image_skew"] is False
    assert len(tag["hosts"]) == 1, "the two rows are one host running one build"
    assert sorted(tag["hosts"][0]["digests"]) == [
        "sha256:amd64digest",
        "sha256:arm64digest",
    ]
    assert store.host("h1", 3600)["image_count"] == 2, "raw row count is preserved"


def test_image_skew_compares_builds_across_hosts(store: Store):
    store.replace_host_manifest(
        report("h1", images=[image("r/app", "latest", "sha256:build1", "sha256:d1")])
    )
    store.replace_host_manifest(
        report("h2", images=[image("r/app", "latest", "sha256:build2", "sha256:d2")])
    )
    assert store.image_repository("r/app")["tags"]["latest"]["image_skew"] is True
