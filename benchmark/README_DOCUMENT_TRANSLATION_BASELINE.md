# Document Translation Agent — locked retrieval baseline

## Table of contents

- [Purpose](#purpose)
- [Run on Debian](#run-on-debian)
- [Interpretation](#interpretation)

## Purpose

Task 01, offline phase: measure source discovery before introducing any new
retriever. The benchmark inspects only the real repository:
https://github.com/v-h-giang/Local-Document-Translation-Agent

Fixed commits:
- A: 1fbad0d22d4540a30969e1594c2435242a55d4d6
- B: fd69c593f0e3c626917e85119379c9cb9ec53b68

Eight source questions and anchors are in the adjacent
datasets/document_translation_baseline.json. Gold labels are used only after
the retrieval calls and never enter search queries or index building.

## Run on Debian

Execute in the AI Agent checkout at feature/repository-knowledge-versioning.
Use a disposable target checkout, not a working directory with local edits.

    git clone https://github.com/v-h-giang/Local-Document-Translation-Agent.git "$HOME/agent-eval-translation"
    cd "$HOME/ai-agent/Local-AI-Code-Investigation-Agent"

    git -C "$HOME/agent-eval-translation" checkout --detach 1fbad0d22d4540a30969e1594c2435242a55d4d6
    python3 benchmark/document_translation_baseline.py --project "$HOME/agent-eval-translation" --out "$HOME/agent-eval-results/A"

    git -C "$HOME/agent-eval-translation" checkout --detach fd69c593f0e3c626917e85119379c9cb9ec53b68
    python3 benchmark/document_translation_baseline.py --project "$HOME/agent-eval-translation" --out "$HOME/agent-eval-results/B"

The runner rejects dirty checkouts and unexpected commits. Its JSON reports
include git revision, benchmark configuration, file candidates, ranked FTS
lines, actual packed source excerpts, timings and index size.

## Interpretation

- Candidate file recall at eight: correct file among the eight navigation leads.
- FTS gold span recall at twenty: source coordinate hits an annotated line range.
- Packed gold span recall: source coordinate still present after evidence budget.
- Coordinate validity: a source path and line exist at the pinned checkout.

The offline baseline DOES NOT use Ollama, report answer correctness, or validate
the semantic correctness of an LLM citation. Null answer metrics mean unmeasured,
not zero.

Original GitHub Actions baseline agent revision 9aeb4031c779: both A and B
gave file 8/8, FTS span 5/8, packed span 5/8 with 100% coordinate validity.
This small, identifier-heavy suite is not representative end-to-end accuracy.
Task 16 requires holdout questions and real LLM evaluations.

The default user-facing investigation pipeline remains unchanged.
