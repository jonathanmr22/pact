#!/usr/bin/env python3
"""
PreToolUse Edit hook: when an Edit modifies a file that belongs to flow X
and OTHER flows declare a dependency on flow X via specific symbols, surface
those contracts so the agent knows what NOT to break.

This is phase-7 of the Codebase Intent Map unification plan: "breaking
undocumented contracts" failure-mode prevention. The repo_map gave the
agent visibility (phase 1-3); the drift detector showed where to clean
up (phase 4); the lane viz made it scannable (phase 5); SYSTEM_MAP got
deprecated (phase 6); and this hook is the final mechanical gate.

Output protocol:
  - Always advisory (exit 0). The hook reads as informational because
    Edit operations are too frequent for hard blocks to be tolerable;
    blocking would be appropriate only on symbol REMOVAL detected at
    diff time, which we can't see at PreToolUse.
  - Surfaces: "this file is in flow X; flows Y, Z declare contracts
    that include symbols from this file: [...]. Refactor accordingly."

Bypass: PACT_CONTRACT_CHECK_OFF=1
"""
from __future__ import annotations
import json
import os
import re
import sys
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

ROOT = Path(os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd()))
MAP_JSON = ROOT / "plans" / "dashboard" / "data" / "repo_map.json"


def silent() -> None:
    sys.exit(0)


def emit(msg: str) -> None:
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": msg,
        }
    }))
    sys.exit(0)


def main() -> int:
    if os.environ.get("PACT_CONTRACT_CHECK_OFF") == "1":
        silent()

    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        silent()

    tool = payload.get("tool_name") or payload.get("toolName") or ""
    if tool not in ("Edit", "NotebookEdit"):
        silent()

    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    file_path = ti.get("file_path") or ""
    if not file_path:
        silent()

    norm = file_path.replace("\\", "/")
    # Strip absolute-path prefix if present
    try:
        norm_rel = str(Path(file_path).resolve().relative_to(ROOT)).replace("\\", "/")
    except Exception:
        norm_rel = norm

    if not MAP_JSON.is_file():
        silent()

    try:
        repo_map = json.loads(MAP_JSON.read_text(encoding="utf-8"))
    except Exception:
        silent()

    flow_index = repo_map.get("flow_index") or {}
    if not flow_index:
        silent()

    # Find which flows include this file
    file_flows = []
    for fname, info in flow_index.items():
        if norm_rel in (info.get("participating_files") or []):
            file_flows.append(fname)

    if not file_flows:
        silent()

    # Find OTHER flows that declare a dependency on any of file_flows
    contracts_in: list[dict] = []  # contracts where OTHER flows depend on us
    contracts_out: list[dict] = []  # contracts where WE depend on others

    for fname, info in flow_index.items():
        deps = info.get("declared_dependencies") or []
        for d in deps:
            tgt = str(d.get("target") or "").replace("_flow", "")
            via = d.get("via") or []
            kind = d.get("kind", "depends_on")
            purpose = d.get("purpose", "")[:140]
            # OTHER -> US contract
            if fname not in file_flows and tgt in file_flows:
                contracts_in.append({
                    "from_flow": fname, "to_flow": tgt,
                    "via": via, "kind": kind, "purpose": purpose,
                })
            # US -> OTHER contract
            if fname in file_flows and tgt and tgt not in file_flows:
                contracts_out.append({
                    "from_flow": fname, "to_flow": tgt,
                    "via": via, "kind": kind, "purpose": purpose,
                })

    if not contracts_in and not contracts_out:
        silent()

    flows_str = ", ".join(file_flows) if len(file_flows) <= 3 else f"{', '.join(file_flows[:3])} (+{len(file_flows)-3})"
    parts: list[str] = [f"contract-check: editing {norm_rel} which is in flow(s): {flows_str}."]
    if contracts_in:
        parts.append("INBOUND contracts (other flows depend on this flow):")
        for c in contracts_in[:5]:
            via_s = ", ".join(c["via"][:5]) if c["via"] else "(no via symbols listed yet)"
            parts.append(f"  - {c['from_flow']} {c['kind']} {c['to_flow']}; via [{via_s}]")
            if c["purpose"]:
                parts.append(f"      purpose: {c['purpose']}")
    if contracts_out:
        parts.append("OUTBOUND contracts (this flow depends on others):")
        for c in contracts_out[:5]:
            via_s = ", ".join(c["via"][:5]) if c["via"] else "(no via symbols listed yet)"
            parts.append(f"  - {c['from_flow']} {c['kind']} {c['to_flow']}; via [{via_s}]")
    parts.append("If your edit changes/removes any of the via symbols, update the dependent flow YAML in the same change. Bypass: PACT_CONTRACT_CHECK_OFF=1.")

    emit(" ".join(parts))
    return 0


if __name__ == "__main__":
    sys.exit(main())
