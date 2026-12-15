#!/usr/bin/env python3
"""PACT context refresh — read session ledger, emit relevant nudges.

Runs PreEdit / PreBash. Decides whether to surface a reminder based on
the agent's recent activity (tracked in pact_session_state.yaml). Soft
nudges only — never blocks tool execution.

Decision logic:
  1. Bash on log files + bug_fix not emitted → debugging without checkpoint
  2. N+ edits in same dir + skills index not read → unscanned skills
  3. SQL execution about to happen + schema_verify not emitted → query without
     verification
  4. Python edit using known scraping package + package knowledge not read
  5. About to commit but `done_check` not emitted recently
  6. Tool call count high but no checkpoint emitted at all this session

Output: hookSpecificOutput.additionalContext JSON (Claude Code does NOT add plain stdout of a
PreToolUse hook to Claude's context; only UserPromptSubmit/SessionStart do).
Conservative — only fire when the signal is clear, false positives erode trust.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


# Tunable thresholds — when in doubt, err high to avoid spam.
EDITS_PER_DIR_THRESHOLD = 5
DEBUG_BASH_THRESHOLD = 2
TOTAL_TOOL_CALLS_NO_CHECKPOINT_THRESHOLD = 25


def parse_ledger(text: str) -> dict:
    """Same parser as the writer — kept identical so we don't drift."""
    try:
        import yaml  # type: ignore
        return yaml.safe_load(text) or {}
    except ImportError:
        pass
    out: dict = {}
    lines = [l for l in text.splitlines()
             if l.strip() and not l.lstrip().startswith("#")]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith(" "):
            i += 1
            continue
        if ":" not in line:
            i += 1
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        if v and v not in ("[]", "{}"):
            out[k] = _scalar(v); i += 1; continue
        if v == "[]":
            out[k] = []; i += 1; continue
        if v == "{}":
            out[k] = {}; i += 1; continue
        i += 1
        block = []
        while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t")):
            block.append(lines[i])
            i += 1
        if not block:
            out[k] = {}
        elif block[0].lstrip().startswith("- "):
            out[k] = _list_block(block)
        else:
            out[k] = _dict_block(block)
    return out


def _scalar(v):
    if v.startswith('"') and v.endswith('"'):
        try: return json.loads(v)
        except Exception: return v[1:-1]
    if v in ("true", "True"): return True
    if v in ("false", "False"): return False
    if v in ("null", "None", "~"): return None
    try:
        if "." not in v: return int(v)
        return float(v)
    except ValueError:
        return v


def _dict_block(lines):
    d = {}
    for line in lines:
        s = line.strip()
        if ":" in s:
            k, _, v = s.partition(":")
            d[k.strip()] = _scalar(v.strip()) if v.strip() else {}
    return d


def _list_block(lines):
    items, cur = [], None
    for line in lines:
        s = line.lstrip()
        if s.startswith("- "):
            if cur is not None: items.append(cur)
            cur, rest = {}, s[2:]
            if ":" in rest:
                k, _, v = rest.partition(":")
                cur[k.strip()] = _scalar(v.strip())
            else:
                cur = _scalar(rest)
        elif cur is not None and isinstance(cur, dict) and ":" in s:
            k, _, v = s.partition(":")
            cur[k.strip()] = _scalar(v.strip())
    if cur is not None: items.append(cur)
    return items


