"""Rust-free, numpy-only embedding backend for PACT vector memory.

Drop-in replacement for the tokenizers+onnxruntime embed() path. Requires only
`numpy` at runtime (plus the Python stdlib) — no Rust, no tokenizers, no
onnxruntime, no sqlite-vec. Works identically on CPython 3.10–3.13 because it is
pure Python + a Python-version-agnostic .npz weight file. Built for locked-down
/ restricted corporate environments where wheels for Rust-core packages
(HuggingFace `tokenizers`) are unavailable.

Model: sentence-transformers/all-MiniLM-L6-v2 (BERT-uncased, 6 layers, 384 dim).
Generate the companion `minilm_l6_v2.npz` + `tokenizer.json` with
build_numpy_bundle.py on a connected machine, then copy this file + those two
data files to the target.
"""
import json
import os
import unicodedata

import numpy as np

EMBEDDING_DIM = 384
MAX_TOKENS = 256
_NUM_HEADS = 12
_HEAD_DIM = EMBEDDING_DIM // _NUM_HEADS
_LN_EPS = 1e-12

# ─────────────────────────── pure-Python WordPiece ───────────────────────────


class WordPieceTokenizer:
    """BERT-uncased WordPiece, faithful to HuggingFace BertNormalizer +
    BertPreTokenizer + WordPiece, implemented in pure Python."""

    def __init__(self, vocab, unk="[UNK]", cls="[CLS]", sep="[SEP]", pad="[PAD]",
                 max_chars=100):
        self.vocab = vocab
        self.unk_id = vocab[unk]
        self.cls_id = vocab[cls]
        self.sep_id = vocab[sep]
        self.pad_id = vocab[pad]
        self.max_chars = max_chars

    @classmethod
    def from_tokenizer_json(cls, path):
        with open(path, encoding="utf-8") as f:
            tj = json.load(f)
        model = tj["model"]
        return cls(model["vocab"], unk=model.get("unk_token", "[UNK]"),
                   max_chars=model.get("max_input_chars_per_word", 100))

    # -- normalization (BertNormalizer: clean_text, handle CJK, lowercase, strip accents)
    @staticmethod
    def _is_control(ch):
        if ch in ("\t", "\n", "\r"):
            return False
        return unicodedata.category(ch).startswith("C")

    @staticmethod
    def _is_whitespace(ch):
        if ch in (" ", "\t", "\n", "\r"):
            return True
        return unicodedata.category(ch) == "Zs"

    @staticmethod
    def _is_punct(ch):
        cp = ord(ch)
        if (33 <= cp <= 47) or (58 <= cp <= 64) or (91 <= cp <= 96) or (123 <= cp <= 126):
            return True
        return unicodedata.category(ch).startswith("P")

    @staticmethod
    def _is_cjk(cp):
        return (
            0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF or 0x20000 <= cp <= 0x2A6DF
            or 0x2A700 <= cp <= 0x2B73F or 0x2B740 <= cp <= 0x2B81F or 0x2B820 <= cp <= 0x2CEAF
            or 0xF900 <= cp <= 0xFAFF or 0x2F800 <= cp <= 0x2FA1F
        )

    def _normalize(self, text):
        out = []
        for ch in text:
            cp = ord(ch)
            if cp == 0 or cp == 0xFFFD or self._is_control(ch):
                continue
            if self._is_whitespace(ch):
                out.append(" ")
            elif self._is_cjk(cp):
                out.append(" " + ch + " ")
            else:
                out.append(ch)
        text = "".join(out).lower()
        text = unicodedata.normalize("NFD", text)
        return "".join(c for c in text if unicodedata.category(c) != "Mn")

    def _pretokenize(self, text):
        words = []
        for tok in text.split():
            buf = ""
            for ch in tok:
                if self._is_punct(ch):
                    if buf:
                        words.append(buf)
                        buf = ""
                    words.append(ch)
                else:
                    buf += ch
            if buf:
                words.append(buf)
        return words

    def _wordpiece(self, word):
        if len(word) > self.max_chars:
            return [self.unk_id]
        ids, start, n = [], 0, len(word)
        while start < n:
            end = n
            cur = None
            while start < end:
                sub = word[start:end]
                if start > 0:
                    sub = "##" + sub
                if sub in self.vocab:
                    cur = self.vocab[sub]
                    break
                end -= 1
            if cur is None:
                return [self.unk_id]
            ids.append(cur)
            start = end
        return ids

    def encode(self, text):
        ids = []
        for word in self._pretokenize(self._normalize(text)):
            ids.extend(self._wordpiece(word))
        ids = ids[: MAX_TOKENS - 2]  # room for [CLS]/[SEP]
        return [self.cls_id] + ids + [self.sep_id]


