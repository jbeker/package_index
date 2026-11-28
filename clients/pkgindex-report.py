#!/usr/bin/env python3
"""Collect this host's installed packages and Docker images; PUT them to the API.

Standard library only, and deliberately conservative syntax: this runs under
whatever python3 a FreeBSD or Linux host happens to carry, so it targets 3.8+.

Two things about it are not obvious:

Nothing is printed on success, on any code path, unless --verbose is given. cron
mails the job owner when a job produces *output*, not when it exits non-zero, so
staying silent is what keeps a working daily job from mailing every day. Failures
still exit non-zero and go to syslog, so they are visible without mail.

A partial collection is never submitted. The server replaces a host's manifest
wholesale, so posting a half-collected package list would *erase* real data. If
the package manager fails, this exits without posting anything and leaves
yesterday's manifest in place. Docker is the exception: it is optional, so a
Docker failure is recorded in the payload and the packages are still sent.

The cron line must name the interpreter explicitly rather than relying on the
shebang: FreeBSD's cron runs with PATH=/usr/bin:/bin, which does not include
/usr/local/bin, so `env python3` resolves interactively and fails under cron.
"""

from __future__ import annotations

import argparse
import gzip
import json
import platform
import random
import shutil
import socket
import subprocess
import sys
import syslog
import time
import urllib.error
import urllib.parse
import urllib.request

CLIENT_VERSION = "1"
SCHEMA = 1

DEFAULT_CONFIG = "/usr/local/etc/pkgindex-report.json"
COMMAND_TIMEOUT = 120
RETRY_DELAYS = (5, 20)


class CollectionError(Exception):
    """A failure that must stop the run before anything is submitted."""


# -- shelling out ---------------------------------------------------------


