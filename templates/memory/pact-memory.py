#!/usr/bin/env python3
"""
PACT Memory — Vector search layer for compound intelligence.

Fuzzy semantic search across a PACT project's knowledge systems:
  - skills/*.yaml, skills/**/SKILL.md      — procedures (one doc per skill + one per trigger phrase)
  - knowledge/**/*.md                       — knowledge notes, chunked by heading (hit -> file § heading)
  - knowledge/packages/*.yaml               — verified package knowledge
  - knowledge/research/*.yaml               — research synthesis   (or docs/reference/... legacy layout)
  - plans/dashboard/trees/*/streams/*.yaml  — every dashboard TASK is its own doc, with its list path
  - HANDOFF.yaml                            — where the last session left off
  - bugs/**/*.yaml, _SOLUTIONS.yaml, _FEEDBACK.jsonl   (or .claude/bugs/ legacy layout)

Ranking (query): cosine similarity + IDF-weighted keyword overlap (exact rare words such as an account
number or a vendor name count, not just meaning) + a small boost for skills (a matching procedure should
win over a fact about the same topic). Best chunk per file, so results are diverse. Both knobs are
environment-tunable (PACT_MEMORY_KEYWORD_WEIGHT, PACT_MEMORY_SKILL_BOOST; set both to 0 for pure cosine).

Uses sqlite-vec when available, else numpy brute force (Rust-free backend in numpy_only/), with
all-MiniLM-L6-v2 embeddings (ONNX, local, no API key). Single file: ~/.claude/pact-memory.db.
Reindexing is incremental (content hash per file).

Usage:
  python pact-memory.py query "entity deleted but still shows in UI" --top 5 [--project P] [--json]
  python pact-memory.py reindex --project-root /path/to/project [--force]
  python pact-memory.py index-file path/to/file [--project P]
  python pact-memory.py remove-file path/to/file
  python pact-memory.py store --type bug --id meld-007 --text "BLE write values null" --file bugs/meld/meld-007.yaml
  python pact-memory.py stats
  python pact-memory.py serve --root DIR [--root DIR ...] [--projects-dir DIR]   # optional resident daemon

Optional environment:
  PACT_MEMORY_DB               database path (default ~/.claude/pact-memory.db)
  PACT_MODEL_DIR               an existing all-MiniLM-L6-v2 dir (tokenizer.json + onnx/model.onnx)
  PACT_MEMORY_PYTHON           interpreter that has numpy/tokenizers/onnxruntime; re-exec'd into if this one lacks them
  PACT_MEMORY_SOCK             daemon socket (default ~/.claude/pact-memory.sock); CLI calls use it when present
  PACT_SHARED_PROJECT          a "home" project whose skills/knowledge are admitted into every project's results
  PACT_SKIP_TEMPLATE_SOLUTIONS =1 to leave PACT's generic example solutions (templates/bugs) out of the index
"""

import argparse
import hashlib
import json
import os
import re
import socket
import sqlite3
import struct
import sys
import time
from pathlib import Path

# ─── Configuration ───
PACT_DIR = os.path.join(os.path.expanduser('~'), '.claude')
DB_PATH = os.environ.get('PACT_MEMORY_DB', os.path.join(PACT_DIR, 'pact-memory.db'))
SOCK_PATH = os.environ.get('PACT_MEMORY_SOCK', os.path.join(PACT_DIR, 'pact-memory.sock'))
MODEL_ID = 'sentence-transformers/all-MiniLM-L6-v2'
EMBEDDING_DIM = 384
MAX_TOKENS = 256
SKILL_BOOST = float(os.environ.get('PACT_MEMORY_SKILL_BOOST', '0.10'))
KEYWORD_WEIGHT = float(os.environ.get('PACT_MEMORY_KEYWORD_WEIGHT', '0.15'))
SHARED_TYPES = ('skill', 'knowledge', 'research', 'package')
DOC_TYPES = ['skill', 'knowledge', 'package', 'research', 'task', 'handoff', 'bug', 'solution', 'feedback']
SKIP_FILES = {'repo_map.md', 'repo_map.json'}          # generated code maps: noise for recall
RESCAN_SECONDS = 300


# ─── Interpreter self-heal ───
# The embedding deps can live in a specific interpreter (a venv) while hooks call plain `python3`. Without
# them embed() would fall back to the slower numpy backend (or fail). Re-exec once into PACT_MEMORY_PYTHON.
def _ensure_deps():
    import importlib.util as _u
    if all(_u.find_spec(m) for m in ('numpy', 'tokenizers', 'onnxruntime')):
        return
    py = os.environ.get('PACT_MEMORY_PYTHON')
    if not py or os.environ.get('PACT_MEMORY_REEXEC') or not os.path.exists(py):
        return
    if os.path.realpath(sys.executable) == os.path.realpath(py) and sys.prefix != sys.base_prefix:
        return
    env = dict(os.environ, PACT_MEMORY_REEXEC='1')
    try:
        os.execve(py, [py, os.path.abspath(__file__)] + sys.argv[1:], env)
    except OSError:
        pass


# ─── Lazy-loaded globals ───
_tokenizer = None
_session = None
_model_dir = None
_pure_embed_fn = None    # set if falling back to the Rust-free numpy backend
_HAS_SQLITE_VEC = None   # determined lazily in get_db()


