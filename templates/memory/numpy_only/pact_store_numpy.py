"""Rust-free, dependency-light vector store for PACT memory.

Persistence via the Python stdlib `sqlite3` (no sqlite-vec extension); KNN via
numpy brute-force cosine. For PACT-scale corpora (hundreds to low-thousands of
docs) brute force over an in-memory matrix is sub-millisecond, so the sqlite-vec
binary extension is unnecessary. Pairs with pact_embed_pure.embed().

Runtime deps: numpy + stdlib only. Works on CPython 3.10–3.13.
"""
import json
import sqlite3

import numpy as np

EMBEDDING_DIM = 384


class NumpyVecStore:
    def __init__(self, db_path):
        self.db = sqlite3.connect(db_path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS docs ("
            "id TEXT PRIMARY KEY, text TEXT, meta TEXT, vec BLOB)"
        )
        self.db.commit()
        self._ids = None
        self._mat = None  # cached (N, dim) normalized matrix

    def _invalidate(self):
        self._ids = self._mat = None

    def upsert(self, doc_id, text, vec, meta=None):
        vec = np.asarray(vec, dtype=np.float32).ravel()
        self.db.execute(
            "INSERT INTO docs (id, text, meta, vec) VALUES (?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET text=excluded.text, meta=excluded.meta, vec=excluded.vec",
            (doc_id, text, json.dumps(meta or {}), vec.tobytes()),
        )
        self.db.commit()
        self._invalidate()

    def delete(self, doc_id):
        self.db.execute("DELETE FROM docs WHERE id=?", (doc_id,))
        self.db.commit()
        self._invalidate()

    def _load(self):
        if self._mat is not None:
            return
        rows = self.db.execute("SELECT id, vec FROM docs").fetchall()
        self._ids = [r[0] for r in rows]
        if rows:
            self._mat = np.vstack([np.frombuffer(r[1], dtype=np.float32) for r in rows])
        else:
            self._mat = np.zeros((0, EMBEDDING_DIM), dtype=np.float32)

    def search(self, qvec, k=5):
        """Return [(id, score, text, meta)] for the top-k by cosine similarity.
        Vectors are assumed L2-normalized (pact_embed_pure normalizes), so cosine
        == dot product."""
        self._load()
        if len(self._ids) == 0:
            return []
        q = np.asarray(qvec, dtype=np.float32).ravel()
        sims = self._mat @ q
        k = min(k, len(self._ids))
        top = np.argpartition(-sims, k - 1)[:k]
        top = top[np.argsort(-sims[top])]
        out = []
        for i in top:
            doc_id = self._ids[i]
            row = self.db.execute("SELECT text, meta FROM docs WHERE id=?", (doc_id,)).fetchone()
            out.append((doc_id, float(sims[i]), row[0], json.loads(row[1])))
        return out

    def count(self):
        return self.db.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
