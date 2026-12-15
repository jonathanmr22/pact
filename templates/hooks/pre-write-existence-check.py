#!/usr/bin/env python3
"""
PreToolUse Tier-2 existence-check hook.

Fires before the Write tool creates a NEW file under a critical directory
(lib/services/, lib/providers/, lib/screens/, lib/widgets/, scripts/,
supabase/functions/<name>/index.ts). Extracts the basename's feature noun,
looks for similar code in plans/dashboard/data/repo_map.json + feature_flows/,
and BLOCKS the write if any candidate scores above threshold.

Why this exists:
  Agents have historically built parallel features (e.g. a new feature dir
  on top of an already-shipped equivalent) after a single grep returned no
  exact match. The repo map gives the agent visibility; this hook weaponizes
  the map at the exact moment of failure.

Bypass:
  Set PACT_FEATURE_OVERRIDE=1 in the agent's env, OR have the user
  explicitly approve and proceed.

Output protocol (Claude Code hook spec):
  exit 0  → allow (optionally emit hookSpecificOutput on stdout for advisory)
  exit 2  → block; stderr is surfaced to the model (Claude Code blocks ONLY on exit 2;
           exit 1 is a non-blocking error and the Write would proceed)
"""
from __future__ import annotations
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(os.environ.get("CLAUDE_PROJECT_DIR", os.getcwd()))
MAP_JSON = ROOT / "plans" / "dashboard" / "data" / "repo_map.json"
FLOWS_DIR = ROOT / "feature_flows"

TRIGGERS = [
    (re.compile(r"(?:^|/)lib/services/[^/]+_service\.dart$"), "service"),
    (re.compile(r"(?:^|/)lib/providers/[^/]+_provider\.dart$"), "provider"),
    (re.compile(r"(?:^|/)lib/screens/[^/]+_screen\.dart$"), "screen"),
    (re.compile(r"(?:^|/)lib/widgets/[^/]+_widget\.dart$"), "widget"),
    (re.compile(r"(?:^|/)scripts/[^/]+\.py$"), "script"),
    (re.compile(r"(?:^|/)supabase/functions/[^/]+/index\.ts$"), "edge_function"),
]

GENERATED_SUFFIXES = (".g.dart", ".freezed.dart", ".mocks.dart", ".gr.dart")
SKIP_SCRIPT_PREFIXES = ("__", "_test_", "test_")  # __init__.py, test scaffolding

SUFFIX_STRIPPER = re.compile(
    r"_(service|provider|screen|widget|model|page|view|controller|handler|manager|repository)$"
)
EXT_STRIPPER = re.compile(r"\.(dart|py|ts|tsx|js)$")

BLOCK_THRESHOLD = 3  # weighted score: full-noun-in-path = 5, full-noun-in-symbol = 5,
                     # component-term-in-path = 1, component-term-in-symbol = 1.
                     # Threshold 3 catches the near-duplicate-feature-noun case.
MIN_TERM_LEN = 3
MAX_REPORTED = 5


def silent_exit(code: int = 0) -> None:
    sys.exit(code)


def emit_advisory(msg: str) -> None:
    """Allow the write but inject context for the model."""
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": msg,
        }
    }))
    sys.exit(0)


def load_payload() -> dict:
    try:
        return json.load(sys.stdin)
    except json.JSONDecodeError:
        silent_exit(0)
    return {}


def get_file_path(payload: dict) -> str:
    ti = payload.get("tool_input") or payload.get("toolInput") or {}
    return ti.get("file_path") or ""