def get_model_dir():
    """Find (PACT_MODEL_DIR, the hf cache) or download the ONNX model."""
    global _model_dir
    if _model_dir:
        return _model_dir
    env_dir = os.environ.get('PACT_MODEL_DIR')
    if env_dir and os.path.exists(os.path.join(env_dir, 'onnx', 'model.onnx')):
        _model_dir = env_dir
        return _model_dir

    cache_dir = os.path.join(os.path.expanduser('~'), '.cache', 'pact-models')

    # Check if already downloaded
    from huggingface_hub import hf_hub_download
    try:
        model_path = hf_hub_download(MODEL_ID, 'onnx/model.onnx', cache_dir=cache_dir, local_files_only=True)
        _model_dir = str(Path(model_path).parent.parent)
        return _model_dir
    except Exception:
        pass

    # Download
    print('[PACT Memory] Downloading embedding model (one-time, ~80MB)...', file=sys.stderr)
    for f in ['onnx/model.onnx', 'tokenizer.json', 'tokenizer_config.json']:
        hf_hub_download(MODEL_ID, f, cache_dir=cache_dir)

    model_path = hf_hub_download(MODEL_ID, 'onnx/model.onnx', cache_dir=cache_dir, local_files_only=True)
    _model_dir = str(Path(model_path).parent.parent)
    print('[PACT Memory] Model ready.', file=sys.stderr)
    return _model_dir


def _numpy_model_dir():
    """Locate a Rust-free embedding bundle (minilm_l6_v2.npz + tokenizer.json).

    Search order: $PACT_NUMPY_MODEL_DIR, the bundled numpy_only/ dir next to this file (and
    its default numpy_only/pact_numpy_bundle/ build output), then any hf-cache
    snapshot that has had an npz staged alongside its tokenizer.json.
    """
    import glob
    here = os.path.dirname(os.path.realpath(__file__))
    cache = os.path.join(os.path.expanduser('~'), '.cache', 'pact-models')
    candidates = [
        os.environ.get('PACT_NUMPY_MODEL_DIR'),
        os.path.join(here, 'numpy_only'),
        os.path.join(here, 'numpy_only', 'pact_numpy_bundle'),
    ] + glob.glob(os.path.join(cache, 'models--*all-MiniLM-L6-v2', 'snapshots', '*'))
    for d in candidates:
        if d and os.path.exists(os.path.join(d, 'minilm_l6_v2.npz')) \
                and os.path.exists(os.path.join(d, 'tokenizer.json')):
            return d
    return None


def _init_pure_embed(reason=None):
    """Return a numpy-only embed(texts) closure, or raise if no bundle is found."""
    d = _numpy_model_dir()
    if not d:
        raise RuntimeError(
            'PACT embedding deps (tokenizers/onnxruntime) are unavailable and no '
            'Rust-free bundle was found. Build one with '
            'templates/memory/numpy_only/build_numpy_bundle.py and set PACT_NUMPY_MODEL_DIR '
            'to its folder. Original error: %r' % (reason,))
    numpy_only_dir = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'numpy_only')
    if numpy_only_dir not in sys.path:
        sys.path.insert(0, numpy_only_dir)
    import pact_embed_pure as pep
    print('[PACT Memory] tokenizers/onnxruntime unavailable — using Rust-free numpy '
          'backend (%s).' % d, file=sys.stderr)
    return lambda texts: pep.embed(texts, d)


def embed(texts):
    """Embed a list of strings into normalized vectors. Returns numpy array (N, 384)."""
    global _tokenizer, _session, _pure_embed_fn
    import numpy as np

    if not texts:
        return np.zeros((0, EMBEDDING_DIM), dtype=np.float32)

    # Rust-free numpy fallback (resolved once when the binary deps are missing).
    if _pure_embed_fn is not None:
        return np.asarray(_pure_embed_fn(list(texts)), dtype=np.float32)

    if _tokenizer is None:
        try:
            from tokenizers import Tokenizer
            import onnxruntime as ort
        except ImportError as e:
            _pure_embed_fn = _init_pure_embed(e)
            return np.asarray(_pure_embed_fn(list(texts)), dtype=np.float32)

        model_dir = get_model_dir()
        _tokenizer = Tokenizer.from_file(os.path.join(model_dir, 'tokenizer.json'))
        _tokenizer.enable_padding(pad_id=0, pad_token='[PAD]')
        _tokenizer.enable_truncation(max_length=MAX_TOKENS)
        _session = ort.InferenceSession(
            os.path.join(model_dir, 'onnx', 'model.onnx'),
            providers=['CPUExecutionProvider'],
        )

    out = []
    for i in range(0, len(texts), 32):          # batches keep memory flat on big reindexes
        encodings = _tokenizer.encode_batch(list(texts[i:i + 32]))
        input_ids = np.array([e.ids for e in encodings], dtype=np.int64)
        attention = np.array([e.attention_mask for e in encodings], dtype=np.int64)
        token_types = np.zeros_like(input_ids)

        outputs = _session.run(None, {
            'input_ids': input_ids,
            'attention_mask': attention,
            'token_type_ids': token_types,
        })

        # Mean pooling + L2 normalize
        token_emb = outputs[0]
        mask_exp = attention[:, :, np.newaxis].astype(np.float32)
        pooled = np.sum(token_emb * mask_exp, axis=1) / np.clip(mask_exp.sum(axis=1), 1e-9, None)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        out.append((pooled / norms).astype(np.float32))
    return np.concatenate(out)


def serialize_f32(vector):
    """Pack a float32 vector into bytes for sqlite-vec."""
    return struct.pack(f'{len(vector)}f', *vector)


