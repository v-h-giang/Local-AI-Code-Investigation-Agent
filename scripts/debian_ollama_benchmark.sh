#!/usr/bin/env bash
# Local Ollama benchmark on the user's actual translation repository.
# Requires existing CODEBASE and HISTORY paths from the successful Debian A/B test.
set -euo pipefail

CODEBASE=$(printenv CODEBASE || true)
HISTORY=$(printenv HISTORY || true)
MODEL=$(printenv MODEL || true)
NUM_CTX=$(printenv NUM_CTX || true)
MAX_CALLS=$(printenv MAX_CALLS || true)
QUESTIONS_LIMIT=$(printenv QUESTIONS_LIMIT || true)
OUT=$(printenv OUT || true)

if [ -z "$CODEBASE" ] || [ -z "$HISTORY" ]; then
  echo "Export CODEBASE and HISTORY to the real Debian paths first." >&2
  exit 2
fi
[ -n "$MODEL" ] || MODEL="qwen3:0.6b"
[ -n "$NUM_CTX" ] || NUM_CTX="2048"
[ -n "$MAX_CALLS" ] || MAX_CALLS="36"
[ -n "$QUESTIONS_LIMIT" ] || QUESTIONS_LIMIT="2"
[ -n "$OUT" ] || OUT="$HOME/agent-ollama-e2e-results"
AGENT_DIR="$(cd "$(dirname "$0")/.." && pwd)"

if ! command -v ollama >/dev/null 2>&1; then
  echo "ollama command is not installed on Debian." >&2
  exit 2
fi
if ! command -v curl >/dev/null 2>&1; then
  echo "curl is required to check the local Ollama server." >&2
  exit 2
fi
if [ ! -d "$CODEBASE/.git" ]; then
  echo "CODEBASE must be the Git clone of Local-Document-Translation-Agent." >&2
  exit 2
fi
if [ ! -f "$HISTORY" ]; then
  echo "Historical SQLite DB not found: $HISTORY" >&2
  exit 2
fi
if ! curl -fsS --max-time 6 http://127.0.0.1:11434/api/tags >/dev/null; then
  echo "Ollama local server at 127.0.0.1:11434 is not responding." >&2
  exit 2
fi
if ! ollama list | awk 'NR>1 {print $1}' | grep -Fx "$MODEL" >/dev/null; then
  echo "Requested model is not installed: $MODEL" >&2
  echo "Run: ollama pull $MODEL" >&2
  exit 2
fi

cd "$AGENT_DIR"
python3 - "$CODEBASE" "$HISTORY" <<'PY'
from pathlib import Path
import sys
from codebase import Repo
from source_versions import SourceVersionStore
store=SourceVersionStore(Repo(Path(sys.argv[1])),Path(sys.argv[2]))
snapshots=store.snapshots()
a="1fbad0d22d4540a30969e1594c2435242a55d4d6"
b="fd69c593f0e3c626917e85119379c9cb9ec53b68"
versions={row["git_commit"] for row in snapshots}
if a not in versions or b not in versions:
    raise SystemExit(
        "Historical DB must include both pinned A/B commits from your Debian test.")
print("Historical A/B snapshots verified:",len(snapshots))
PY

mkdir -p "$OUT"
echo "Ollama model: $MODEL"
echo "Source: $CODEBASE"
echo "History: $HISTORY"
echo "Output: $OUT"

python3 benchmark/ollama_e2e.py \
  --project "$CODEBASE" \
  --history-db "$HISTORY" \
  --out "$OUT" \
  --model "$MODEL" \
  --num-ctx "$NUM_CTX" \
  --max-calls "$MAX_CALLS" \
  --questions-limit "$QUESTIONS_LIMIT"

echo "Benchmark reports:"
find "$OUT" -maxdepth 1 -name 'ollama_e2e_*.json' -type f -print
