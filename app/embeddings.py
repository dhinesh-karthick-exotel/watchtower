"""Turns text into meaning vectors for knowledge search. Runs on the app server, no AI provider needed.

Model: BAAI/bge-small-en-v1.5 by default (EMBED_MODEL to change), downloaded once (~70 MB) into
EMBED_CACHE (default ~/.cache/csm-engine/models). If the model cannot load, search falls back to
keywords only, so knowledge search always works.
"""
import logging
import os
from collections import OrderedDict
from pathlib import Path

import numpy as np

# Hugging Face's newer download CDN is blocked on some networks; the classic path works everywhere.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

log = logging.getLogger(__name__)
MODEL = os.environ.get("EMBED_MODEL", "BAAI/bge-small-en-v1.5")
CACHE = os.environ.get("EMBED_CACHE", str(Path.home() / ".cache" / "csm-engine" / "models"))


class FastEmbedder:
    def __init__(self):
        self._model = None
        self.error = ""

    def _load(self):
        if self._model is None and not self.error:
            try:
                from fastembed import TextEmbedding
                self._model = TextEmbedding(MODEL, cache_dir=CACHE)
            except Exception as e:  # no network on first use, disk full...
                self.error = f"{type(e).__name__}: {e}"
                log.warning("Embedding model unavailable, using keyword search only: %s", self.error)
        return self._model

    @property
    def name(self) -> str:
        return MODEL

    def passages(self, texts: list[str]) -> list[np.ndarray] | None:
        m = self._load()
        return [np.asarray(v, dtype=np.float32) for v in m.passage_embed(texts)] if m else None

    def query(self, text: str) -> np.ndarray | None:
        m = self._load()
        return np.asarray(next(iter(m.query_embed([text]))), dtype=np.float32) if m else None


class QueryCache:
    """Agents often search the same thing again (each resume, each account): reuse the vector."""

    def __init__(self, size: int = 2000):
        self.size, self.items, self.hits = size, OrderedDict(), 0

    def get(self, embedder, text: str):
        key = (embedder.name, text.strip().lower())
        if key in self.items:
            self.items.move_to_end(key)
            self.hits += 1
            return self.items[key]
        v = embedder.query(text)
        if v is not None:
            self.items[key] = v
            if len(self.items) > self.size:
                self.items.popitem(last=False)
        return v


query_cache = QueryCache()


_embedder = FastEmbedder()


def get() -> FastEmbedder:
    return _embedder


def query(text: str):
    return query_cache.get(_embedder, text)


def use(embedder):
    """Swap the embedder (tests use a small fake so they need no download)."""
    global _embedder
    _embedder = embedder


def to_bytes(v: np.ndarray) -> bytes:
    v = v / (np.linalg.norm(v) or 1.0)
    return v.astype(np.float32).tobytes()


def from_bytes(b: bytes) -> np.ndarray:
    return np.frombuffer(b, dtype=np.float32)