def get_db(check_same_thread=True):
    """Open the pact-memory database, creating tables if needed.

    Uses the sqlite-vec extension for KNN when available; otherwise falls back to
    a plain BLOB table searched by numpy brute-force cosine (see query()). Sets
    the module-level _HAS_SQLITE_VEC flag that store()/query() branch on.
    WAL + busy_timeout make concurrent indexers (hooks, daemon) safe."""
    global _HAS_SQLITE_VEC
    os.makedirs(os.path.dirname(DB_PATH) or '.', exist_ok=True)
    db = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=check_same_thread)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=30000')

    db.executescript('''
        CREATE TABLE IF NOT EXISTS pact_docs (
            id TEXT PRIMARY KEY,
            type TEXT NOT NULL,        -- skill, knowledge, package, research, task, handoff, bug, solution, feedback
            text TEXT NOT NULL,         -- the searchable content
            file TEXT,                  -- source file path (relative)
            project TEXT,              -- project folder name
            metadata TEXT,             -- JSON blob for extra fields (anchor, title, show, path, ...)
            created_at TEXT DEFAULT (datetime('now')),
            updated_at TEXT DEFAULT (datetime('now'))
        );
        CREATE INDEX IF NOT EXISTS pact_docs_project_file ON pact_docs(project, file);
        CREATE TABLE IF NOT EXISTS pact_files (   -- incremental reindex: content hash per indexed file
            path TEXT PRIMARY KEY, project TEXT, sha TEXT, docs INTEGER, indexed_at TEXT
        );
    ''')

    try:
        db.enable_load_extension(True)
        import sqlite_vec
        sqlite_vec.load(db)
        db.execute(f'''CREATE VIRTUAL TABLE IF NOT EXISTS pact_vec USING vec0(
            id TEXT PRIMARY KEY,
            embedding float[{EMBEDDING_DIM}]
        )''')
        _HAS_SQLITE_VEC = True
    except Exception:
        # Rust-free / no-binary-extension fallback (e.g. restricted corp VM).
        _HAS_SQLITE_VEC = False
        db.execute('CREATE TABLE IF NOT EXISTS pact_vec_np (id TEXT PRIMARY KEY, embedding BLOB)')
    return db


def _put(db, doc_id, doc_type, text, vec, file=None, project=None, metadata=None):
    db.execute('''
        INSERT INTO pact_docs (id, type, text, file, project, metadata, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, datetime('now'))
        ON CONFLICT(id) DO UPDATE SET
            type=excluded.type, text=excluded.text, file=excluded.file,
            project=excluded.project, metadata=excluded.metadata,
            updated_at=datetime('now')
    ''', (doc_id, doc_type, text, file, project, json.dumps(metadata) if metadata else None))
    if _HAS_SQLITE_VEC:
        db.execute('DELETE FROM pact_vec WHERE id = ?', (doc_id,))
        db.execute('INSERT INTO pact_vec (id, embedding) VALUES (?, ?)', (doc_id, serialize_f32(vec)))
    else:
        db.execute('INSERT INTO pact_vec_np (id, embedding) VALUES (?, ?) '
                   'ON CONFLICT(id) DO UPDATE SET embedding=excluded.embedding',
                   (doc_id, serialize_f32(vec)))


def _delete_ids(db, ids):
    for i in ids:
        db.execute('DELETE FROM pact_docs WHERE id = ?', (i,))
        db.execute('DELETE FROM pact_vec WHERE id = ?' if _HAS_SQLITE_VEC else 'DELETE FROM pact_vec_np WHERE id = ?', (i,))


def store(doc_id, doc_type, text, file=None, project=None, metadata=None):
    """Store or update a document with its embedding."""
    db = get_db()
    vec = embed([text])[0]
    _put(db, doc_id, doc_type, text, vec, file, project, metadata)
    db.commit()
    db.close()


# ─── Extraction: file -> docs ───
STOP = set("""a about above after again against all am an and any are aren't as at be because been before being
below between both but by can can't cannot could couldn't did didn't do does doesn't doing don't down during each
few for from further get got had hadn't has hasn't have haven't having he her here hers herself him himself his how
i i'd i'll i'm i've if in into is isn't it it's its itself just let's like me more most mustn't my myself need no nor
not now of off on once only or other ought our ours ourselves out over own please same shan't she should shouldn't so
some such than that that's the their theirs them themselves then there there's these they this those through to too
under until up us very was wasn't we we'd we'll we're we've were weren't what what's when where which while who whom
why will with won't would wouldn't you you'd you'll you're you've your yours yourself yourselves also want know
tell show give make take look use used using thing things stuff okay ok yes yeah hey hi thanks thank much many
really still back last next first new old one two way time day week month year years did done going go""".split())
TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9'\-]*[a-z0-9]|[a-z0-9]")
HEAD_RE = re.compile(r"^(#{1,4})\s+(.*?)\s*#*\s*$")


def terms(text):
    """Lower-cased content words (len>=3 or digits), stopwords removed; light plural folding."""
    out = []
    for t in TOKEN_RE.findall((text or '').lower()):
        t = t.strip("'-")
        if len(t) < 3 and not t.isdigit():
            continue
        if t in STOP:
            continue
        if len(t) > 4 and t.endswith('s') and not t.endswith('ss'):
            t = t[:-1]
        out.append(t)
    return out


def _s(x):
    if x is None:
        return ''
    if isinstance(x, (list, tuple)):
        return '; '.join(_s(i) for i in x if _s(i))
    if isinstance(x, dict):
        return '; '.join(f'{k}: {_s(v)}' for k, v in x.items() if _s(v))
    return str(x).strip()


def _windows(text, size=170, overlap=30):
    w = text.split()
    if len(w) <= size + 20:
        return [text]
    out, i = [], 0
    while i < len(w):
        out.append(' '.join(w[i:i + size]))
        if i + size >= len(w):
            break
        i += size - overlap
    return out


def chunk_markdown(text, fallback_title):
    """[(anchor, title, body)] split by headings; long sections windowed (<=~170 words)."""
    lines = text.splitlines()
    title = fallback_title
    for ln in lines:
        m = HEAD_RE.match(ln)
        if m and len(m.group(1)) == 1:
            title = m.group(2).strip()
            break
    if lines and lines[0].strip() == '---':          # front matter -> one line of plain values
        try:
            end = lines.index('---', 1)
            fm = ' '.join(l.split(':', 1)[1].strip() for l in lines[1:end] if ':' in l)
            lines = [fm] + lines[end + 1:]
        except ValueError:
            pass
    sections, stack, buf = [], [], []

    def flush():
        body = '\n'.join(buf).strip()
        if body:
            sections.append((' > '.join(h for _, h in stack) or title, body))

    for ln in lines:
        m = HEAD_RE.match(ln)
        if m:
            flush()
            buf = []
            lvl = len(m.group(1))
            stack = [(l, h) for l, h in stack if l < lvl] + [(lvl, m.group(2).strip())]
        else:
            buf.append(ln)
    flush()
    out = []
    for anchor, body in sections:
        body = re.sub(r'\n{2,}', '\n', body)
        for i, piece in enumerate(_windows(body)):
            out.append((anchor + (f' (part {i + 1})' if i else ''), title, piece))
    if not out and text.strip():
        out.append((title, title, text.strip()[:1500]))
    return out


