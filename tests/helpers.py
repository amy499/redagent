"""Test helpers: fake LLM client and fake embedding model."""
import types

import numpy as np

EMBED_DIM = 384


# ── Fake LLM ──────────────────────────────────────────────────────────────────
class FakeLLM:
    """Stands in for groq.Groq(). Set .reply (str) before code under test calls it."""

    def __init__(self):
        self.reply = None
        self.calls = []
        self.chat = types.SimpleNamespace(completions=self)

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.reply is None:
            raise AssertionError("Unexpected LLM call in test")
        msg = types.SimpleNamespace(content=self.reply)
        return types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)])

    @property
    def last_user_message(self):
        return self.calls[-1]["messages"][-1]["content"]


# ── Fake embedding model ──────────────────────────────────────────────────────
def unit(*weights):
    """384-dim unit vector from leading weights, e.g. unit(0.8, 0.6) = 0.8*e0 + 0.6*e1."""
    v = np.zeros(EMBED_DIM, dtype=np.float32)
    v[: len(weights)] = weights
    return v / np.linalg.norm(v)


class FakeEmbedder:
    """Mimics SentenceTransformer.encode with a fixed text → vector table.
    Unknown texts map to `default`, so results never depend on hash() or randomness."""

    def __init__(self, table=None, default=None):
        self.table = dict(table or {})
        self.default = unit(0, 0, 0, 1) if default is None else default

    def encode(self, texts, normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False):
        return np.stack([self.table.get(t, self.default) for t in texts]).astype(np.float32)
