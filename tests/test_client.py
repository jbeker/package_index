"""Tests for the standalone client.

The client is not an importable module — it is a single file copied to hosts — so
it is loaded by path.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
CLIENT_PATH = Path(__file__).parent.parent / "clients" / "pkgindex-report.py"


def load_client():
    spec = importlib.util.spec_from_file_location("pkgindex_report", CLIENT_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def client_mod():
    return load_client()


def fake_run(responses):
    """Build a run_cmd stand-in. Keys are matched against the first two argv words."""
    calls = []

    def run(argv):
        calls.append(argv)
        key = " ".join(argv[:2])
        if key not in responses:
            raise AssertionError("unexpected command: %r" % (argv,))
        return responses[key]

    run.calls = calls
    return run


# -- pkg ------------------------------------------------------------------


def test_parse_pkg(client_mod):
    packages = client_mod.parse_pkg((FIXTURES / "pkg_query.txt").read_text())
    assert len(packages) == 5
    assert packages[0] == {
        "name": "nginx",
        "version": "1.30.6_18,3",  # commas and underscores must survive intact
        "arch": "FreeBSD:14:amd64",
        "origin": "www/nginx",
    }
    assert packages[2]["name"] == "py311-setuptools"


def test_parse_pkg_skips_malformed_and_blank_lines(client_mod):
    assert client_mod.parse_pkg("\n\nonly-two\tfields\n") == []


def test_collect_pkg_preflights_without_network(client_mod):
    run = fake_run(
        {
            "pkg -N": (0, "", ""),
            "pkg query": (0, (FIXTURES / "pkg_query.txt").read_text(), ""),
        }
    )
    assert len(client_mod.collect_pkg(run)) == 5
    assert run.calls[0] == ["pkg", "-N"], "pkg -N must come first"
    assert not any("update" in " ".join(c) for c in run.calls), "must not hit the network"


def test_collect_pkg_fails_loudly_when_db_missing(client_mod):
    run = fake_run({"pkg -N": (1, "", "pkg: package database non-existent")})
    with pytest.raises(client_mod.CollectionError, match="pkg -N failed"):
        client_mod.collect_pkg(run)


# -- dpkg -----------------------------------------------------------------


def test_parse_dpkg_drops_not_installed_and_keeps_multiarch(client_mod):
    packages = client_mod.parse_dpkg((FIXTURES / "dpkg_query.txt").read_text())
    names = [(p["name"], p["arch"]) for p in packages]

    # 'rc' is removed-but-config-present and 'iU' is half-installed: neither is
    # installed software, and counting them is why `dpkg -l | wc -l` overcounts.
    assert ("removed-but-configured", "amd64") not in names
    assert ("halfinstalled", "amd64") not in names

    # Multi-arch pairs are distinct packages and must both survive.
    assert ("libfoo", "amd64") in names
    assert ("libfoo", "i386") in names
    assert len(packages) == 4

    assert packages[2] == {
        "name": "nginx-core",
        "version": "1.18.0-6ubuntu14.6",
        "arch": "amd64",
        "origin": "nginx",
    }


def test_collect_dpkg_error_is_fatal(client_mod):
    run = fake_run({"dpkg-query -W": (2, "", "dpkg-query: error")})
    with pytest.raises(client_mod.CollectionError, match="dpkg-query failed"):
        client_mod.collect_dpkg(run)


# -- docker ---------------------------------------------------------------


def test_parse_docker_keeps_dangling_and_nulls_none_digest(client_mod):
    images = client_mod.parse_docker((FIXTURES / "docker_images.jsonl").read_text())
    assert len(images) == 3

    assert images[0]["repository"] == "example.test/app"
    assert images[0]["digest"].startswith("sha256:9ac1")
    assert images[0]["size"] == "148MB"  # kept as docker's human string

    dangling = images[1]
    assert dangling["repository"] == "<none>"
    assert dangling["tag"] == "<none>"
    assert dangling["digest"] is None, "'<none>' digest must become null, not a string"


def test_parse_docker_skips_unparseable_lines(client_mod):
    assert client_mod.parse_docker('not json\n{"Repository":"r"}\n') == []


def test_collect_docker_absent_is_not_an_error(client_mod, monkeypatch):
    monkeypatch.setattr(client_mod.shutil, "which", lambda _: None)
    assert client_mod.collect_docker() == {
        "present": False,
        "error": None,
        "images": [],
    }


def test_collect_docker_failure_is_recorded_not_raised(client_mod, monkeypatch):
    monkeypatch.setattr(client_mod.shutil, "which", lambda _: "/usr/bin/docker")
    run = fake_run(
        {
            "docker image": (
                1,
                "",
                "Cannot connect to the Docker daemon at unix:///var/run/docker.sock.\n",
            )
        }
    )
    result = client_mod.collect_docker(run)
    assert result["present"] is True
    assert "Cannot connect" in result["error"]
    assert result["images"] == []


def test_collect_docker_timeout_is_recorded(client_mod, monkeypatch):
    monkeypatch.setattr(client_mod.shutil, "which", lambda _: "/usr/bin/docker")

    def run(argv):
        return 1, "", "timed out after 120s"

    assert "timed out" in client_mod.collect_docker(run)["error"]


# -- payload --------------------------------------------------------------


def test_build_report_refuses_to_submit_an_empty_package_list(
    client_mod, monkeypatch
):
    """An empty manifest would erase the host's real data on the server."""
    monkeypatch.setattr(client_mod, "detect_pkg_manager", lambda: "pkg")
    run = fake_run({"pkg -N": (0, "", ""), "pkg query": (0, "", "")})
    with pytest.raises(client_mod.CollectionError, match="zero packages"):
        client_mod.build_report("h1", run)