def classify(rel):
    """Doc type for a project-relative path, or None if not indexed (both PACT layouts)."""
    r = rel.replace('\\', '/')
    base = os.path.basename(r)
    parts = r.split('/')
    if base.startswith('_') and base not in ('_SOLUTIONS.yaml', '_FEEDBACK.jsonl'):
        return None
    if base in SKIP_FILES:
        return None
    if r == 'HANDOFF.yaml':
        return 'handoff'
    if parts[0] == 'skills' and (r.endswith(('.yaml', '.yml')) or base == 'SKILL.md'):
        return 'skill'
    knowledge = parts[0] == 'knowledge' or r.startswith('docs/reference/')
    if knowledge:
        inner = parts[1:-1] if parts[0] == 'knowledge' else parts[2:-1]
        if 'research' in inner and r.endswith(('.yaml', '.yml', '.md')):
            return 'research'
        if 'packages' in inner and r.endswith(('.yaml', '.yml')):
            return 'package'
        if r.endswith('.md'):
            return 'knowledge'
        return None
    if parts[0] == 'plans' and 'streams' in parts and r.endswith(('.yaml', '.yml')):
        return 'task'
    if parts[0] == 'bugs' or (parts[0] == '.claude' and len(parts) > 1 and parts[1] == 'bugs'):
        if base == '_SOLUTIONS.yaml':
            return 'solution'
        if base == '_FEEDBACK.jsonl':
            return 'feedback'
        if r.endswith('.yaml'):
            return 'bug'
    return None


TOP_DIRS = ('knowledge', 'skills', 'plans', 'bugs', '.claude', 'docs')
SKIP_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv'}


def scope_files(root):
    """All indexable files of a project root (relative paths)."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace('\\', '/')
        keep = []
        for d in dirnames:
            if d in SKIP_DIRS:
                continue
            if rel_dir == '.' and d not in TOP_DIRS:
                continue
            if rel_dir == '.claude' and d != 'bugs':
                continue
            if rel_dir == 'docs' and d != 'reference':
                continue
            keep.append(d)
        dirnames[:] = keep
        for f in filenames:
            rel = f if rel_dir == '.' else f'{rel_dir}/{f}'
            if classify(rel):
                out.append(rel)
    return sorted(out)


_TPL_TITLES = None


def _template_solution_titles():
    """Titles of PACT's generic example solutions (templates/bugs/_SOLUTIONS.yaml), when asked to skip them."""
    global _TPL_TITLES
    if _TPL_TITLES is None:
        _TPL_TITLES = set()
        if os.environ.get('PACT_SKIP_TEMPLATE_SOLUTIONS') == '1':
            here = Path(__file__).resolve().parent
            for cand in (os.environ.get('PACT_TEMPLATE_SOLUTIONS'), here.parent / 'bugs' / '_SOLUTIONS.yaml',
                         Path.home() / 'pact' / 'templates' / 'bugs' / '_SOLUTIONS.yaml'):
                if cand and os.path.exists(cand):
                    try:
                        import yaml
                        for s in (yaml.safe_load(open(cand, encoding='utf-8')) or {}).get('solutions') or []:
                            if isinstance(s, dict) and s.get('title'):
                                _TPL_TITLES.add(str(s['title']).strip())
                    except Exception:
                        pass
                    break
    return _TPL_TITLES


