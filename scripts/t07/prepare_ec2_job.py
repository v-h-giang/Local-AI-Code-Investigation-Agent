"""Prepare a committed T10 independent probe for EC2 Remote Job Runner v0.3.6.

No AWS calls, no model download, and no EC2 launch occur here.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import math
from pathlib import Path, PurePosixPath
import re
import subprocess
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[2]
SOURCE_COMMIT = "ff77bb492851a8f0f898275df420277c9d66bbe1"
SOURCE_SHA256 = "38482243e22fd67ead72855bab0707aa47bb13bbea1b4ee82eab50212149a130"
REQUIRED = {
    "scripts/t07/accept.py", "scripts/t07/reasoning.py",
    "scripts/t07/independent_reasoning.py",
    "scripts/semantic_knowledge_probe.py",
    "tests/test_t10_independent_reasoning.py",
    "tests/test_hierarchical_retrieval_context.py",
    "local_workflow.py",
}
# Matches the previously exercised T07 EC2 runtime; no remote LLM endpoint.
RUN = r"""#!/bin/bash
set -euo pipefail
umask 077
cd "$(dirname "$0")"
mkdir -p results
exec > >(tee -a results/job.log) 2>&1
uname -a
lscpu
free -h
df -h .
if ! command -v python3.11 >/dev/null; then
    dnf -y install python3.11
fi
python3.11 -m unittest discover -s tests -p test_hierarchical_retrieval_context.py -v
python3.11 -m unittest discover -s tests -p test_t10_independent_reasoning.py -v
python3.11 scripts/t07/independent_reasoning.py --source-file pinned-source.py --out results/preflight --preflight-only
if [ "${1:-}" = preflight ]; then exit 0; fi
[ "${1:-}" = real ]
# AL2023 x86_64, exactly as the previous T07 cloud runner.
if ! command -v zstd >/dev/null; then dnf -y install zstd; fi
runtime="$(pwd)/runtime"
mkdir -p "$runtime/home"
export HOME="$runtime/home"
export OLLAMA_NO_CLOUD=1
export OLLAMA_HOST=127.0.0.1:11434
export OLLAMA_MODELS="$runtime/models"
export OLLAMA_NUM_PARALLEL=1
export OLLAMA_MAX_LOADED_MODELS=1
export OLLAMA_KEEP_ALIVE=20m
export LLAMA_ARG_CACHE_RAM=128
export LLAMA_ARG_CACHE_REUSE=0
version=0.40.26
curl -fLSs --retry 3 --connect-timeout 30 -o "$runtime/ollama.tar.zst" "https://github.com/ollama/ollama/releases/download/v$version/ollama-linux-amd64.tar.zst"
tar --zstd -xf "$runtime/ollama.tar.zst" -C "$runtime" --wildcards --no-wildcards-match-slash 'bin/ollama' 'lib/ollama/*'
rm "$runtime/ollama.tar.zst"
ollama="$runtime/bin/ollama"
"$ollama" serve >results/ollama.log 2>&1 &
server=$!
trap 'kill "$server" 2>/dev/null || true; wait "$server" 2>/dev/null || true' EXIT
ready=0
for i in $(seq 1 60); do
    if curl -fsS --max-time 2 http://127.0.0.1:11434/api/version >results/ollama-version.json; then ready=1; break; fi
    kill -0 "$server"
    sleep 1
done
[ "$ready" = 1 ]
"$ollama" pull nemotron-3.5-bolt:e4b
# The actual probe checks the installed digest before issuing inference calls.
python3.11 scripts/t07/independent_reasoning.py --source-file pinned-source.py --agent-commit "$(cat agent-commit.txt)" --out results/independent --batch 128
"""


def git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", *args], cwd=repo)


def job_toml(mode: str, budget: float, seconds: int) -> str:
    # Only documented v0.3.6 config keys; no automatic On-Demand fallback.
    vcpu, ram = (4, 16) if mode == "real" else (2, 8)
    return f'''[job]
name = "t10-holdout-{mode}"
source = "./app"

[aws]
market = "spot"

[hardware]
os = "linux"
architecture = "x86_64"
min_vcpu = {vcpu}
min_ram_gib = {ram}
disk_gib = 40

[execution]
command = "bash run-t10.sh {mode}"
working_directory = "."
timeout_seconds = {seconds}
bootstrap_seconds = 600
finalization_seconds = 300

[output]
include = ["results/**"]
# During an interrupted run, reports and JSONL are useful; live SQLite
# copies are not assumed consistent and are not needed for semantic review.
exclude = ["**/*.tmp", "**/*.sqlite", "**/*.sqlite-wal", "**/*.sqlite-shm", "**/*.sqlite-journal"]
changed_only = false
delete_after_download = true

[checkpoint]
enabled = true
interval_seconds = 120
keep_latest = 1
changed_only = true

[budget]
max_compute_usd = {budget}
'''


def prepare(repo: Path, out: Path, mode: str, budget: float, seconds: int) -> None:
    if mode not in ("preflight", "real") or not math.isfinite(budget) or budget <= 0 or not 1 <= seconds <= 21600:
        raise ValueError("Invalid job mode, compute budget or timeout")
    commit = git(repo, "rev-parse", "HEAD").decode().strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("Invalid agent commit")
    source = git(repo, "show", SOURCE_COMMIT + ":local_workflow.py")
    if hashlib.sha256(source).hexdigest() != SOURCE_SHA256:
        raise ValueError("Pinned source digest mismatch")
    paths = git(repo, "ls-tree", "-r", "--name-only", "-z", commit).decode("utf-8").split("\0")
    # Match the existing T07 committed app bundle, plus the one independent test.
    selected = sorted(p for p in paths if p in REQUIRED or
                      (len(PurePosixPath(p).parts) == 1 and p.endswith((".py", ".json"))
                       and not p.startswith(".")))
    if not REQUIRED <= set(selected):
        raise ValueError("Missing committed harness files: " + ", ".join(sorted(REQUIRED-set(selected))))
    tracked = git(repo, "archive", "--format=zip", commit, "--", *selected)
    with ZipFile(io.BytesIO(tracked)) as z:
        if any((x.external_attr >> 16) & 0o170000 == 0o120000 for x in z.infolist()):
            raise ValueError("Symlink in application bundle")
        payload = {p: z.read(p) for p in selected}
    out.mkdir(parents=True, exist_ok=False)
    app = out / "app"
    app.mkdir()
    for path, data in payload.items():
        target = app / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    (app / "pinned-source.py").write_bytes(source)
    (app / "agent-commit.txt").write_bytes((commit+"\n").encode())
    (app / "run-t10.sh").write_bytes(RUN.encode())
    (out / "job.toml").write_bytes(job_toml(mode, budget, seconds).encode())
    print("Prepared committed agent", commit, "in", out.resolve())
    print("No AWS resources created. Next: ec2-run plan", out / "job.toml")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--mode", choices=["preflight", "real"], default="real")
    p.add_argument("--budget", type=float, default=0.25, help="Compute estimate in USD, not a total billing cap")
    p.add_argument("--seconds", type=int, help="Application timeout, including model installation and pull")
    a = p.parse_args()
    prepare(ROOT, a.out, a.mode, a.budget, a.seconds if a.seconds is not None else
            (6600 if a.mode == "real" else 600))


if __name__ == "__main__":
    main()
