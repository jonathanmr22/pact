#!/usr/bin/env python3
"""PACT session-state ledger maintenance.

Called by pact-session-state-update.sh wrapper. Reads the Claude Code hook
JSON event from stdin, mutates .claude/memory/pact_session_state.yaml.

This script is the write-side of session-activity visibility — it tracks
facts like "you've edited N Python files in one directory without scanning
the skills index", which otherwise has no place being recorded. Hooks
pact-context-refresh.sh and post-edit-checkpoint-audit.sh consume the ledger.

Usage:
    cat hook_event.json | pact-session-state-update.py <ledger_path> <pre|post>

Designed to fail silently — never block tool execution on ledger errors.
Target runtime <100ms per call (fires on every Edit/Write/Bash/Read).
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def emit_yaml(d, indent: int = 0) -> list[str]:
    """Minimal YAML writer — keep this script PyYAML-free."""
    lines = []
    pad = "  " * indent
    if isinstance(d, dict):
        for k, v in d.items():
            if isinstance(v, dict) and v:
                lines.append(f"{pad}{k}:")
                lines.extend(emit_yaml(v, indent + 1))
            elif isinstance(v, list) and v:
                lines.append(f"{pad}{k}:")
                lines.extend(emit_yaml(v, indent + 1))
            elif isinstance(v, list):
                lines.append(f"{pad}{k}: []")
            elif isinstance(v, dict):
                lines.append(f"{pad}{k}: {{}}")
            else:
                if isinstance(v, str) and (":" in v or "#" in v or v.startswith(" ")
                                              or v.startswith("@")):
                    v = json.dumps(v)
                lines.append(f"{pad}{k}: {v}")
    elif isinstance(d, list):
        for item in d:
            if isinstance(item, dict):
                first = True
                for k, v in item.items():
                    prefix = f"{pad}- " if first else f"{pad}  "
                    if isinstance(v, str) and (":" in v or "#" in v):
                        v = json.dumps(v)
                    lines.append(f"{prefix}{k}: {v}")
                    first = False
            else:
                lines.append(f"{pad}- {item}")
    return lines


def parse_ledger(text: str) -> dict:
    """Try PyYAML if present; else handcrafted parser for our own format.

    Our schema is flat-ish: top-level dict, with second-level dicts (for
    counters) and second-level list-of-dicts (for governance_files_read,
    bash_patterns_seen, etc.). We don't need general YAML support.
    """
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
            continue   # orphan, ignore
        # Top-level key
        if ":" not in line:
            i += 1
            continue
        k, _, v = line.partition(":")
        k = k.strip()
        v = v.strip()
        if v and v != "[]" and v != "{}":
            # Scalar value
            out[k] = _parse_scalar(v)
            i += 1
            continue
        if v == "[]":
            out[k] = []
            i += 1
            continue
        if v == "{}":
            out[k] = {}
            i += 1
            continue
        # Empty value — block follows
        i += 1
        block_lines = []
        while i < len(lines) and (lines[i].startswith("  ") or lines[i].startswith("\t")):
            block_lines.append(lines[i])
            i += 1
        if not block_lines:
            out[k] = {}
            continue
        # Determine block type by first non-padded char
        first = block_lines[0].lstrip()
        if first.startswith("- "):
            out[k] = _parse_list_block(block_lines)
        else:
            out[k] = _parse_dict_block(block_lines)
    return out


def _parse_scalar(v: str):
    """Coerce JSON-ish scalars."""
    if v.startswith('"') and v.endswith('"'):
        try:
            return json.loads(v)
        except Exception:
            return v[1:-1]
    if v in ("true", "True"): return True
    if v in ("false", "False"): return False
    if v in ("null", "None", "~"): return None
    try:
        if "." not in v: return int(v)
        return float(v)
    except ValueError:
        return v


def _parse_dict_block(lines: list) -> dict:
    """All lines start with the same 2-space prefix; parse as flat dict."""
    out = {}
    for line in lines:
        s = line.strip()
        if ":" not in s:
            continue
        k, _, v = s.partition(":")
        v = v.strip()
        if v:
            out[k.strip()] = _parse_scalar(v)
        else:
            out[k.strip()] = {}
    return out


def _parse_list_block(lines: list) -> list:
    """Each top-level item starts with '- ', subsequent lines are continuation."""
    items = []
    cur = None
    for line in lines:
        s = line.lstrip()
        if s.startswith("- "):
            if cur is not None:
                items.append(cur)
            cur = {}
            rest = s[2:]
            if ":" in rest:
                k, _, v = rest.partition(":")
                cur[k.strip()] = _parse_scalar(v.strip())
            else:
                cur = _parse_scalar(rest)
        elif cur is not None and isinstance(cur, dict) and ":" in s:
            k, _, v = s.partition(":")
            cur[k.strip()] = _parse_scalar(v.strip())
    if cur is not None:
        items.append(cur)
    return items


CHECKPOINT_RE = None


def record_checkpoints(ledger: dict, session_id: str, now_iso: str) -> None:
    """Append the <checkpoint type="..."> blocks of the latest assistant turn to checkpoints_emitted.

    Reads the turn through the harness adapter (lib/harness_adapters/claude_code.py, which honours
    $CLAUDE_SESSION_FILE), scanning BOTH the visible text and the thinking: a harness may have its agent
    write checkpoints in its reasoning instead of the reply. One entry per (type, turn) — a turn that
    makes several tool calls is scanned on each, but recorded once.
    """
    global CHECKPOINT_RE
    import re
    import importlib.util
    adapter_path = Path(__file__).resolve().parent / "lib" / "harness_adapters" / "claude_code.py"
    if not adapter_path.exists():
        return
    try:
        spec = importlib.util.spec_from_file_location("pact_claude_code_adapter", adapter_path)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        art = mod.get_last_assistant_artifacts(session_id=session_id)
    except Exception:
        return
    text = (art.get("thinking") or "") + "\n" + (art.get("text") or "")
    if CHECKPOINT_RE is None:
        CHECKPOINT_RE = re.compile(r"<checkpoint\s+type\s*=\s*[\"']([a-z_]+)[\"']")
    turn = art.get("turn_index", -1)
    emitted = ledger.setdefault("checkpoints_emitted", [])
    seen = {(c.get("type"), c.get("turn")) for c in emitted if isinstance(c, dict)}
    for ctype in dict.fromkeys(CHECKPOINT_RE.findall(text)):
        if (ctype, turn) not in seen:
            emitted.append({"type": ctype, "at": now_iso, "turn": turn})
            seen.add((ctype, turn))


def main() -> int:
    if len(sys.argv) < 3:
        return 0
    ledger_path = Path(sys.argv[1])
    phase = sys.argv[2]   # 'pre' or 'post'

    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0

    tool_name = (payload.get("tool_name")
                  or payload.get("toolName") or "")
    tool_input = (payload.get("tool_input")
                   or payload.get("toolInput") or {})
    session_id = (payload.get("session_id")
                   or payload.get("sessionId") or "default")

    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")

    ledger = {}
    if ledger_path.exists():
        try:
            ledger = parse_ledger(ledger_path.read_text(encoding="utf-8"))
        except Exception:
            ledger = {}

    # Reset on session change.
    if ledger.get("session_id") != session_id:
        ledger = {"session_id": session_id, "started_at": now_iso}

    ledger["last_updated_at"] = now_iso
    counts = ledger.setdefault("tool_call_counts", {
        "edit": 0, "write": 0, "bash": 0, "read": 0,
        "todowrite": 0, "task": 0, "agent": 0,   # "task" = the TaskCreate/TaskUpdate/TaskList/TaskGet family (Claude Code v2.1.142+, replaces TodoWrite)
    })
    ledger.setdefault("governance_files_read", [])
    ledger.setdefault("file_edits_by_dir", {})
    ledger.setdefault("bash_patterns_seen", [])
    ledger.setdefault("checkpoints_emitted", [])
    ledger.setdefault("checkpoints_expected", [])
    ledger.setdefault("background_processes", [])

    if phase == "post":
        record_checkpoints(ledger, session_id, now_iso)
        tlower = tool_name.lower()
        for key in ("edit", "write", "bash", "read", "todowrite", "task", "agent"):
            if key in tlower:
                counts[key] = int(counts.get(key, 0)) + 1
                break

        # Track Reads of governance files.
        if "read" in tlower:
            fp = (tool_input.get("file_path") or "").replace("\\", "/").lower()
            gov_markers = (
                "script_catalog.yaml", "skill_index.yaml", "_skill_index.yaml",
                "knowledge/", "bugs/_solutions.yaml", "bugs/_index.yaml",
                "knowledge_directory.yaml", "_research.yaml",
                "system_map.yaml", "pact_checkpoints.md", "_plan_index.yaml",
                "/skills/", "/feature_flows/",
            )
            if fp and any(m in fp for m in gov_markers):
                already = {g.get("path") for g in ledger["governance_files_read"]
                           if isinstance(g, dict)}
                if fp not in already:
                    ledger["governance_files_read"].append({
                        "path": fp, "read_at": now_iso,
                    })

        # Track file edits by parent dir.
        if "edit" in tlower or "write" in tlower:
            fp = (tool_input.get("file_path") or "").replace("\\", "/")
            if fp:
                parent = "/".join(fp.split("/")[:-1]) or "."
                ledger["file_edits_by_dir"][parent] = \
                    int(ledger["file_edits_by_dir"].get(parent, 0)) + 1

        # Track meaningful Bash patterns.
        if "bash" in tlower:
            cmd = (tool_input.get("command") or "").lower()
            patterns = []
            if any(t in cmd for t in [".log", "smoke_test", "logs/"]) and \
               any(g in cmd for g in ["grep", "head", "tail", "cat ", "less"]):
                patterns.append("debugging_log_inspection")
            if "git commit" in cmd or "git merge" in cmd or "git push" in cmd:
                patterns.append("git_landing")
            if "psql " in cmd or "execute_sql" in cmd or "select " in cmd \
               or "mcp__supabase__execute_sql" in cmd:
                patterns.append("sql_execution")
            for pat in patterns:
                existing = next((p for p in ledger["bash_patterns_seen"]
                                  if isinstance(p, dict) and p.get("pattern") == pat),
                                 None)
                if existing:
                    existing["count"] = int(existing.get("count", 0)) + 1
                    existing["last_at"] = now_iso
                else:
                    ledger["bash_patterns_seen"].append({
                        "pattern": pat, "first_at": now_iso,
                        "last_at": now_iso, "count": 1,
                    })

    # Cap list sizes to keep ledger small.
    def cap(lst, n):
        return lst[-n:] if isinstance(lst, list) and len(lst) > n else lst

    ledger["governance_files_read"] = cap(ledger["governance_files_read"], 100)
    ledger["bash_patterns_seen"] = cap(ledger["bash_patterns_seen"], 50)
    ledger["checkpoints_emitted"] = cap(ledger["checkpoints_emitted"], 100)
    ledger["checkpoints_expected"] = cap(ledger["checkpoints_expected"], 100)

    # Atomic write — write to .tmp then rename.
    header = (
        "# PACT session state ledger - auto-maintained by pact-session-state-update.py\n"
        "# Read by pact-context-refresh.sh + post-edit-checkpoint-audit.sh\n"
        "# Checkpoint definitions: CLAUDE.md, Required Checkpoints\n"
        "# Manual edits are NOT preserved across tool calls; adjust hooks instead.\n"
        "\n"
    )
    body = "\n".join(emit_yaml(ledger))
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = ledger_path.with_suffix(ledger_path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(header + body + "\n")
        os.replace(tmp, ledger_path)
    except Exception:
        try:
            tmp.unlink()
        except Exception:
            pass

    return 0


if __name__ == "__main__":
    sys.exit(main())
