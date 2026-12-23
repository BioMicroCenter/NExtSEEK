#!/bin/bash
# Run harness.py in a throwaway, network-off container from the local app image, with this checkout's NessieAI
# mounted read-only. Free: no network, so no LLM or paid call is possible. Both embedders are baked into the image.
#
# usage: bash run.sh <work dir> <minilm|bge> [extra docker -e args, e.g. -e HARNESS_MODE=replay]
# The work dir holds run/<version>/ catalogs, questions.json and (for replay) replay_turns.json.
# HARNESS_REPO=<another checkout> runs that checkout's code instead of this one's (old code against new code).
set -euo pipefail
WD=$(cd "$1" && pwd); M=$2; shift 2
REPO=$(cd "${HARNESS_REPO:-$(dirname "$0")/../../../..}" && pwd)
case $M in
  minilm) MODEL=sentence-transformers/all-MiniLM-L6-v2 ;;
  bge) MODEL=BAAI/bge-small-en-v1.5 ;;
  *) echo "model must be minilm or bge" >&2; exit 2 ;;
esac
mkdir -p "$WD/tools" && cp "$(dirname "$0")/harness.py" "$WD/tools/harness.py"
timeout -k 10 1800 docker run --rm --network none --memory 3g --user "$(id -u):$(id -g)" \
  --entrypoint /app/.venv/bin/python \
  -e HOME=/tmp -e USER=harness -e LOGNAME=harness -e TORCHINDUCTOR_CACHE_DIR=/tmp/ti -e PYTHONDONTWRITEBYTECODE=1 \
  -e HF_HUB_OFFLINE=1 -e TRANSFORMERS_OFFLINE=1 -e HARNESS_MODEL=$MODEL "$@" \
  -v "$REPO/NessieAI:/app/NessieAI:ro" -v "$WD:/work" \
  nextseek-nextseek:latest /work/tools/harness.py 2>&1 \
  | { grep -v "Loading weights\|LOAD REPORT\|position_ids\|^Key \|^---\|^Notes\|UNEXPECTED\|Token indices\|^$" || true; }
