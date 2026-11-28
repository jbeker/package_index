"""Request models for ingest.

Read responses are plain dicts straight out of the store — they are already the
shape the API promises, and a second set of models would only be a place for the
two to drift apart.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

# Caps exist so a malformed or hostile client cannot make the server allocate
# unboundedly. The real-world maxima on a fleet like this are ~2000 and ~150.
MAX_PACKAGES = 50_000
MAX_IMAGES = 5_000


class Package(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    version: str = Field(min_length=1, max_length=256)
    arch: str = Field(default="", max_length=64)
    origin: str | None = Field(default=None, max_length=256)


class Image(BaseModel):
    repository: str = Field(min_length=1, max_length=512)
    tag: str = Field(min_length=1, max_length=256)
    image_id: str = Field(min_length=1, max_length=256)
    digest: str | None = Field(default=None, max_length=256)
    size: str | None = Field(default=None, max_length=64)
    created_at: str | None = Field(default=None, max_length=64)


class Docker(BaseModel):
    present: bool = False
    error: str | None = Field(default=None, max_length=512)
    images: list[Image] = Field(default_factory=list, max_length=MAX_IMAGES)


class Report(BaseModel):
    schema_version: int = Field(default=1, alias="schema")
    hostname: str = Field(min_length=1, max_length=253)
    os_family: str | None = Field(default=None, max_length=64)
    os_release: str | None = Field(default=None, max_length=256)
    arch: str | None = Field(default=None, max_length=64)
    pkg_manager: str | None = Field(default=None, max_length=32)
    client_version: str | None = Field(default=None, max_length=32)
    collected_at: str | None = Field(default=None, max_length=64)
    packages: list[Package] = Field(default_factory=list, max_length=MAX_PACKAGES)
    docker: Docker = Field(default_factory=Docker)

    model_config = {"populate_by_name": True}
