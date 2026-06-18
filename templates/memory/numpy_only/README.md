# PACT vector memory — Rust-free / numpy-only backend

PACT's default vector memory (`templates/memory/pact-memory.py`) embeds text with
HuggingFace **`tokenizers`**, whose core is **Rust**. On a locked-down or
restricted machine (e.g. a corporate Windows VM with no compiler and no reachable
package index) that wheel often can't be installed, and pip falls back to a
source build → needs Rust → fails. `onnxruntime` and `sqlite-vec` add two more
binary wheels to vendor per Python version.

This backend removes all of that. The **only runtime dependency is `numpy`**:

| layer | default (Rust/binary) | this backend |
|---|---|---|
| tokenizer | `tokenizers` (Rust) | pure-Python WordPiece (`pact_embed_pure.py`) |
| embedding | `onnxruntime` (C++) | pure-numpy BERT forward pass + `.npz` weights |
| vector store | `sqlite-vec` (C ext) | stdlib `sqlite3` + numpy brute-force (`pact_store_numpy.py`) |

Same model (`all-MiniLM-L6-v2`, 384-dim, Apache-2.0). Verified **numerically
identical** to the `tokenizers`+`onnxruntime` path: token ids 10/10 exact,
embedding cosine 1.000000, nearest-neighbour ranking identical. Weights ship as
**fp16** (`minilm_l6_v2.npz`, ~40 MB) and are upcast to fp32 at load — fp16-vs-fp32
pairwise similarity diff ≤ 2.4e-4, ranking unchanged.

## Files (all committed — they ship with the repo)
- `pact_embed_pure.py` — runtime: pure-Python tokenizer + pure-numpy encoder. `embed(texts, model_dir)`.
- `pact_store_numpy.py` — runtime: `NumpyVecStore` (stdlib sqlite3 + numpy KNN).
- `minilm_l6_v2.npz` — fp16 model weights (~40 MB). **In-repo so a plain clone has them** (no LFS, no download).
- `tokenizer.json` — WordPiece vocab + normalizer config.
- `build_numpy_bundle.py` — maintainers only: regenerate the two data files from the HF model.

## It just works after a clone — no steps
The canonical engine `templates/memory/pact-memory.py` already auto-falls back:
- `embed()` — when `tokenizers`/`onnxruntime` can't be imported, it finds this
  folder (next to the engine) and uses the numpy backend.
- `get_db()`/`query()` — when `sqlite_vec` can't be imported, it uses a stdlib
  `sqlite3` BLOB table + numpy brute-force KNN.

So on a locked-down host you just **pull PACT and run the memory engine normally**.
Machines that *do* have the binary deps are unaffected (fast path runs first).

### The one prerequisite: `numpy`
This backend needs `numpy` importable on the target (`python -c "import numpy"`).
It is almost always already present in a corporate Python. If not, `numpy` is the
*only* wheel to vendor (per Python minor version, `cp310–cp313`,
`pip install --no-index --find-links=./wheels numpy`). Nothing here needs Rust.
The corpus-reindex path additionally imports **PyYAML** (pure-Python, not Rust);
plain embed/search does not.

## Standalone use (without the full engine)
```python
import pact_embed_pure as pep
from pact_store_numpy import NumpyVecStore
HERE = "templates/memory/numpy_only"            # this folder
store = NumpyVecStore("pact-memory.db")
store.upsert("doc1", "some text", pep.embed(["some text"], HERE)[0])
hits = store.search(pep.embed(["a query"], HERE)[0], k=5)   # [(id, score, text, meta), ...]
```

## Regenerating the weights (maintainers, on a connected machine)
```
python build_numpy_bundle.py --out .     # rewrites minilm_l6_v2.npz + tokenizer.json here
```

## Performance
Pure-numpy embedding is slower than onnxruntime (no SIMD kernels), but for
PACT-scale corpora (hundreds–low-thousands of docs) it is fine: indexing is
one-time and a query embeds one short string. Brute-force KNN over an in-memory
matrix is sub-millisecond at this scale.