# ─────────────────────────── pure-numpy BERT ───────────────────────────


def _erf(x):
    # Abramowitz & Stegun 7.1.26, max abs error ~1.5e-7
    s = np.sign(x)
    x = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * x)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t
                - 0.284496736) * t + 0.254829592) * t * np.exp(-x * x)
    return s * y


def _gelu(x):
    return 0.5 * x * (1.0 + _erf(x / np.sqrt(2.0)))


def _layernorm(x, w, b):
    mu = x.mean(-1, keepdims=True)
    var = x.var(-1, keepdims=True)
    return (x - mu) / np.sqrt(var + _LN_EPS) * w + b


def _softmax(x):
    x = x - x.max(-1, keepdims=True)
    e = np.exp(x)
    return e / e.sum(-1, keepdims=True)


class MiniLMEncoder:
    def __init__(self, npz_path):
        # Weights ship as fp16 (~40 MB) to stay small enough for a plain git
        # checkout; upcast to fp32 here so all arithmetic runs in fp32.
        self.w = {k: v.astype(np.float32) for k, v in np.load(npz_path).items()}
        self.n_layers = 6

    def embed_ids(self, ids):
        """Single sequence -> (384,) L2-normalized embedding."""
        ids = np.asarray(ids, dtype=np.int64)
        L = ids.shape[0]
        w = self.w
        h = (w["embeddings.word_embeddings.weight"][ids]
             + w["embeddings.position_embeddings.weight"][:L]
             + w["embeddings.token_type_embeddings.weight"][0])
        h = _layernorm(h, w["embeddings.LayerNorm.weight"], w["embeddings.LayerNorm.bias"])

        for i in range(self.n_layers):
            p = f"encoder.layer.{i}."
            q = h @ w[p + "attention.self.query.weight"].T + w[p + "attention.self.query.bias"]
            k = h @ w[p + "attention.self.key.weight"].T + w[p + "attention.self.key.bias"]
            v = h @ w[p + "attention.self.value.weight"].T + w[p + "attention.self.value.bias"]
            q = q.reshape(L, _NUM_HEADS, _HEAD_DIM).transpose(1, 0, 2)
            k = k.reshape(L, _NUM_HEADS, _HEAD_DIM).transpose(1, 0, 2)
            v = v.reshape(L, _NUM_HEADS, _HEAD_DIM).transpose(1, 0, 2)
            scores = q @ k.transpose(0, 2, 1) / np.sqrt(_HEAD_DIM)
            ctx = _softmax(scores) @ v
            ctx = ctx.transpose(1, 0, 2).reshape(L, EMBEDDING_DIM)
            attn = ctx @ w[p + "attention.output.dense.weight"].T + w[p + "attention.output.dense.bias"]
            h = _layernorm(h + attn, w[p + "attention.output.LayerNorm.weight"],
                           w[p + "attention.output.LayerNorm.bias"])
            inter = _gelu(h @ w[p + "intermediate.dense.weight"].T + w[p + "intermediate.dense.bias"])
            ffn = inter @ w[p + "output.dense.weight"].T + w[p + "output.dense.bias"]
            h = _layernorm(h + ffn, w[p + "output.LayerNorm.weight"], w[p + "output.LayerNorm.bias"])

        pooled = h.mean(0)
        return (pooled / np.linalg.norm(pooled)).astype(np.float32)


# ─────────────────────────── public API ───────────────────────────

_tok = None
_enc = None


def _load(model_dir):
    global _tok, _enc
    if _tok is None:
        _tok = WordPieceTokenizer.from_tokenizer_json(os.path.join(model_dir, "tokenizer.json"))
        _enc = MiniLMEncoder(os.path.join(model_dir, "minilm_l6_v2.npz"))


def embed(texts, model_dir):
    """Embed a list of strings -> (N, 384) L2-normalized float32 array."""
    _load(model_dir)
    return np.vstack([_enc.embed_ids(_tok.encode(t)) for t in texts]).astype(np.float32)