def extract(rel, abspath, dtype):
    """[(key, type, anchor, title, embed_text, show_text, meta)] for one file."""
    try:
        raw = open(abspath, encoding='utf-8', errors='replace').read()
    except Exception:
        return []
    base = os.path.basename(rel)
    stem = re.sub(r'\.(ya?ml|md|jsonl)$', '', base)
    out = []

    def add(key, typ, anchor, title, body, meta=None, show=None):
        body = (body or '').strip()
        if len(body) < 8:
            return
        lead = f'{title} — {anchor}' if anchor and anchor != title else title
        out.append((key, typ, anchor or title, title, f'{lead}: {body}'[:2400], (show or body)[:300], meta or {}))

    if rel.endswith('.md'):
        name = stem if stem != 'SKILL' else os.path.basename(os.path.dirname(rel))
        chunks = chunk_markdown(raw, name.replace('_', ' ').replace('-', ' '))
        if dtype == 'skill':
            title = chunks[0][1] if chunks else name
            add('skill', 'skill', title, title, ' '.join(' '.join(c[2] for c in chunks).split()[:200]))
        else:
            for i, (anchor, title, body) in enumerate(chunks):
                add(f'c{i}', dtype, anchor, title, body)
        return out

    if rel.endswith('.jsonl'):
        for i, line in enumerate(raw.splitlines()):
            try:
                r = json.loads(line)
            except Exception:
                continue
            add(f'f{i}', 'feedback', r.get('task', 'feedback'), 'Feedback',
                f"Task: {r.get('task', '')}. Score: {r.get('score', '')}/5. Wrong: {r.get('wrong', '')}. "
                f"Right: {r.get('right', '')}. Tags: {_s(r.get('tags'))}", {'score': r.get('score'), 'task': r.get('task')})
        return out

    import yaml
    try:
        data = yaml.safe_load(raw)
    except Exception:
        data = None
    d = data if isinstance(data, dict) else {}

    if dtype == 'skill':
        name = _s(d.get('skill') or d.get('name') or stem).replace('_', ' ')
        purpose = _s(d.get('purpose') or d.get('description') or d.get('summary'))
        trig = _s(d.get('triggers') or d.get('when_to_use'))
        steps = d.get('procedure') or d.get('steps') or {}
        if isinstance(steps, dict):
            steps_txt = ' '.join(_s(v.get('what') if isinstance(v, dict) else v) for v in steps.values())
        else:
            steps_txt = _s(steps)
        add('skill', 'skill', name, name, f"{purpose} When to use: {trig}. Steps: {' '.join(steps_txt.split()[:120])}",
            {'skill': name})
        # One small doc per trigger phrase: a short message matches a short phrase far better than a ~200-word
        # skill. The skill's first purpose sentence rides along so a bare phrase can't match off-topic chatter.
        first = re.split(r'(?<=[.!?])\s', purpose.strip(), maxsplit=1)[0][:200]
        tl = d.get('triggers') or []
        for i, t in enumerate(tl if isinstance(tl, list) else [tl]):
            t = _s(t)
            if len(t) >= 3:
                add(f'trig{i}', 'skill', name, name, f'{t}. ({name}: {first})', {'skill': name, 'trigger': t}, show=purpose)
        return out

    if dtype == 'task':
        # Stream ledger: node -> (children ->)* tasks (-> subtasks). Each task is its own doc, with its list path
        # as context, so a message about one task finds THAT task, not the whole stream file.
        def walk_tasks(items, path, prefix):
            for i, t in enumerate(items or []):
                if not isinstance(t, dict):
                    continue
                name = _s(t.get('name') or t.get('title'))
                notes = ' '.join(_s(t.get(k)) for k in ('note', 'notes', 'claude_notes', 'verdict_notes', 'intent', 'description', 'why'))
                status = _s(t.get('status')) or 'todo'
                due = _s(t.get('due'))
                add(f't{prefix}{i}', 'task', name, f'Task board: {path}',
                    f"{name}. Status: {status}{'. Due: ' + due if due else ''}. {notes}",
                    {'name': name[:160], 'status': status, 'due': due, 'list': path})
                walk_tasks(t.get('subtasks') or t.get('children'), path, f'{prefix}{i}.')

        def walk_node(node, path, prefix):
            if not isinstance(node, dict):
                return
            name = _s(node.get('name'))
            here = f'{path} > {name}' if path and name else (name or path)
            walk_tasks(node.get('tasks'), here, prefix)
            for j, ch in enumerate(node.get('children') or []):
                if isinstance(ch, dict) and ch.get('status') is not None and not ch.get('tasks') and not ch.get('children'):
                    walk_tasks([ch], here, f'{prefix}c{j}.')     # a leaf child that is itself a task
                else:
                    walk_node(ch, here, f'{prefix}c{j}.')

        walk_node(d.get('node', d), '', '')
        return out

    if dtype == 'handoff':
        add('handoff', 'handoff', 'Last hand-off', 'HANDOFF: where we left off',
            "Where we left off: what we did last time, what we worked on in the last session, and what's next "
            f"(top priorities). Last session: {_s(d.get('last_session_summary'))} Top priorities: {_s(d.get('top_priorities'))}",
            {'updated': _s(d.get('last_updated'))},
            show=f"Top priorities: {_s(d.get('top_priorities'))} | Last session: {_s(d.get('last_session_summary'))}")
        return out

    if dtype == 'solution':
        tpl = _template_solution_titles()
        for s in d.get('solutions') or []:
            if isinstance(s, dict) and _s(s.get('title')) not in tpl:
                sid = _s(s.get('id')) or str(len(out))
                add(f's:{sid}', 'solution', _s(s.get('title')) or sid, 'Solved problem',
                    f"{_s(s.get('title'))}. {_s(s.get('symptom'))} {_s(s.get('root_cause'))} {_s(s.get('fix'))} {_s(s.get('tags'))}",
                    {'sol_id': sid, 'title': _s(s.get('title'))})
        return out

    if dtype == 'bug':
        res = d.get('resolution', d.get('fix', ''))
        res = res.get('summary', '') if isinstance(res, dict) else res
        add('bug', 'bug', _s(d.get('title')) or stem, f'Bug {stem}',
            f"{_s(d.get('title'))}. {_s(d.get('symptoms', d.get('symptom')))} Cause: {_s(d.get('root_cause'))[:300]} "
            f"Fix: {_s(res)[:300]} {_s(d.get('tags'))}")
        return out

    if dtype == 'research':
        if rel.endswith('.md'):
            return out
        q = _s(d.get('question') or d.get('topic') or stem)
        add('research', 'research', q, q, f"{_s(d.get('synthesis'))} {_s(d.get('decision'))} {_s(d.get('tags'))}")
        return out

    if dtype == 'package':
        name = _s(d.get('package') or d.get('name') or stem)
        body = ' '.join(f'{k}: {_s(v)}' for k, v in d.items() if k not in ('package', 'name') and _s(v))
        add('package', 'package', name, f'Package {name}', ' '.join(body.split()[:220]))
        return out
    return out


# ─── Indexing ───
def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 16), b''):
            h.update(b)
    return h.hexdigest()


def _file_doc_ids(db, project, rel, abspath):
    return [r[0] for r in db.execute('SELECT id FROM pact_docs WHERE project IS ? AND (file = ? OR file = ?)',
                                     (project, rel, abspath))]


def index_one(db, project, root, rel, force=False):
    """(Re)index one file if its content changed. Returns docs written (0 if unchanged/out of scope)."""
    abspath = os.path.join(root, rel)
    dtype = classify(rel)
    if not dtype or not os.path.isfile(abspath):
        return 0
    sha = _sha(abspath)
    row = db.execute('SELECT sha FROM pact_files WHERE path = ?', (abspath,)).fetchone()
    if row and row[0] == sha and not force:
        return 0
    chunks = extract(rel, abspath, dtype)
    vecs = embed([c[4] for c in chunks]) if chunks else []
    with db:
        _delete_ids(db, _file_doc_ids(db, project, rel, abspath))
        for (key, typ, anchor, title, etext, show, meta), v in zip(chunks, vecs):
            m = dict(meta, anchor=anchor, title=title, show=show, path=abspath)
            _put(db, f'{typ}:{project}:{rel}#{key}', typ, etext, v, rel, project, m)
        db.execute('INSERT OR REPLACE INTO pact_files VALUES (?, ?, ?, ?, datetime("now"))',
                   (abspath, project, sha, len(chunks)))
    return len(chunks)


