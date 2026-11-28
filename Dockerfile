FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Dependencies first so source edits do not invalidate the layer.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY README.md ./
COPY src ./src
RUN uv sync --locked --no-dev

RUN useradd --system --uid 10001 --shell /usr/sbin/nologin pkgindex \
    && mkdir /data && chown pkgindex:pkgindex /data

USER pkgindex

ENV PATH="/app/.venv/bin:$PATH" \
    PKGINDEX_DB=/data/pkgindex.db \
    PKGINDEX_BIND=0.0.0.0:8000

EXPOSE 8000

# --healthcheck is a subcommand of the app itself, so the image needs no curl.
HEALTHCHECK --interval=60s --timeout=5s --start-period=15s --retries=3 \
    CMD ["package-index", "--healthcheck"]

CMD ["package-index"]
