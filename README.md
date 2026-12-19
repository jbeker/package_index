# package_index

Tracks which packages are installed on which hosts across a mixed FreeBSD and
Linux fleet, plus which Docker images and versions exist where. Clients run from
cron and report in; the server keeps the current state in SQLite behind a REST
API and an MCP endpoint. No web UI.

It answers the questions that otherwise mean SSH-ing to ten machines:

```
which hosts have nginx, and at what versions?       GET /v1/packages/nginx
what has been upgraded on some hosts but not others? GET /v1/skew
which host has stopped reporting?                    GET /v1/stale
which hosts run a stale build of this image tag?     GET /v1/images/<repo>
```

## What it stores, and what it does not

**Current state only.** Each report replaces that host's manifest wholesale.
There is no history and no change log, so "what changed last week" is not a
question this can answer. That was a deliberate trade for a much simpler store.

**No upgrade or vulnerability data.** A package being old here says nothing
about whether a newer version exists. Collection never touches the network, so
it works on hosts with no route to a package repository.

**System packages only** — `pkg` on FreeBSD, `dpkg` on Debian/Ubuntu. Not pip,
npm, snap, flatpak, or ports built from source.

**Docker images, not containers.** Image size is stored as the human string
docker prints ("1.37GB"), not a number: getting real bytes needs a
`docker image inspect` per image, which is a hundred-plus extra calls on a busy
host for data nobody queries numerically.

## Server

```sh
echo "PKGINDEX_INGEST_TOKEN=$(openssl rand -hex 32)" > .env
echo "PKGINDEX_READ_TOKEN=$(openssl rand -hex 32)"  >> .env
docker compose up -d
curl -fsS localhost:8000/healthz
```

That pulls `$DOCKER_REGISTRY/package-index:latest`. Set `DOCKER_REGISTRY` (for
example `registry.example.com`, no trailing slash) in the shell environment or
in `.env`. To build from source instead, uncomment `build: .` in
`docker-compose.yml` and pass `--build`.

`./build_and_push.sh [tag]` publishes a new image to `$DOCKER_REGISTRY`. It
refuses to run on a dirty tree or with unpushed commits, so a pushed tag always
corresponds to a commit reachable on origin.

TLS is out of scope — run it behind whatever reverse proxy already terminates
TLS. `/docs` serves the OpenAPI schema.

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `PKGINDEX_INGEST_TOKEN` | — | **Required.** Submit + read. The app exits rather than start without it, so a missing secret is a restart loop instead of an open ingest endpoint. |
| `PKGINDEX_READ_TOKEN` | = ingest token | Read-only credential. Set it to hand out access that cannot overwrite a manifest. |
| `PKGINDEX_DB` | `/data/pkgindex.db` | SQLite path. Keep it on the volume. |
| `PKGINDEX_BIND` | `0.0.0.0:8000` | |
| `PKGINDEX_STALE_HOURS` | `36` | When a host counts as stale. Tolerates one missed daily run, not two. |
| `PKGINDEX_MAX_BODY_BYTES` | `8000000` | Largest accepted body, compressed. |
| `PKGINDEX_MAX_DECOMPRESSED_BYTES` | `33554432` | Cap on how far a gzipped body may inflate. |

### Auth

Two bearer tokens. Reads accept either; writes (`PUT`, `DELETE`) accept only the
ingest token, so a read token handed to an MCP client cannot overwrite a host's
manifest. `/healthz` and the OpenAPI schema need no token.

One shared ingest token across the fleet, with the server trusting the hostname
in the payload. The accepted limitation: **any host holding that token can write
any host's manifest.** On a private network that is a fair trade against
distributing and rotating one secret per host, and the data is not sensitive. If
that changes, per-host tokens are a small additive change.

## Clients

One file, standard library only, no virtualenv, no install step. It targets
Python 3.8+ because fleet hosts carry a range of interpreter versions.

```sh
install -o root -m 0755 clients/pkgindex-report.py /usr/local/bin/pkgindex-report
install -o root -m 0600 /dev/null /usr/local/etc/pkgindex-report.json
$EDITOR /usr/local/etc/pkgindex-report.json   # see pkgindex-report.json.example
```

