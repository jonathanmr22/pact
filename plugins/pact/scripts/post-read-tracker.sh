#!/usr/bin/env bash
# =============================================================================
# PACT PostToolUse Hook (Read) — Tracks which files the agent has opened.
# Enables the "must read before edit" rule in pre-edit-rules.sh.
# =============================================================================

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
source "$SCRIPT_DIR/pact-common.sh"

INPUT=$(cat)
# Per-session read tracking: a file read in an EARLIER session must not satisfy read-before-write now.
PACT_SID=$(echo "$INPUT" | grep -o '"session_id"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*"session_id"[[:space:]]*:[[:space:]]*"//;s/"$//;s/[^A-Za-z0-9_.-]/_/g')
FILE_PATH=$(echo "$INPUT" | grep -o '"file_path"[[:space:]]*:[[:space:]]*"[^"]*"' \
  | head -1 | sed 's/.*"file_path"[[:space:]]*:[[:space:]]*"//;s/"$//')

if [ -z "$FILE_PATH" ]; then exit 0; fi

TRACK_FILE="${PACT_TEMP}/pact_read_files_${PACT_SID:-default}.txt"
NORM_PATH=$(echo "$FILE_PATH" | sed 's|\\|/|g' | tr '[:upper:]' '[:lower:]')
echo "$NORM_PATH" >> "$TRACK_FILE"
exit 0