def find_project_root(path):
    """Nearest ancestor that looks like a PACT project (HANDOFF.yaml, .claude/ or .git)."""
    d = os.path.realpath(path if os.path.isdir(path) else os.path.dirname(path))
    while d and d != os.path.dirname(d):
        if any(os.path.exists(os.path.join(d, m)) for m in ('HANDOFF.yaml', '.claude', '.git')):
            return d
        d = os.path.dirname(d)
    return None


def reindex(project_root, force=False, db=None):
    """Incrementally (re)index every PACT knowledge file of a project; drop docs of files that are gone.
    Returns the number of docs written (0 when nothing changed)."""
    root = os.path.realpath(project_root)
    project_name = os.path.basename(root)
    own = db is None
    db = db or get_db()
    rels = scope_files(root)
    written = 0
    for rel in rels:
        try:
            written += index_one(db, project_name, root, rel, force)
        except Exception as e:
            print(f'  SKIP {rel}: {e}', file=sys.stderr)
    present = set(rels) | {os.path.join(root, r) for r in rels}
    gone = [(i, f) for i, f in db.execute('SELECT id, file FROM pact_docs WHERE project = ?', (project_name,))
            if f not in present and not str(i).startswith('feedback:') and not str(f or '').startswith(PACT_DIR)]
    with db:
        _delete_ids(db, [i for i, _ in gone])
        for p in [p for (p,) in db.execute('SELECT path FROM pact_files WHERE project = ?', (project_name,)) if p not in present]:
            db.execute('DELETE FROM pact_files WHERE path = ?', (p,))

    # Global ratings fallback (no project feedback file): ~/.claude/pact-ratings.jsonl
    if not any(classify(r) == 'feedback' for r in rels):
        ratings = os.path.join(PACT_DIR, 'pact-ratings.jsonl')
        if os.path.isfile(ratings):
            sha = _sha(ratings)
            row = db.execute('SELECT sha FROM pact_files WHERE path = ?', (ratings + '#' + project_name,)).fetchone()
            if force or not row or row[0] != sha:
                chunks = extract('bugs/_FEEDBACK.jsonl', ratings, 'feedback')
                vecs = embed([c[4] for c in chunks]) if chunks else []
                with db:
                    _delete_ids(db, [r[0] for r in db.execute('SELECT id FROM pact_docs WHERE project = ? AND file = ?',
                                                               (project_name, ratings))])
                    for (key, typ, anchor, title, etext, show, meta), v in zip(chunks, vecs):
                        _put(db, f'feedback:{project_name}:{key}', 'feedback', etext, v, ratings, project_name,
                             dict(meta, anchor=anchor, title=title, show=show, path=ratings))
                    db.execute('INSERT OR REPLACE INTO pact_files VALUES (?, ?, ?, ?, datetime("now"))',
                               (ratings + '#' + project_name, project_name, sha, len(chunks)))
                written += len(chunks)
    if own:
        db.close()
    return written


def index_single_file(filepath, project=None, db=None):
    """Index (or un-index, if deleted) one knowledge file. Silently skips files outside the indexed scope."""
    filepath = os.path.abspath(filepath)
    root = find_project_root(filepath)
    if root is None:
        print(f'Not inside a project: {filepath}', file=sys.stderr)
        return 0
    project = project or os.path.basename(root)
    rel = os.path.relpath(os.path.realpath(filepath), root).replace('\\', '/')
    if not classify(rel):
        return 0
    own = db is None
    db = db or get_db()
    if not os.path.exists(filepath):
        with db:
            _delete_ids(db, _file_doc_ids(db, project, rel, os.path.join(root, rel)))
            db.execute('DELETE FROM pact_files WHERE path = ?', (os.path.join(root, rel),))
        n = 0
    else:
        n = index_one(db, project, root, rel)
    if own:
        db.close()
    return n


def remove_file(filepath, db=None):
    p = os.path.realpath(filepath)
    own = db is None
    db = db or get_db()
    ids = [r[0] for r in db.execute('SELECT id FROM pact_docs WHERE file = ? OR metadata LIKE ?',
                                    (p, f'%"path": {json.dumps(p)}%'))]
    with db:
        _delete_ids(db, ids)
        db.execute('DELETE FROM pact_files WHERE path = ?', (p,))
    if own:
        db.close()
    return len(ids)


# ─── Query ───
class _Corpus:
    """Docs + vectors in memory; rebuilt only when the DB changes (cheap signature check)."""

    def __init__(self):
        self.sig, self.rows, self.mat, self.terms = None, [], None, []

    def load(self, db):
        import numpy as np
        sig = db.execute('SELECT COUNT(*), COALESCE(MAX(updated_at), ""), COALESCE(SUM(LENGTH(id)), 0) FROM pact_docs').fetchone()
        if sig == self.sig:
            return
        docs = {r[0]: r for r in db.execute('SELECT id, type, text, file, project, metadata FROM pact_docs')}
        vt = 'pact_vec' if _HAS_SQLITE_VEC else 'pact_vec_np'
        rows, vecs = [], []
        for vid, emb in db.execute(f'SELECT id, embedding FROM {vt}'):
            r = docs.get(vid)
            if r is None or emb is None:
                continue
            rows.append(r)
            vecs.append(np.frombuffer(emb, dtype=np.float32))
        self.rows = rows
        self.mat = np.vstack(vecs) if vecs else np.zeros((0, EMBEDDING_DIM), np.float32)
        self.meta = [json.loads(r[5]) if r[5] else {} for r in rows]
        self.terms = [set(terms(f"{m.get('title', '')} {m.get('anchor', '')} {r[2]} {r[3] or ''}"))
                      for r, m in zip(rows, self.meta)]
        self.sig = sig


_CORPUS = _Corpus()


