"""Environment-driven configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    db_path: str
    ingest_token: str
    read_token: str
    host: str
    port: int
    max_body_bytes: int
    max_decompressed_bytes: int
    stale_seconds: int

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = os.environ if env is None else env

        ingest = (e.get("PKGINDEX_INGEST_TOKEN") or "").strip()
        if not ingest:
            # Compose substitutes an undefined variable with "", so an unset
            # secret must fail here rather than silently leave ingest open.
            raise ConfigError(
                "PKGINDEX_INGEST_TOKEN is required and must not be empty"
            )

        # An unset read token defaults to the ingest token, so reads are never
        # anonymous by accident. Set it explicitly to hand out read-only access.
        read = (e.get("PKGINDEX_READ_TOKEN") or "").strip() or ingest

        bind = e.get("PKGINDEX_BIND", "0.0.0.0:8000")
        host, _, port = bind.rpartition(":")
        if not host or not port.isdigit():
            raise ConfigError(f"PKGINDEX_BIND must be host:port, got {bind!r}")

        return cls(
            db_path=e.get("PKGINDEX_DB", "/data/pkgindex.db"),
            ingest_token=ingest,
            read_token=read,
            host=host,
            port=int(port),
            max_body_bytes=int(e.get("PKGINDEX_MAX_BODY_BYTES", 8_000_000)),
            max_decompressed_bytes=int(
                e.get("PKGINDEX_MAX_DECOMPRESSED_BYTES", 33_554_432)
            ),
            stale_seconds=int(e.get("PKGINDEX_STALE_HOURS", 36)) * 3600,
        )
