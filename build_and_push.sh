#!/usr/bin/env bash
set -euo pipefail

# The registry comes from the environment, not the repository: it is deployment
# detail, and one value in a shell profile serves every project built this way.
#
#     export DOCKER_REGISTRY=registry.example.com
#
# No default. A guess would either push somewhere real by accident or fail deep
# inside `docker push` with a misleading error.
REGISTRY="${DOCKER_REGISTRY:-}"
if [[ -z "${REGISTRY}" ]]; then
    echo "error: DOCKER_REGISTRY is not set; export it (e.g. registry.example.com) and retry." >&2
    exit 1
fi
REGISTRY="${REGISTRY%/}"  # tolerate a trailing slash

IMAGE="${REGISTRY}/package-index"
TAG="${1:-latest}"
PLATFORM="${PLATFORM:-linux/amd64}"

# Refuse to build unless the working tree is clean and fully pushed to origin,
# so a pushed image always corresponds to a commit reachable on the remote.
if [[ -n "$(git status --porcelain)" ]]; then
    echo "error: working tree has uncommitted changes; commit or stash them first." >&2
    git status --short >&2
    exit 1
fi

upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)"
if [[ -z "${upstream}" ]]; then
    echo "error: current branch has no upstream; push it to origin first." >&2
    exit 1
fi

git fetch --quiet
if [[ -n "$(git rev-list "${upstream}..HEAD")" ]]; then
    echo "error: HEAD has commits not pushed to ${upstream}; push them first." >&2
    exit 1
fi

docker build --platform "${PLATFORM}" --no-cache -t "${IMAGE}:${TAG}" .
docker push "${IMAGE}:${TAG}"