def run_cmd(argv):
    """Run a command, returning (rc, stdout, stderr). Never raises on rc != 0."""
    try:
        proc = subprocess.run(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=COMMAND_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 1, "", "timed out after %ds" % COMMAND_TIMEOUT
    except OSError as exc:
        return 1, "", str(exc)
    return (
        proc.returncode,
        proc.stdout.decode("utf-8", "replace"),
        proc.stderr.decode("utf-8", "replace"),
    )


def first_line(text):
    for line in text.splitlines():
        line = line.strip()
        if line:
            return line[:200]
    return ""


# -- host facts -----------------------------------------------------------


def detect_os():
    system = platform.system()
    if system == "Linux":
        os_id, pretty = "linux", system
        try:
            with open("/etc/os-release") as fh:
                fields = {}
                for line in fh:
                    key, _, value = line.partition("=")
                    fields[key.strip()] = value.strip().strip('"')
            os_id = fields.get("ID", "linux")
            pretty = fields.get("PRETTY_NAME", platform.release())
        except OSError:
            pass
        return os_id, pretty
    return system.lower(), platform.release()


def detect_pkg_manager():
    """Detect by binary, not by distro name, so unusual Debian derivatives work."""
    if shutil.which("pkg"):
        return "pkg"
    if shutil.which("dpkg-query"):
        return "dpkg"
    raise CollectionError("no supported package manager found (looked for pkg, dpkg-query)")


# -- package collection ---------------------------------------------------


def collect_pkg(run=run_cmd):
    """FreeBSD pkg(8).

    `pkg -N` first: it checks that a package database exists without touching the
    network. Anything implying `pkg update` would hang on a host with no route to
    the repo, which is exactly the kind of host this inventory is for.
    """
    rc, _, err = run(["pkg", "-N"])
    if rc != 0:
        raise CollectionError("pkg -N failed: %s" % (first_line(err) or "rc=%d" % rc))

    rc, out, err = run(["pkg", "query", "-a", "%n\t%v\t%q\t%o"])
    if rc != 0:
        raise CollectionError("pkg query failed: %s" % (first_line(err) or "rc=%d" % rc))
    return parse_pkg(out)


def parse_pkg(text):
    packages = []
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != 4:
            continue
        name, version, arch, origin = fields
        packages.append(
            {
                "name": name,
                "version": version,
                "arch": arch,
                "origin": origin or None,
            }
        )
    return packages


def collect_dpkg(run=run_cmd):
    rc, out, err = run(
        [
            "dpkg-query",
            "-W",
            "-f=${Package}\t${Version}\t${Architecture}\t${db:Status-Abbrev}\t${source:Package}\n",
        ]
    )
    if rc != 0:
        raise CollectionError(
            "dpkg-query failed: %s" % (first_line(err) or "rc=%d" % rc)
        )
    return parse_dpkg(out)


def parse_dpkg(text):
    """Parse dpkg-query output, keeping only genuinely installed packages.

    The status field is the whole reason it is requested: dpkg also lists `rc`
    packages, which are removed but still have config files on disk. Counting
    those is why a naive `dpkg -l | wc -l` overcounts.
    """
    packages = []
    for line in text.splitlines():
        if not line.strip():
            continue
        fields = line.split("\t")
        if len(fields) != 5:
            continue
        name, version, arch, status, source = fields
        if not status.strip().startswith("ii"):
            continue
        if not name or not version:
            continue
        packages.append(
            {
                "name": name,
                "version": version,
                "arch": arch,
                "origin": source or None,
            }
        )
    return packages


# -- docker collection ----------------------------------------------------


def collect_docker(run=run_cmd):
    """Docker images, if Docker is here and willing to talk.

    Returns the `docker` sub-object of the payload. Absent Docker is not an
    error: most hosts do not have it. A present-but-broken Docker records why in
    `error` so the API can show the difference between "no images" and "could
    not look".
    """
    if shutil.which("docker") is None:
        return {"present": False, "error": None, "images": []}

    rc, out, err = run(
        ["docker", "image", "ls", "--digests", "--no-trunc", "--format", "{{json .}}"]
    )
    if rc != 0:
        return {
            "present": True,
            "error": first_line(err) or "docker image ls exited %d" % rc,
            "images": [],
        }
    return {"present": True, "error": None, "images": parse_docker(out)}


def parse_docker(text):
    images = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        image_id = row.get("ID") or ""
        if not image_id:
            continue
        digest = row.get("Digest") or ""
        images.append(
            {
                # Repository and tag are stored exactly as docker prints them,
                # '<none>' included: a dangling image still occupies disk and is
                # worth being able to see.
                "repository": row.get("Repository") or "<none>",
                "tag": row.get("Tag") or "<none>",
                "image_id": image_id,
                "digest": None if digest in ("", "<none>") else digest,
                "size": row.get("Size") or None,
                "created_at": row.get("CreatedAt") or None,
            }
        )
    return images


# -- payload --------------------------------------------------------------


def build_report(hostname, run=run_cmd):
    manager = detect_pkg_manager()
    os_family, os_release = detect_os()
    packages = collect_pkg(run) if manager == "pkg" else collect_dpkg(run)
    if not packages:
        # An empty list would wipe the host's stored manifest. A real host always
        # has packages, so an empty collection means something went wrong in a
        # way that did not set a non-zero exit code.
        raise CollectionError("%s reported zero packages; refusing to submit" % manager)

    return {
        "schema": SCHEMA,
        "hostname": hostname,
        "os_family": os_family,
        "os_release": os_release,
        "arch": platform.machine(),
        "pkg_manager": manager,
        "client_version": CLIENT_VERSION,
        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "packages": packages,
        "docker": collect_docker(run),
    }


# -- submission -----------------------------------------------------------


def submit(url, token, report, timeout=30, use_gzip=True, log=lambda m: None):
    endpoint = "%s/v1/hosts/%s/manifest" % (
        url.rstrip("/"),
        urllib.parse.quote(report["hostname"], safe=""),
    )
    body = json.dumps(report).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer %s" % token,
        "User-Agent": "pkgindex-report/%s" % CLIENT_VERSION,
    }
    if use_gzip:
        # mtime=0 so an unchanged inventory compresses to identical bytes.
        body = gzip.compress(body, mtime=0)
        headers["Content-Encoding"] = "gzip"

    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(attempts):
        request = urllib.request.Request(
            endpoint, data=body, headers=headers, method="PUT"
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = first_line(exc.read().decode("utf-8", "replace"))
            if 400 <= exc.code < 500:
                # A 4xx is a configuration or payload problem. Retrying it just
                # makes the same mistake more often.
                raise CollectionError(
                    "server rejected report: HTTP %d %s" % (exc.code, detail)
                )
            last = "HTTP %d %s" % (exc.code, detail)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last = str(exc)

        if attempt < attempts - 1:
            delay = RETRY_DELAYS[attempt]
            delay = delay * (0.5 + random.random())
            log("submit failed (%s); retrying in %.0fs" % (last, delay))
            time.sleep(delay)

    raise CollectionError("submit failed after %d attempts: %s" % (attempts, last))


# -- entry point ----------------------------------------------------------


def load_config(path, required=True):
    try:
        with open(path) as fh:
            return json.load(fh)
    except FileNotFoundError:
        if required:
            raise CollectionError("config file not found: %s" % path)
        return {}
    except ValueError as exc:
        raise CollectionError("config file %s is not valid JSON: %s" % (path, exc))


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Report installed packages and Docker images to a package_index server."
    )
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="JSON config file")
    parser.add_argument("--url", help="server base URL (overrides config)")
    parser.add_argument("--hostname", help="name to report as (overrides config)")
    parser.add_argument("--timeout", type=float, default=30.0)
    parser.add_argument(
        "--jitter",
        type=int,
        default=0,
        metavar="SECONDS",
        help="sleep up to this long before collecting, to spread out a fleet",
    )
    parser.add_argument("--no-gzip", action="store_true", help="send uncompressed")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the payload and make no HTTP request",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="report progress on stderr"
    )
    args = parser.parse_args(argv)

    syslog.openlog("pkgindex-report", syslog.LOG_PID, syslog.LOG_DAEMON)

    def log(message):
        if args.verbose:
            sys.stderr.write(message + "\n")

    try:
        config = load_config(args.config, required=not (args.url or args.dry_run))
        url = args.url or config.get("url")
        token = config.get("token", "")
        hostname = (
            args.hostname
            or config.get("hostname")
            or socket.gethostname().split(".")[0]
        )
        if not args.dry_run:
            if not url:
                raise CollectionError("no server url configured")
            if not token:
                raise CollectionError("no token configured in %s" % args.config)

        if args.jitter:
            delay = random.uniform(0, args.jitter)
            log("sleeping %.0fs of jitter" % delay)
            time.sleep(delay)

        log("collecting on %s" % hostname)
        report = build_report(hostname)
        log(
            "collected %d packages, %d images"
            % (len(report["packages"]), len(report["docker"]["images"]))
        )
        if report["docker"]["error"]:
            log("docker: %s" % report["docker"]["error"])

        if args.dry_run:
            json.dump(report, sys.stdout, indent=2, sort_keys=True)
            sys.stdout.write("\n")
            return 0

        result = submit(
            url,
            token,
            report,
            timeout=args.timeout,
            use_gzip=not args.no_gzip,
            log=log,
        )
        log(
            "accepted: %d packages, %d images at %s"
            % (result["packages"], result["images"], result["reported_at"])
        )
        return 0

    except CollectionError as exc:
        # syslog, not stderr: both OS families ship syslog somewhere useful, and
        # writing to stderr here would mail the cron owner on every failed run.
        syslog.syslog(syslog.LOG_ERR, str(exc))
        log("error: %s" % exc)
        return 1
    except Exception as exc:  # unexpected, but must not produce cron mail either
        syslog.syslog(syslog.LOG_ERR, "unhandled %s: %s" % (type(exc).__name__, exc))
        log("unhandled error: %s" % exc)
        return 1
    finally:
        syslog.closelog()


if __name__ == "__main__":
    sys.exit(main())