def query(text, top_k=5, doc_type=None, project=None, min_score=None, shared_project=None,
          exclude_types=None, db=None):
    """Hybrid search. Returns list of
    {id, type, text, file, path, project, anchor, title, score, cosine, keyword, skill_boosted, metadata}.
    `project` may be comma-separated; `shared_project` (default $PACT_SHARED_PROJECT) adds that project's
    skills/knowledge/research/packages to any project's results."""
    import numpy as np
    own = db is None
    db = db or get_db()
    _CORPUS.load(db)
    if own:
        db.close()
    rows, mat = _CORPUS.rows, _CORPUS.mat
    if not rows:
        return []
    shared_project = shared_project if shared_project is not None else os.environ.get('PACT_SHARED_PROJECT')
    allowed = {p.strip() for p in project.split(',') if p.strip()} if project else None
    excl = set(exclude_types or ())
    idx = []
    for i, r in enumerate(rows):
        typ, proj = r[1], r[4]
        if doc_type and typ != doc_type:
            continue
        if not doc_type and typ in excl:
            continue
        if allowed is not None and proj and proj not in allowed:
            if not (shared_project and proj == shared_project and typ in SHARED_TYPES):
                continue
        idx.append(i)
    if not idx:
        return []
    q = (text or '').strip()[:2000]
    qv = embed([q])[0]
    cos = mat[idx] @ qv
    # Keyword overlap: each query word weighs by how RARE it is among the visible docs (absolute IDF in [0,1]),
    # divided by the number of query words (min 2) so one matching word can't max out the bonus.
    qt = list(dict.fromkeys(terms(q)))
    n = len(idx)
    kw = np.zeros(n, np.float32)
    if qt:
        logn = float(np.log(n + 1)) or 1.0
        w = {}
        for t in qt:
            df = sum(1 for i in idx if t in _CORPUS.terms[i])
            if df:
                w[t] = min(1.0, float(np.log((n + 1) / (df + 0.5))) / logn)
        denom = max(len(qt), 2)
        if w:
            for j, i in enumerate(idx):
                kw[j] = sum(v for t, v in w.items() if t in _CORPUS.terms[i]) / denom
    score = cos + KEYWORD_WEIGHT * kw
    rank = score + np.array([SKILL_BOOST if rows[i][1] == 'skill' else 0.0 for i in idx], np.float32)
    seen, out = set(), []
    for j in np.argsort(-rank):
        i = idx[j]
        r, m = rows[i], _CORPUS.meta[i]
        key = (r[4], r[3])
        if key in seen:                       # best chunk per file: diverse results
            continue
        if min_score is not None and score[j] < min_score:
            continue
        seen.add(key)
        out.append({'id': r[0], 'type': r[1], 'text': (m.get('show') or r[2])[:300], 'file': r[3],
                    'path': m.get('path') or r[3], 'project': r[4], 'anchor': m.get('anchor', ''),
                    'title': m.get('title', ''), 'score': round(float(score[j]), 4),
                    'cosine': round(float(cos[j]), 4), 'keyword': round(float(kw[j]), 4),
                    'skill_boosted': r[1] == 'skill', 'metadata': m or None})
        if len(out) >= top_k:
            break
    return out


def stats(db=None):
    """Return database statistics."""
    own = db is None
    db = db or get_db()
    total = db.execute('SELECT COUNT(*) FROM pact_docs').fetchone()[0]
    by_type = db.execute('SELECT type, COUNT(*) FROM pact_docs GROUP BY type ORDER BY COUNT(*) DESC').fetchall()
    by_project = db.execute('SELECT project, COUNT(*) FROM pact_docs WHERE project IS NOT NULL GROUP BY project ORDER BY COUNT(*) DESC').fetchall()
    files = db.execute('SELECT COUNT(*) FROM pact_files').fetchone()[0]
    if own:
        db.close()
    return {'total': total, 'files': files, 'by_type': dict(by_type), 'by_project': dict(by_project)}


# ─── Optional resident daemon (model loaded once: ~10 ms queries instead of a ~1 s model load) ───
def _handle(req, db):
    cmd = req.get('cmd')
    if cmd == 'query':
        return query(req.get('text', ''), int(req.get('top', 5)), req.get('type'), req.get('project'),
                     req.get('min_score'), req.get('shared_project'), req.get('exclude_types'), db=db)
    if cmd == 'index-file':
        return index_single_file(req['path'], req.get('project'), db=db)
    if cmd == 'remove-file':
        return remove_file(req['path'], db=db)
    if cmd == 'reindex':
        return reindex(req['root'], bool(req.get('force')), db=db)
    if cmd == 'stats':
        return stats(db=db)
    if cmd == 'ping':
        return {'ok': True}
    return {'error': f'unknown cmd {cmd}'}


def _project_roots(roots, projects_dir):
    out = [os.path.realpath(r) for r in roots or [] if os.path.isdir(r)]
    if projects_dir and os.path.isdir(projects_dir):
        for n in sorted(os.listdir(projects_dir)):
            p = os.path.join(projects_dir, n)
            if os.path.isdir(p) and any(os.path.exists(os.path.join(p, m)) for m in ('HANDOFF.yaml', '.claude', 'skills')):
                out.append(os.path.realpath(p))
    return list(dict.fromkeys(out))