```json
{"url": "http://inventory.example:8000", "token": "<ingest token>", "hostname": "this-host"}
```

`hostname` is explicit so API keys stay stable and match whatever names you
already use elsewhere; it falls back to the short `gethostname()`.

Check it before scheduling it — `--dry-run` prints the payload and makes no
request:

```sh
/usr/local/bin/pkgindex-report --dry-run | head -40
/usr/local/bin/pkgindex-report --verbose
```

### Scheduling

Root's crontab, daily, with the minute staggered per host so a fleet does not
all report at once:

```cron
# FreeBSD: /etc/cron.d/pkgindex or root's crontab.
# NOTE the explicit interpreter. FreeBSD's cron runs with PATH=/usr/bin:/bin,
# which excludes /usr/local/bin, so the `env python3` shebang resolves when you
# run it by hand and fails under cron.
37 4 * * * /usr/local/bin/python3.11 /usr/local/bin/pkgindex-report --jitter 120

# Linux
37 4 * * * /usr/bin/python3 /usr/local/bin/pkgindex-report --jitter 120
```

Run it as root: root can always reach `/var/run/docker.sock`, so there is no
`docker` group membership to arrange.

### How it behaves when something breaks

**Nothing is printed on success.** cron mails the job owner when a job produces
*output*, not when it exits non-zero, so silence is what keeps a working daily
job from mailing every day. Failures exit non-zero and go to syslog under
`pkgindex-report`, which is visible without mail. `--verbose` adds progress on
stderr for interactive runs.

**A partial collection is never submitted.** The server replaces a manifest
wholesale, so posting a half-collected list would *erase* real data. If the
package manager fails — or returns zero packages — the client exits without
posting and yesterday's manifest stands.

**Docker is optional.** Absent docker is not an error; most hosts do not have
it. Docker present but unreachable is recorded in the payload as
`docker.error` and the packages are still submitted, so the API can distinguish
"no images" from "could not look".

Transient HTTP failures retry three times with backoff. A 4xx does not retry —
it is a configuration problem, and repeating it just makes the same mistake more
often.

## MCP

A streamable-HTTP MCP endpoint is served from the same process at `/mcp`, using
the read token as a bearer credential. Tools: `fleet_summary`, `list_hosts`,
`get_host`, `list_packages`, `find_package`, `search_packages`, `version_skew`,
`stale_hosts`, `list_docker_images`, `find_docker_image`.

Each one wraps the same store method the matching REST route calls, so the two
surfaces cannot drift apart. The server instructions tell the model what the
data is *not*, which matters more than usual here — without it a model will
happily infer upgrade availability or change history that does not exist.

## Two things worth knowing about the data model

**Version skew is computed per package manager, never across.** FreeBSD's
`nginx 1.28.0` and Ubuntu's `nginx 1.18.0-6ubuntu14.6` are not a version
disagreement. On a mixed fleet, comparing across managers would make `/v1/skew`
useless — every shared package name would read as drift.

**Image skew is computed on the image ID, not the manifest digest.**
`docker image ls --digests` emits one row per manifest digest, so a multi-arch
image such as `postgres:18-alpine` legitimately appears twice on a single host
with the same ID and tag. Comparing digests would report skew for a one-host
repository; the image ID is the local build identity, which is what the question
is actually about.

## Development

```sh
uv sync
uv run pytest
PKGINDEX_DB=/tmp/pkgindex.db PKGINDEX_INGEST_TOKEN=dev PKGINDEX_BIND=127.0.0.1:8099 \
  uv run package-index
```

### Verifying a host's manifest is actually right

The manifest is only correct if it matches what the package manager itself says.
Compare `package_count` and `image_count` from `GET /v1/hosts/<host>` against:

```sh
pkg query -a '%n' | wc -l                                  # FreeBSD
dpkg-query -W -f='${db:Status-Abbrev}\n' | grep -c '^ii'   # Debian/Ubuntu
docker image ls --digests --format '{{.ID}}' | wc -l       # Docker rows
```

A count that is close but not equal is the interesting failure. The usual cause
is the dpkg status filter: `dpkg -l | wc -l` overcounts because dpkg also lists
`rc` packages, which are removed but still have config files on disk.

## License

AGPL-3.0-or-later — see [LICENSE](LICENSE).
