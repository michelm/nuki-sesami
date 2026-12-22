#!/usr/bin/env bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
DEPLOY_DIR="$REPO_ROOT/tests/deploy"

if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1 && ! docker --version 2>&1 | grep -qi podman; then
    ENGINE=(docker)
elif command -v podman >/dev/null 2>&1 && { [[ "$(id -u)" -eq 0 ]] || grep -q "^$(id -un):" /etc/subuid 2>/dev/null; }; then
    ENGINE=(podman)
elif command -v podman >/dev/null 2>&1 && sudo -n podman info >/dev/null 2>&1; then
    ENGINE=(sudo podman)
elif command -v docker >/dev/null 2>&1; then
    ENGINE=(docker)
else
    echo "Error: neither podman nor docker found on PATH" >&2
    exit 1
fi

# Build wheel if dist/*.whl is absent
shopt -s nullglob
WHEELS=("$REPO_ROOT"/dist/*.whl)
if [[ ${#WHEELS[@]} -eq 0 ]]; then
    echo "==> Building wheel with hatch..."
    (cd "$REPO_ROOT" && hatch build --clean)
    WHEELS=("$REPO_ROOT"/dist/*.whl)
fi

if [[ ${#WHEELS[@]} -ne 1 ]]; then
    echo "Error: expected exactly 1 wheel in $REPO_ROOT/dist/, found ${#WHEELS[@]}" >&2
    exit 1
fi

WHEEL_NAME="$(basename "${WHEELS[0]}")"
if [[ $# -eq 0 ]]; then
    TARGETS=(docker.io/library/debian:bookworm docker.io/library/debian:trixie)
else
    TARGETS=("$@")
fi

for BASE_IMAGE in "${TARGETS[@]}"; do
    TAG="localhost/nuki-sesami-deploy-test:${BASE_IMAGE##*:}"
    echo "==> Building deployment test image for $BASE_IMAGE (${ENGINE[*]})..."
    "${ENGINE[@]}" build \
        --build-arg "BASE_IMAGE=$BASE_IMAGE" \
        -f "$DEPLOY_DIR/Dockerfile.deploy" \
        -t "$TAG" \
        "$REPO_ROOT"

    echo "==> Running deployment verification in $BASE_IMAGE..."
    "${ENGINE[@]}" run --rm \
        -v "$REPO_ROOT/dist:/dist:ro" \
        "$TAG" \
        /usr/local/bin/verify_deploy.sh "/dist/$WHEEL_NAME"
done

echo "==> Deployment test matrix complete!"