def main() -> int:
    if os.environ.get("PACT_FEATURE_OVERRIDE") == "1":
        silent_exit(0)

    payload = load_payload()
    tool = payload.get("tool_name") or payload.get("toolName") or ""
    if tool not in ("Write", "NotebookEdit"):
        silent_exit(0)

    file_path = get_file_path(payload)
    if not file_path:
        silent_exit(0)

    norm = file_path.replace("\\", "/")
    if any(norm.endswith(suf) for suf in GENERATED_SUFFIXES):
        silent_exit(0)

    kind = None
    for pat, k in TRIGGERS:
        if pat.search(norm):
            kind = k
            break
    if not kind:
        silent_exit(0)

    # Only fire on CREATION (path doesn't exist yet). Modifications are fine.
    abs_path = (ROOT / file_path) if not Path(file_path).is_absolute() else Path(file_path)
    if abs_path.is_file():
        silent_exit(0)

    fname = abs_path.name
    if kind == "script" and any(fname.startswith(p) for p in SKIP_SCRIPT_PREFIXES):
        silent_exit(0)

    stem = EXT_STRIPPER.sub("", fname)
    noun = SUFFIX_STRIPPER.sub("", stem).lower()
    parts = [p for p in noun.split("_") if len(p) >= MIN_TERM_LEN]
    if not parts:
        silent_exit(0)

    terms = list(dict.fromkeys(parts + [noun]))  # dedupe, preserve order

    if not MAP_JSON.is_file():
        emit_advisory(
            f"existence-check: repo_map.json not yet built. Run "
            f"`python3 scripts/repo_map.py build` before creating new {kind} files."
        )

    try:
        repo_map = json.loads(MAP_JSON.read_text(encoding="utf-8"))
    except Exception as e:
        emit_advisory(f"existence-check: repo_map.json load failed ({e}); skipping.")

    nodes = repo_map.get("nodes") or []
    flow_index = repo_map.get("flow_index") or {}

    # Phase 7 addition: also check whether the noun overlaps with any flow name
    # or any flow's declared_dependencies. This adds the intent layer to the
    # structural-only signal, so the block message can name the flow that
    # already covers the capability the user/AI is about to duplicate.
    flow_hits: list[dict] = []
    for flow_name, info in flow_index.items():
        fn_l = flow_name.lower()
        match_score = 0
        # Full noun matches flow name?
        if noun in fn_l:
            match_score += 5
        if fn_l in noun:
            match_score += 5
        # Component term matches?
        for t in parts:
            if t == fn_l or t in fn_l.split("_"):
                match_score += 2
        # Does any participating_file basename contain the noun?
        pfs = info.get("participating_files", []) or []
        for p in pfs:
            base = str(p).rsplit("/", 1)[-1].lower()
            if noun in base:
                match_score += 3
                break
        if match_score >= 4:
            flow_hits.append({
                "flow": flow_name,
                "score": match_score,
                "purpose": info.get("purpose", "")[:120],
                "participant_count": len(pfs),
            })
    flow_hits.sort(key=lambda x: -x["score"])

    def score_node(node: dict) -> int:
        path = node.get("id", "").lower()
        path_basename = path.rsplit("/", 1)[-1]
        symbol_blob = " ".join(s.lower() for s in node.get("top_symbols", []))
        s = 0
        # Full multi-part noun hits are the strongest signal.
        if len(parts) > 1:
            if noun in path_basename:
                s += 5
            if noun.replace("_", "") in symbol_blob.replace(" ", ""):
                s += 5
        else:
            # Single-word noun: check basename and symbols directly.
            if noun in path_basename:
                s += 5
            if noun in symbol_blob:
                s += 5
        # Component-term hits add evidence but don't dominate.
        for t in parts:
            if t == noun:
                continue
            if t in path_basename:
                s += 1
            if t in symbol_blob:
                s += 1
        return s

    scored: list[tuple[int, dict]] = []
    for node in nodes:
        s = score_node(node)
        if s > 0:
            scored.append((s, node))

    scored.sort(key=lambda x: (-x[0], -x[1].get("score", 0)))
    top = scored[:MAX_REPORTED]

    flow_hits: list[str] = []
    if FLOWS_DIR.is_dir():
        for f in FLOWS_DIR.iterdir():
            if not f.is_file():
                continue
            name_lower = f.name.lower()
            if any(t in name_lower for t in terms):
                flow_hits.append(f.name)
        flow_hits = flow_hits[:MAX_REPORTED]

    strong = [(s, n) for s, n in top if s >= BLOCK_THRESHOLD]
    weak = [(s, n) for s, n in top if s < BLOCK_THRESHOLD]

    if not strong and not flow_hits and not flow_hits:
        if weak:
            advisory = (
                f"existence-check: '{noun}' has weak echoes in {len(weak)} files "
                f"({', '.join(n['id'] for _, n in weak[:3])}) — none strong enough to block, "
                "but worth a glance before assuming this is novel."
            )
        else:
            advisory = f"existence-check: no similar {kind}s found for '{noun}'. Proceeding."
        emit_advisory(advisory)

    # BLOCK path
    out: list[str] = [
        f"BLOCKED: about to create {file_path}, but existence-check found existing code "
        f"or declared intent that may already cover '{noun}'.",
        "",
        f"Search terms: {', '.join(terms)}",
        "",
    ]
    if strong:
        out.append("STRONG structural matches in repo map (PageRank-weighted):")
        for s, n in strong:
            symbols = ", ".join(n.get("top_symbols", [])[:3])
            file_flows = n.get("flows", []) or []
            flow_tag = f"  flows={file_flows}" if file_flows else ""
            out.append(
                f"  - {n['id']}  (matches={s}, kind={n.get('kind', '?')}, top_symbols=[{symbols}]){flow_tag}"
            )
        out.append("")
    if flow_hits:
        out.append("Feature flows whose INTENT may already cover this capability:")
        for fh in flow_hits[:5]:
            out.append(f"  - {fh['flow']}  (flow score={fh['score']}, {fh['participant_count']} participating files)")
            if fh["purpose"]:
                out.append(f"      purpose: {fh['purpose']}")
        out.append("")
    if weak:
        out.append("Weaker echoes (1 term match):")
        for s, n in weak[:3]:
            out.append(f"  - {n['id']}")
        out.append("")
    out.extend([
        "BEFORE proceeding you MUST:",
        "  1. Read each STRONG match and the listed feature flows.",
        "  2. If a feature flow already covers this capability, the answer is almost",
        "     certainly to ADD a participating_file to that flow rather than create",
        "     a parallel implementation.",
        "  3. State in your response: 'I read X, Y, Z and confirm none implement "
        f"<{noun}> because <specific reason>.'",
        "  4. Then either: (a) get user approval to proceed, OR (b) re-issue the Write "
        "with PACT_FEATURE_OVERRIDE=1 in your env after acknowledging.",
        "",
        "Why this hook exists:",
        "  Agents have historically built parallel features (a new feature dir on top",
        "  of an already-shipped equivalent) after one grep returned no exact match.",
        "  The repo map + flow_index give you BOTH the structural and the intentional",
        "  view; this hook stops the duplicate at the moment of writing.",
    ])
    print("\n".join(out), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
