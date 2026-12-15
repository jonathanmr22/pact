# PACT Vector Memory — Semantic Search Across Knowledge

Local semantic search across skills, knowledge notes, package knowledge, research, dashboard tasks, the hand-off, bugs, solutions and task feedback, using local embeddings. No API keys, no cloud. YAML stays authoritative; vector search finds the right file faster.

---

## How It Works

PACT's knowledge lives in structured YAML files — bug reports, reusable solutions, research synthesis, package knowledge. Vector memory doesn't replace these files. It indexes them so the agent (or you) can find the right one with a natural language query instead of grepping by filename.

**Stack:**
- **Database:** `~/.claude/pact-memory.db` (SQLite + sqlite-vec extension)
- **Embedding model:** `sentence-transformers/all-MiniLM-L6-v2` (ONNX, runs locally)
- **Dimensions:** 384-dimensional vectors
- **Model size:** ~80MB (downloads once to `~/.cache/pact-models/`)
- **Max tokens per document:** 256

The default stack uses `tokenizers` + `onnxruntime` + `sqlite-vec` (fast, but
binary/Rust wheels). On hosts where those can't be installed, PACT
**automatically falls back** to a numpy-only backend — see
[Locked-down / restricted install](#locked-down--restricted-install-no-rust).

---

## Quick Start

```bash
# Index all existing knowledge files
python .claude/memory/pact-memory.py reindex --project-root .

# Search for something
python .claude/memory/pact-memory.py query "entity deleted but still shows in UI" --top 5

# Check what's indexed
python .claude/memory/pact-memory.py stats
```

Or use the `/pact-recall` slash command in Claude Code for inline search.

---

## Locked-down / restricted install (no Rust)

The default embedding path uses HuggingFace **`tokenizers`**, whose core is
**Rust**. On a locked-down or restricted host (e.g. a corporate Windows VM with
no compiler and no reachable package index) that wheel often can't be installed —
pip falls back to a source build, which needs Rust, and fails. `onnxruntime` and
`sqlite-vec` add two more binary wheels.

PACT ships a backend whose **only runtime dependency is `numpy`**, in
[`templates/memory/numpy_only/`](../templates/memory/numpy_only/):

| Layer | Default (Rust/binary) | numpy-only backend |
|-------|----------------------|-----------------|
| Tokenizer | `tokenizers` (Rust) | pure-Python WordPiece |
| Embedding | `onnxruntime` (C++) | pure-numpy BERT + fp16 `.npz` weights |
| Vector store | `sqlite-vec` (C ext) | stdlib `sqlite3` + numpy brute-force KNN |

The weights (`minilm_l6_v2.npz`, fp16 ~40MB, Apache-2.0) and `tokenizer.json`
**ship in the repo**, so a plain `git clone` already has them — no LFS, no
download. `pact-memory.py` **auto-detects** the missing binary deps and uses this
backend transparently; nothing to configure. Hosts that *do* have the fast deps
are unaffected (the fast path runs first and is byte-identical).

**It just works after a clone** — the only prerequisite is `numpy`
(`python -c "import numpy"`, almost always already present; it's the one wheel to
vendor offline if not). The corpus-`reindex` path additionally needs PyYAML
(pure-Python, not Rust); plain `query`/`store` do not.

Verified numerically identical to the default path: token ids exact, embedding
cosine 1.000000, nearest-neighbour ranking identical (fp16 weight diff ≤ 2.4e-4).
Full details + standalone usage: [`templates/memory/numpy_only/README.md`](../templates/memory/numpy_only/README.md).

Maintainers regenerate the weight files with `build_numpy_bundle.py` on a
connected machine.

---

## What Gets Indexed

| Source | What becomes a document | Type Tag |
|--------|------------------------|----------|
| `skills/*.yaml`, `skills/**/SKILL.md` | one doc per skill (purpose, triggers, first steps) **plus one small doc per trigger phrase** — a short message matches a short phrase far better than a whole skill | `skill` |
| `knowledge/**/*.md` | one doc per heading section (long sections windowed); a hit points at `file § heading` | `knowledge` |
| `knowledge/packages/*.yaml` | package name + its fields | `package` |
| `knowledge/research/*.yaml` | question, synthesis, decision, tags | `research` |
| `plans/dashboard/trees/*/streams/*.yaml` | **every task** is its own doc (name, status, due, notes) with its list path as context | `task` |
| `HANDOFF.yaml` | last session summary + top priorities ("where did we leave off?") | `handoff` |
| `bugs/{system}/*.yaml` | title, symptoms, root_cause, resolution, tags | `bug` |
| `bugs/_SOLUTIONS.yaml` | one doc per solution: title, symptom, root_cause, fix, tags | `solution` |
| `_FEEDBACK.jsonl` | task, score, wrong, right, tags | `feedback` |

Both layouts are read: `bugs/` or `.claude/bugs/`, `knowledge/` or `docs/reference/`.
Each document is stored with its file path, project name, and metadata (anchor, title, absolute path).
**Reindexing is incremental:** a content hash per file (`pact_files` table) means only changed files are
re-embedded, and docs of deleted files are dropped. `--force` re-embeds everything.

Set `PACT_SKIP_TEMPLATE_SOLUTIONS=1` to leave PACT's generic example solutions (the `SOL-00x` entries
`pact_init` copies from `templates/bugs/_SOLUTIONS.yaml`) out of the index, e.g. for a non-software project.