def test_build_report_shape(client_mod, monkeypatch):
    monkeypatch.setattr(client_mod, "detect_pkg_manager", lambda: "pkg")
    monkeypatch.setattr(client_mod, "detect_os", lambda: ("freebsd", "14.3-RELEASE-p3"))
    monkeypatch.setattr(client_mod.shutil, "which", lambda _: None)
    run = fake_run(
        {
            "pkg -N": (0, "", ""),
            "pkg query": (0, (FIXTURES / "pkg_query.txt").read_text(), ""),
        }
    )
    report = client_mod.build_report("fbsd-a", run)

    assert report["schema"] == 1
    assert report["hostname"] == "fbsd-a"
    assert report["os_family"] == "freebsd"
    assert report["pkg_manager"] == "pkg"
    assert report["collected_at"].endswith("Z")
    assert len(report["packages"]) == 5
    assert report["docker"]["present"] is False


def test_detect_pkg_manager_prefers_binaries_over_platform(client_mod, monkeypatch):
    monkeypatch.setattr(
        client_mod.shutil, "which", lambda name: "/x" if name == "dpkg-query" else None
    )
    assert client_mod.detect_pkg_manager() == "dpkg"

    monkeypatch.setattr(client_mod.shutil, "which", lambda _: None)
    with pytest.raises(client_mod.CollectionError, match="no supported package manager"):
        client_mod.detect_pkg_manager()


# -- submission -----------------------------------------------------------


def test_submit_does_not_retry_4xx(client_mod, monkeypatch):
    import urllib.error

    attempts = []

    def urlopen(request, timeout=None):
        attempts.append(request)
        raise urllib.error.HTTPError(
            request.full_url, 409, "Conflict", {}, _BodyStub(b'{"detail":"mismatch"}')
        )

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(client_mod.time, "sleep", lambda _: None)

    with pytest.raises(client_mod.CollectionError, match="HTTP 409"):
        client_mod.submit("http://x", "t", {"hostname": "h1"})
    assert len(attempts) == 1, "a 4xx is a config error; retrying repeats the mistake"


def test_submit_retries_5xx_then_fails(client_mod, monkeypatch):
    import urllib.error

    attempts = []

    def urlopen(request, timeout=None):
        attempts.append(request)
        raise urllib.error.HTTPError(
            request.full_url, 503, "Unavailable", {}, _BodyStub(b"down")
        )

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(client_mod.time, "sleep", lambda _: None)

    with pytest.raises(client_mod.CollectionError, match="after 3 attempts"):
        client_mod.submit("http://x", "t", {"hostname": "h1"})
    assert len(attempts) == 3


