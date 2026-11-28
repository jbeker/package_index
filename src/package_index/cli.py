"""Console entry point."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request

from .config import Config, ConfigError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="package-index")
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="probe a running server's /healthz and exit 0/1 (used by HEALTHCHECK)",
    )
    args = parser.parse_args(argv)

    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1

    if args.healthcheck:
        return _healthcheck(cfg)

    import uvicorn

    from .app import create_app

    uvicorn.run(create_app(cfg), host=cfg.host, port=cfg.port, access_log=False)
    return 0


def _healthcheck(cfg: Config) -> int:
    """Probe over HTTP so the image needs no curl layer."""
    url = f"http://127.0.0.1:{cfg.port}/healthz"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:  # noqa: S310
            if resp.status != 200:
                print(f"healthz returned {resp.status}", file=sys.stderr)
                return 1
            json.load(resp)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        print(f"healthz failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