---

## Ranking

`score = cosine + KEYWORD_WEIGHT × keyword` and skills get `+ SKILL_BOOST` when ranking:

- **keyword** — IDF-weighted overlap between the query's content words and the doc. A rare word (an
  account number, a vendor or product name) carries almost full weight; a word in hundreds of docs almost
  none. Pure embeddings miss exact identifiers; this catches them.
- **skill boost** — when a procedure and a fact match equally, the procedure wins: the agent should follow
  the workflow, not rediscover it.
- **best chunk per file** — results are diverse files, not five sections of one note.

Defaults `PACT_MEMORY_KEYWORD_WEIGHT=0.15`, `PACT_MEMORY_SKILL_BOOST=0.10` (set both to `0` for pure
cosine). On a 34-question recall eval over a real non-code project (skills, ~130 knowledge articles,
tasks) these give hit@3 = 1.00 for chat messages and for tool calls, with off-topic queries scoring ≤ 0.38.
Results carry `score`, `cosine` and `keyword` so callers can threshold on them.

**Shared home project:** `--shared-project home` (or `PACT_SHARED_PROJECT`) admits that project's skills,
knowledge, research and packages into every other project's results — general procedures ("read a scanned
PDF") are found from inside any project; its tasks and hand-off are not.

---

## CLI Commands

### Store a document
```bash
python pact-memory.py store \
  --type bug \
  --id "meld-007" \
  --text "BLE advertising fails when Bluetooth audio is connected" \
  --file "bugs/meld/meld-007.yaml" \
  --project "myapp"
```

### Query (semantic search)
```bash
# Basic search
python pact-memory.py query "stale cache after provider update"

# Filter by type
python pact-memory.py query "encryption key derivation" --type research

# Filter by project
python pact-memory.py query "backup restore" --project myapp

# JSON output (for programmatic use)
python pact-memory.py query "sync conflict" --json --top 10

# Only confident matches; include a home project's skills/knowledge
python pact-memory.py query "read this scanned letter" --project taxes --shared-project home --min-score 0.35
```

### Reindex all knowledge (incremental)
```bash
python pact-memory.py reindex --project-root /path/to/project          # only changed files
python pact-memory.py reindex --project-root /path/to/project --force  # re-embed everything
```

### Index / remove a single file
```bash
python pact-memory.py index-file bugs/sync/sync-003.yaml --project myproject   # any indexed type; a deleted file is un-indexed
python pact-memory.py remove-file knowledge/old-note.md
```
`post-edit-pact-memory.sh` calls `index-file` after every edit of a knowledge file.

### Resident daemon (optional)
Loading the embedding model costs ~1 s per CLI call. For a harness that queries on every message or tool
call, run the daemon once; every CLI command then goes through its socket (~10-150 ms) and falls back to
in-process work if it isn't running:
```bash
python pact-memory.py serve --root ~/my-project --projects-dir ~/projects   # rescans every 5 min (--rescan N)
```
Socket: `PACT_MEMORY_SOCK` (default `~/.claude/pact-memory.sock`).

### Which Python
If the embedding deps live in a venv while hooks call plain `python3`, set `PACT_MEMORY_PYTHON` to the
venv's interpreter: the script re-execs itself into it once. `PACT_MODEL_DIR` points at an existing
all-MiniLM-L6-v2 folder (`tokenizer.json` + `onnx/model.onnx`) instead of the hf cache.

### Stats
```bash
python pact-memory.py stats
# Output: total docs, by type, by project
```

---

## Dashboard Integration

The dashboard server exposes vector search at `GET /recall?q=TEXT&top=5&type=bug`. The sidebar includes a search box that queries this endpoint and displays results inline.

---

## How Subagents Use It

The `pact-researcher` agent checks vector memory before doing external research:
1. Query for matching tags/topics
2. If a relevant document exists, read the source file
3. Only research externally if existing knowledge doesn't answer the question
4. After researching, save findings back (which auto-indexes them)

This creates a compound intelligence loop: each session's research makes future sessions smarter.