def test_submit_sends_gzip_and_bearer_token(client_mod, monkeypatch):
    import gzip

    captured = {}

    def urlopen(request, timeout=None):
        captured["request"] = request
        return _RespStub(b'{"packages":5,"images":0,"reported_at":1}')

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    report = {"hostname": "fbsd-a", "packages": [{"name": "x"}]}
    client_mod.submit("http://example.test/", "sekrit", report)

    request = captured["request"]
    assert request.method == "PUT"
    assert request.full_url == "http://example.test/v1/hosts/fbsd-a/manifest"
    assert request.get_header("Authorization") == "Bearer sekrit"
    assert request.get_header("Content-encoding") == "gzip"
    assert json.loads(gzip.decompress(request.data)) == report


def test_submit_url_encodes_the_hostname(client_mod, monkeypatch):
    captured = {}

    def urlopen(request, timeout=None):
        captured["url"] = request.full_url
        return _RespStub(b'{"packages":1,"images":0,"reported_at":1}')

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    client_mod.submit("http://x", "t", {"hostname": "odd/name"}, use_gzip=False)
    assert captured["url"] == "http://x/v1/hosts/odd%2Fname/manifest"


# -- cron behaviour -------------------------------------------------------


def test_failure_is_silent_on_stdout_and_stderr(client_mod, monkeypatch, capsys, tmp_path):
    """cron mails on OUTPUT, not on exit status. A broken run must stay quiet."""
    monkeypatch.setattr(
        client_mod, "load_config", lambda *a, **k: {"url": "http://x", "token": "t"}
    )
    monkeypatch.setattr(
        client_mod,
        "build_report",
        lambda *a, **k: (_ for _ in ()).throw(client_mod.CollectionError("boom")),
    )

    rc = client_mod.main(["--config", str(tmp_path / "c.json")])
    captured = capsys.readouterr()

    assert rc == 1, "the non-zero exit is what a systemd timer or a human sees"
    assert captured.out == ""
    assert captured.err == ""


def test_verbose_reports_on_stderr_only(client_mod, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(
        client_mod, "load_config", lambda *a, **k: {"url": "http://x", "token": "t"}
    )
    monkeypatch.setattr(
        client_mod,
        "build_report",
        lambda *a, **k: (_ for _ in ()).throw(client_mod.CollectionError("boom")),
    )

    client_mod.main(["--config", str(tmp_path / "c.json"), "--verbose"])
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "boom" in captured.err


def test_dry_run_prints_json_and_makes_no_request(
    client_mod, monkeypatch, capsys
):
    monkeypatch.setattr(client_mod, "detect_pkg_manager", lambda: "pkg")
    monkeypatch.setattr(client_mod, "detect_os", lambda: ("freebsd", "14.3"))
    monkeypatch.setattr(client_mod.shutil, "which", lambda _: None)
    # collect_pkg rather than run_cmd: build_report binds run_cmd as a default
    # argument at definition time, so patching the module attribute misses it.
    monkeypatch.setattr(
        client_mod,
        "collect_pkg",
        lambda run=None: client_mod.parse_pkg((FIXTURES / "pkg_query.txt").read_text()),
    )

    def boom(*a, **k):
        raise AssertionError("--dry-run must not make an HTTP request")

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", boom)

    rc = client_mod.main(["--hostname", "h1", "--dry-run"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["hostname"] == "h1"
    assert len(payload["packages"]) == 5


def test_missing_config_is_an_error_not_a_crash(client_mod, capsys, tmp_path):
    rc = client_mod.main(["--config", str(tmp_path / "absent.json")])
    assert rc == 1
    assert capsys.readouterr() == ("", "")


# -- stubs ----------------------------------------------------------------


class _BodyStub:
    """HTTPError treats its `fp` as a file object and closes it."""

    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        return None


class _RespStub:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False