def main() -> int:
    if len(sys.argv) < 2:
        return 0
    ledger_path = Path(sys.argv[1])
    if not ledger_path.exists():
        return 0   # no ledger yet, nothing to nudge about

    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0

    tool_name = (payload.get("tool_name")
                  or payload.get("toolName") or "").lower()
    tool_input = (payload.get("tool_input")
                   or payload.get("toolInput") or {})

    try:
        ledger = parse_ledger(ledger_path.read_text(encoding="utf-8"))
    except Exception:
        return 0

    counts = ledger.get("tool_call_counts") or {}
    governance = ledger.get("governance_files_read") or []
    edits_by_dir = ledger.get("file_edits_by_dir") or {}
    bash_seen = ledger.get("bash_patterns_seen") or []
    checkpoints_emitted = ledger.get("checkpoints_emitted") or []

    gov_paths = {(g.get("path") or "").lower() for g in governance
                 if isinstance(g, dict)}
    emitted_types = {c.get("type") for c in checkpoints_emitted
                     if isinstance(c, dict)}

    nudges: list[str] = []

    # ---- Nudge 1: Bash on log files + bug_fix never emitted ----
    debug_count = next(
        (int(p.get("count", 0)) for p in bash_seen
         if isinstance(p, dict) and p.get("pattern") == "debugging_log_inspection"),
        0,
    )
    if debug_count >= DEBUG_BASH_THRESHOLD and "bug_fix" not in emitted_types:
        nudges.append(
            f"PACT NUDGE [bug_fix not emitted]: you've inspected logs / smoke output "
            f"{debug_count} times this session but no <checkpoint type=\"bug_fix\"> "
            f"has been emitted. Per CLAUDE.md (Required Checkpoints), debugging triggers "
            f"the bug_fix checkpoint. Trace from observation back to where the bad "
            f"state is PRODUCED, not just where you OBSERVE it."
        )

    # ---- Nudge 2: many edits in one dir + no skills scan ----
    skills_read = any("skill" in p for p in gov_paths)
    for parent_dir, n in (edits_by_dir or {}).items():
        if int(n) >= EDITS_PER_DIR_THRESHOLD and not skills_read:
            nudges.append(
                f"PACT NUDGE [skills not scanned]: {n} edits in `{parent_dir}` "
                f"this session, but skills/_SKILL_INDEX.yaml has not been read. "
                f"Per delegation_check, scan the skills index before extending "
                f"a workflow — there may already be a procedure for what you're "
                f"building."
            )
            break   # one nudge of this kind is enough

    # ---- Nudge 3: about to write SQL + schema_verify never emitted ----
    if tool_name in ("bash", "mcp__supabase__execute_sql"):
        cmd = (tool_input.get("command") or
               tool_input.get("query") or "").lower()
        if any(k in cmd for k in ["select ", "insert ", "update ", "delete from",
                                    "alter table", "create index"]) \
           and "schema_verify" not in emitted_types:
            nudges.append(
                f"PACT NUDGE [schema_verify not emitted]: you're about to run "
                f"SQL but no <checkpoint type=\"schema_verify\"> has been emitted "
                f"this session. The <index_check> field is mandatory for any "
                f"WHERE/ORDER BY/JOIN — sequential scans on large tables are a "
                f"common time sink. List relevant indexes from pg_indexes BEFORE "
                f"running the query."
            )

    # ---- Nudge 4: Python edit using a known scraping package + no package knowledge read ----
    if tool_name in ("edit", "write") and \
       (tool_input.get("file_path") or "").lower().endswith(".py"):
        new_content = (tool_input.get("new_string") or
                       tool_input.get("content") or "").lower()
        # Detect scraping/HTTP package usage
        packages_seen = []
        for pkg in ("curl_cffi", "scrapling", "trafilatura", "patchright",
                    "browserforge", "msgspec", "httpx", "psycopg2"):
            if f"import {pkg}" in new_content or f"from {pkg}" in new_content:
                packages_seen.append(pkg)
        if packages_seen:
            unread = [p for p in packages_seen
                      if not any(p in g for g in gov_paths)]
            if unread:
                nudges.append(
                    f"PACT NUDGE [package_verify]: you're using "
                    f"{', '.join(unread)} but `knowledge/packages/{unread[0]}.yaml` "
                    f"has not been read this session. Check it first — a 2-min "
                    f"knowledge-file check can save a long missing-dependency cascade."
                )

    # ---- Nudge 5: many tool calls + zero checkpoints emitted at all ----
    total_calls = sum(int(v) for v in counts.values())
    if total_calls >= TOTAL_TOOL_CALLS_NO_CHECKPOINT_THRESHOLD \
       and not checkpoints_emitted:
        nudges.append(
            f"PACT NUDGE [no checkpoints in {total_calls} tool calls]: zero "
            f"<checkpoint> blocks have been emitted this session. That pattern "
            f"tends to produce many runs without a single causal-chain trace and "
            f"results shipped without measurement. Re-read "
            f"the Required Checkpoints section of CLAUDE.md and emit the relevant block on the "
            f"next trigger."
        )

    # ---- Nudge 6: about to commit + done_check never emitted ----
    if tool_name == "bash":
        cmd = (tool_input.get("command") or "").lower()
        if "git commit" in cmd and "done_check" not in emitted_types:
            nudges.append(
                f"PACT NUDGE [done_check not emitted]: about to commit but no "
                f"<checkpoint type=\"done_check\"> emitted this session. The "
                f"<untested> field exists to surface ripple effects you didn't "
                f"verify. Don't ship without it."
            )

    if nudges:
        msg = "--- PACT context refresh ---\n" + "\n\n".join(nudges) + (
            "\n\n(Checkpoint definitions: CLAUDE.md, Required Checkpoints. "
            "Session ledger: .claude/memory/pact_session_state.yaml)")
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": msg}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
