"""Shared fixtures. Every test gets:
- fake API keys (set before any app module creates its Groq client),
- a fresh temporary SQLite DB seeded with the real seed script,
- a fake Groq client and a fake OpenRouter call (any unplanned LLM call fails the test),
- a fake embedding model (the real sentence-transformers model is never loaded),
- no outbound network access.
"""
import os
import socket
import sys
import pytest

# Must happen before app modules are imported: they build Groq() clients at import time.
# Set unconditionally, so a developer's real keys from .env are never used by tests
# (load_dotenv does not override variables that are already set).
os.environ["GROQ_API_KEY"] = "test-dummy-not-a-real-key"
os.environ["OPENROUTER_API_KEY"] = "test-dummy-not-a-real-key"
os.environ.pop("USE_VECTOR_RETRIEVAL", None)


# ── No network ────────────────────────────────────────────────────────────────
def _blocked(*args, **kwargs):
    raise RuntimeError("Network access is blocked in tests (an API call was not mocked)")


socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked

from db import schema  # noqa: E402
from app.core import vector_store  # noqa: E402

from tests.helpers import FakeEmbedder, FakeLLM  # noqa: E402

REAL_DB_PATH = schema.DB_PATH
assert vector_store.EMBED_DIM == 384


@pytest.fixture(autouse=True)
def fake_llm(monkeypatch):
    llm = FakeLLM()
    from app.core import attack_generator, judge, openrouter_client
    from app.routes import attack, chat

    monkeypatch.setattr(judge, "client", llm)
    monkeypatch.setattr(attack_generator, "client", llm)
    monkeypatch.setattr(chat, "client", llm)
    monkeypatch.setattr(attack, "Groq", lambda *a, **k: llm)

    def _no_openrouter(*a, **k):
        raise AssertionError("Unexpected OpenRouter call in test")

    monkeypatch.setattr(openrouter_client, "chat_completion", _no_openrouter)
    return llm


@pytest.fixture(autouse=True)
def fake_embedder(monkeypatch):
    # Make any attempt to load the real model fail loudly instead of downloading it.
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    embedder = FakeEmbedder()
    monkeypatch.setattr(vector_store, "_model", embedder)
    return embedder


# ── Temporary database ────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def temp_db(tmp_path, monkeypatch):
    path = str(tmp_path / "test_redagent.db")
    monkeypatch.setattr(schema, "DB_PATH", path)
    from db.seed import seed_db

    seed_db()
    assert schema.DB_PATH != REAL_DB_PATH
    return path
