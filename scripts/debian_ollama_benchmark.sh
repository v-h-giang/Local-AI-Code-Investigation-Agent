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
# The app's static default can differ from the model actually used in
# the latest retrieval benchmarks (Nemotron). Prefer an explicitly selected
# MODEL, then an already installed Nemotron benchmark model.
# Do not assume installed Windows models also exist on Debian.
INSTALLED_MODELS="$(ollama list | awk 'NR>1 {print $1}')"
APP_DEFAULT_MODEL="$(cd "$AGENT_DIR" && python3 -c 'from agent_core import DEFAULT_OLLAMA_MODEL; print(DEFAULT_OLLAMA_MODEL)')"
BENCHMARK_PREFERRED_MODEL="nemotron-3.5-bolt:e4b"
# An old user override must never silently re-enable retired Qwen 8B.
if [ "${MODEL,,}" = "qwen3:8b" ]; then
  echo "qwen3:8b is retired. Choose installed Nemotron or qwen3:4b." >&2
  exit 2
fi
if [ -z "$MODEL" ]; then
  if printf '%s\n' "$INSTALLED_MODELS" | grep -Fx "$BENCHMARK_PREFERRED_MODEL" >/dev/null; then
    MODEL="$BENCHMARK_PREFERRED_MODEL"
    echo "Using the installed Nemotron model from recent agent benchmarks: $MODEL"
  elif printf '%s\n' "$INSTALLED_MODELS" | grep -Fx "$APP_DEFAULT_MODEL" >/dev/null; then
    MODEL="$APP_DEFAULT_MODEL"
    echo "Nemotron unavailable on Debian; using installed app fallback: $MODEL"
  else
    # Avoid inadvertently choosing an embedding-only/reranking model.
    CANDIDATES="$(printf '%s\n' "$INSTALLED_MODELS" | grep -Eiv '(^$|^qwen3:8b$|embed|nomic|bge|mxbai|snowflake|all-minilm|rerank|jina|gte|e5-)' || true)"
    COUNT="$(printf '%s\n' "$CANDIDATES" | sed '/^$/d' | wc -l)"
    if [ "$COUNT" -eq 1 ]; then
      MODEL="$CANDIDATES"
      echo "Using the only available generation-model candidate: $MODEL"
    else
      echo "Application default $APP_DEFAULT_MODEL is not installed on this Debian host." >&2
      echo "Installed models:" >&2
      ollama list >&2
      echo "Set an already installed generation model: export MODEL='exact-tag-from-ollama-list'" >&2
      echo "Then rerun this script; no additional model download is required." >&2
      exit 2
    fi
  fi
fi
if ! printf '%s\n' "$INSTALLED_MODELS" | grep -Fx "$MODEL" >/dev/null; then
  echo "Selected model '$MODEL' is not installed on this Debian host." >&2
  echo "Use 'ollama list', then: export MODEL='your-installed-generation-model'" >&2
  exit 2
fi
echo "Agent configured default: $APP_DEFAULT_MODEL"
echo "Benchmark model selected: $MODEL"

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