def serve(roots, projects_dir=None, sock=SOCK_PATH, rescan=RESCAN_SECONDS):
    import socketserver
    import threading
    db = get_db(check_same_thread=False)  # one connection, all access serialized by `lock`
    lock = threading.Lock()
    embed(['warm up'])

    def scan():
        return {os.path.basename(r): reindex(r, db=db) for r in _project_roots(roots, projects_dir)}

    with lock:
        print(json.dumps({'startup_reindex': scan()}), flush=True)

    class H(socketserver.StreamRequestHandler):
        def handle(self):
            try:
                req = json.loads(self.rfile.readline().decode('utf-8') or '{}')
                with lock:
                    res = _handle(req, db)
                self.wfile.write((json.dumps({'ok': True, 'result': res}) + '\n').encode())
            except Exception as e:
                self.wfile.write((json.dumps({'ok': False, 'error': str(e)}) + '\n').encode())

    class S(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    if os.path.exists(sock):
        os.unlink(sock)
    srv = S(sock, H)
    os.chmod(sock, 0o600)

    def loop():
        while True:
            time.sleep(rescan)
            try:
                with lock:
                    res = {k: v for k, v in scan().items() if v}
                if res:
                    print(json.dumps({'rescan': res}), flush=True)
            except Exception as e:
                print(f'rescan error: {e}', flush=True)

    if rescan > 0:
        threading.Thread(target=loop, daemon=True).start()
    print(f'pact-memory serving on {sock}', flush=True)
    srv.serve_forever()


def client(req, timeout=20):
    """Ask the daemon; None if it isn't running (the caller then works in-process)."""
    if not os.path.exists(SOCK_PATH):
        return None
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        s.connect(SOCK_PATH)
        s.sendall((json.dumps(req) + '\n').encode())
        buf = b''
        while not buf.endswith(b'\n'):
            b = s.recv(1 << 16)
            if not b:
                break
            buf += b
        s.close()
        r = json.loads(buf.decode())
        return r['result'] if r.get('ok') else None
    except Exception:
        return None


def main():
    parser = argparse.ArgumentParser(description='PACT Memory — vector search for compound intelligence')
    sub = parser.add_subparsers(dest='command')

    # store
    p_store = sub.add_parser('store', help='Store a document')
    p_store.add_argument('--type', required=True, choices=DOC_TYPES)
    p_store.add_argument('--id', required=True)
    p_store.add_argument('--text', required=True)
    p_store.add_argument('--file', default=None)
    p_store.add_argument('--project', default=None)

    # query
    p_query = sub.add_parser('query', help='Search for similar documents')
    p_query.add_argument('text', help='Search query')
    p_query.add_argument('--top', type=int, default=5)
    p_query.add_argument('--type', default=None, choices=DOC_TYPES)
    p_query.add_argument('--project', default=None, help='project name(s), comma-separated')
    p_query.add_argument('--shared-project', default=None, help='home project whose skills/knowledge every project sees')
    p_query.add_argument('--min-score', type=float, default=None)
    p_query.add_argument('--json', action='store_true', help='Output as JSON')
    p_query.add_argument('--no-daemon', action='store_true')

    # reindex
    p_reindex = sub.add_parser('reindex', help='Re-index all PACT knowledge files (incremental)')
    p_reindex.add_argument('--project-root', required=True)
    p_reindex.add_argument('--force', action='store_true', help='re-embed every file even if unchanged')

    # index-file / remove-file
    p_index = sub.add_parser('index-file', help='Index a single PACT knowledge file')
    p_index.add_argument('filepath', help='Path to the knowledge file')
    p_index.add_argument('--project', default=None)
    p_rm = sub.add_parser('remove-file', help='Remove a file from the index')
    p_rm.add_argument('filepath')

    # stats
    p_stats = sub.add_parser('stats', help='Show database statistics')
    p_stats.add_argument('--json', action='store_true')

    # serve
    p_serve = sub.add_parser('serve', help='Resident daemon on a unix socket (optional)')
    p_serve.add_argument('--root', action='append', default=[], help='a project root to keep indexed (repeatable)')
    p_serve.add_argument('--projects-dir', default=None, help='also keep every project under this dir indexed')
    p_serve.add_argument('--socket', default=SOCK_PATH)
    p_serve.add_argument('--rescan', type=int, default=RESCAN_SECONDS, help='seconds between rescans (0 = off)')

    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
        return

    if args.command == 'serve':
        _ensure_deps()
        serve(args.root, args.projects_dir, args.socket, args.rescan)
        return

    req = None
    if args.command == 'query':
        req = {'cmd': 'query', 'text': args.text, 'top': args.top, 'type': args.type, 'project': args.project,
               'min_score': args.min_score, 'shared_project': args.shared_project}
    elif args.command == 'index-file':
        req = {'cmd': 'index-file', 'path': os.path.abspath(args.filepath), 'project': args.project}
    elif args.command == 'remove-file':
        req = {'cmd': 'remove-file', 'path': os.path.abspath(args.filepath)}
    elif args.command == 'reindex':
        req = {'cmd': 'reindex', 'root': os.path.realpath(args.project_root), 'force': args.force}
    elif args.command == 'stats':
        req = {'cmd': 'stats'}

    if args.command == 'store':
        _ensure_deps()
        store(args.id, args.type, args.text, file=args.file, project=args.project)
        print(f'Stored: {args.id}')
        return

    res = None if getattr(args, 'no_daemon', False) else client(req)
    if res is None:
        _ensure_deps()
        db = get_db()
        res = _handle(req, db)
        db.close()

    if args.command == 'query':
        if args.json:
            print(json.dumps(res, indent=1))
        elif not res:
            print('No results found.')
        else:
            for r in res:
                print(f"  [{int(r['score'] * 100)}%] [{r['type']}] {r['project']}/{r['file']}"
                      f"{('  § ' + r['anchor']) if r.get('anchor') else ''}")
                print(f"       {r['text'][:120]}")
                print()
    elif args.command == 'index-file':
        print(f'Indexed {res} doc(s) from {args.filepath}' if res else f'Nothing indexed for {args.filepath} (unchanged or out of scope)')
    elif args.command == 'remove-file':
        print(f'Removed {res} doc(s)')
    elif args.command == 'reindex':
        s = stats()
        print(f'Indexed {res} documents. Total: {s["total"]}')
        print(f'By type: {s["by_type"]}')
    elif args.command == 'stats':
        if getattr(args, 'json', False):
            print(json.dumps(res))
        else:
            print(f'Total documents: {res["total"]} (from {res.get("files", 0)} files)')
            print(f'By type: {res["by_type"]}')
            if res['by_project']:
                print(f'By project: {res["by_project"]}')


if __name__ == '__main__':
    main()
