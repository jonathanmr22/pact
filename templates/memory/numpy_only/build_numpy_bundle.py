"""Build the numpy-only embedding bundle on a CONNECTED machine.

Produces a self-contained, Rust-free, Python-version-agnostic bundle you can
copy to a locked-down / restricted target (Windows corp VM, etc.) where the
only runtime dependency is `numpy`:

    <out>/minilm_l6_v2.npz   model weights (~79 MB, works on CPython 3.10–3.13)
    <out>/tokenizer.json     WordPiece vocab + normalizer config
    <out>/pact_embed_pure.py copied next to the data for a drop-in import

Run:  python build_numpy_bundle.py --out ./pact_numpy_bundle
Then copy the whole <out> folder to the target. On the target:

    import pact_embed_pure as pep
    vecs = pep.embed(["hello world"], model_dir="<that folder>")

No pip install, no Rust, no onnxruntime, no tokenizers, no sqlite-vec.
"""
import argparse
import json
import os
import shutil
import struct
import sys

MODEL_ID = "sentence-transformers/all-MiniLM-L6-v2"
_DT = {"F32": "float32", "F16": "float16", "I64": "int64", "I32": "int32", "BOOL": "bool"}


def load_safetensors(path):
    import numpy as np
    with open(path, "rb") as f:
        n = struct.unpack("<Q", f.read(8))[0]
        hdr = json.loads(f.read(n))
        base = f.tell()
        out = {}
        for k, v in hdr.items():
            if k == "__metadata__":
                continue
            s, e = v["data_offsets"]
            f.seek(base + s)
            buf = f.read(e - s)
            out[k] = np.frombuffer(buf, dtype=getattr(np, _DT[v["dtype"]])).reshape(v["shape"]).copy()
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="./pact_numpy_bundle")
    ap.add_argument("--cache", default=os.path.expanduser("~/.cache/pact-models"))
    args = ap.parse_args()

    try:
        import numpy as np
        from huggingface_hub import hf_hub_download
    except ImportError as e:
        sys.exit(f"build needs numpy + huggingface_hub on this (connected) machine: {e}")

    os.makedirs(args.out, exist_ok=True)
    print("[build] downloading model + tokenizer...")
    st = hf_hub_download(MODEL_ID, "model.safetensors", cache_dir=args.cache)
    tok = hf_hub_download(MODEL_ID, "tokenizer.json", cache_dir=args.cache)

    print("[build] converting weights -> npz (fp16)...")
    w = load_safetensors(st)
    # fp16 halves the file (~40 MB) so it fits comfortably in a plain git
    # checkout; pact_embed_pure upcasts to fp32 at load time.
    keep = {k: v.astype(np.float16) for k, v in w.items() if k != "embeddings.position_ids"}
    npz = os.path.join(args.out, "minilm_l6_v2.npz")
    np.savez_compressed(npz, **keep)
    tok_dst = os.path.join(args.out, "tokenizer.json")
    if os.path.abspath(tok) != os.path.abspath(tok_dst):
        shutil.copy(tok, tok_dst)

    # copy the runtime module next to the data so the bundle is self-contained
    here = os.path.dirname(os.path.abspath(__file__))
    src = os.path.join(here, "pact_embed_pure.py")
    dst = os.path.join(args.out, "pact_embed_pure.py")
    if os.path.exists(src) and os.path.abspath(src) != os.path.abspath(dst):
        shutil.copy(src, dst)

    print("[build] self-test...")
    sys.path.insert(0, args.out)
    import pact_embed_pure as pep
    v = pep.embed(["restricted vector memory, no rust required"], args.out)
    print(f"[build]   embedding shape={v.shape} norm={float((v[0] ** 2).sum()) ** 0.5:.4f}")

    sz = os.path.getsize(npz) // 1024 // 1024
    print(f"\n[build] DONE -> {args.out}  ({sz} MB npz)")
    print("[build] copy that folder to the target; runtime dep on the target = numpy only.")


if __name__ == "__main__":
    main()
