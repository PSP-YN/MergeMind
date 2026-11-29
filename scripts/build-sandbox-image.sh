#!/usr/bin/env bash
set -euo pipefail

IMAGE="${MERGEMIND_SANDBOX_TEST_IMAGE:-mergemind-sandbox:py312}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

docker build \
  --pull \
  --file "$ROOT/sandbox/Dockerfile" \
  --tag "$IMAGE" \
  "$ROOT/sandbox"

echo "Built MergeMind isolated Python test image: $IMAGE"
