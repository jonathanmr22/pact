#!/usr/bin/env bash
# PostToolUse hook: keep the PACT vector memory fresh after knowledge-file edits.
#
# When Claude edits a PACT knowledge file (a bug YAML, the solutions file, a
# research YAML, or the feedback log), this hook incrementally re-embeds just
# that one file into ~/.claude/pact-memory.db via `pact-memory.py index-file`.
# No full reindex — index-file does proper per-file YAML field extraction and
# is fast (single ONNX embedding pass). The re-embed runs detached so the
# Edit/Write tool call returns immediately — zero added latency.
#
# Mirrors post-edit-repo-map-dirty.sh: parses file_path out of the hook input
# JSON, normalizes separators, fires only on tracked paths, fully
# error-tolerant (never blocks or fails the tool call).
#
# Tracked knowledge files — handles BOTH PACT layouts:
#   bugs/**/*.yaml            or  .claude/bugs/**/*.yaml          — bug records (+ _SOLUTIONS.yaml)
#   knowledge/research/*.yaml or  docs/reference/research/*.yaml  — research synthesis
#   **/_FEEDBACK.jsonl                                            — rated task feedback
set -euo pipefail

INPUT=$(cat)
ROOT="${CLAUDE_PROJECT_DIR:-$(pwd)}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MEMORY_SCRIPT="$SCRIPT_DIR/pact-memory.py"

FILE_PATH=$(echo "$INPUT" | grep -o '"file_path"[[:space:]]*:[[:space:]]*"[^"]*"' \
    | head -1 | sed 's/.*"file_path"[[:space:]]*:[[:space:]]*"//;s/"$//')

if [ -z "$FILE_PATH" ]; then
    exit 0
fi

# Normalize path separators for matching.
NORM=$(echo "$FILE_PATH" | sed 's|\\|/|g')

# Only fire on PACT knowledge files (both layouts). Anything else exits cleanly.
case "$NORM" in
    */bugs/*.yaml|*/.claude/bugs/*.yaml|*/knowledge/research/*.yaml|*/docs/reference/research/*.yaml|*/_FEEDBACK.jsonl)
        ;;
    *)
        exit 0
        ;;
esac

# Skip the bug _INDEX.yaml — it's a registry, not an indexable knowledge doc.
# (_SOLUTIONS.yaml IS indexed; index-file fans it out into per-solution rows.)
case "$NORM" in
    */bugs/_INDEX.yaml) exit 0 ;;
esac

# Skip if the memory script is missing (fresh clone, mid-migration).
if [ ! -f "$MEMORY_SCRIPT" ]; then
    exit 0
fi

# Resolve to an absolute path so index-file finds the file regardless of cwd.
case "$NORM" in
    /*) ABS="$NORM" ;;
    *)  ABS="$ROOT/$NORM" ;;
esac

# Skip if the file no longer exists (e.g. edit was a deletion).
if [ ! -f "$ABS" ]; then
    exit 0
fi

PROJECT_NAME="$(basename "$ROOT")"

# Incrementally re-embed just this file, detached, so the tool call returns
# immediately. Errors are swallowed — a stale vector index must never break
# an edit.
(
    python3 "$MEMORY_SCRIPT" index-file "$ABS" --project "$PROJECT_NAME" \
        >/dev/null 2>&1 || true
) </dev/null >/dev/null 2>&1 &
disown

exit 0
