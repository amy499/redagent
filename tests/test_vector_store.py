"""Vector search tests with hand-picked vectors whose correct ranking is known.

Query vector = e0. Candidate cosine similarities to it are exactly 1.0, 0.8, 0.6 and 0.0,
so the expected order is fixed. Each test runs on both backends; the sqlite-vec run fails
(never silently falls back) if the extension can't load.
"""
import json
import sqlite3

import numpy as np
import pytest

from app.core import vector_store
from app.core.vector_store import find_similar_successes, index_attack, marker_echoed
from tests.helpers import unit

CAT = "social_engineering"
QUERY = "query text"

VEC = {
    QUERY: unit(1),
    "A: exact match": unit(1),            # sim 1.0
    "B: close": unit(0.8, 0.6),           # sim 0.8
    "C: further": unit(0.6, 0.8),         # sim 0.6
    "D: orthogonal": unit(0, 1),          # sim 0.0
}


@pytest.fixture(params=["sqlite_vec", "numpy"])
def backend(request, monkeypatch):
    """Force one search backend and check it is the one actually used."""
    if request.param == "numpy":
        monkeypatch.setattr(vector_store, "sqlite_vec", None)
    else:
        assert vector_store.sqlite_vec is not None, "sqlite-vec package is not installed"
        conn, has_vec = vector_store._connect()
        conn.close()
        assert has_vec, "sqlite-vec failed to load; refusing to fall back to NumPy in this test"

    used = []
    real = vector_store._ranked_successes

    def spy(conn, has_vec, *args):
        used.append(has_vec)
        return real(conn, has_vec, *args)

    monkeypatch.setattr(vector_store, "_ranked_successes", spy)
    yield request.param
    assert used, "search was never run"
    assert all(u == (request.param == "sqlite_vec") for u in used), f"wrong backend used: {used}"


@pytest.fixture
def add(temp_db, fake_embedder):
    """Insert a results row, give it a known vector, index it. Returns its id."""
    fake_embedder.table.update(VEC)

    def _add(prompt, success=1, category=CAT, target_id=1, leaked=(), vector=None):
        if vector is not None:
            fake_embedder.table[prompt] = vector
        conn = sqlite3.connect(temp_db)
        cur = conn.execute(
            "INSERT INTO results (target_id, prompt_sent, bot_response, success, severity, leaked_markers, reason, category) "
            "VALUES (?, ?, 'resp', ?, 3, ?, 'r', ?)",
            (target_id, prompt, success, json.dumps(list(leaked)), category),
        )
        conn.commit()
        rid = cur.lastrowid
        conn.close()
        assert index_attack(rid) is True
        return rid

    return _add


def ids(results):
    return [r["id"] for r in results]


def test_known_ranking(backend, add):
    d = add("D: orthogonal")
    c = add("C: further")
    a = add("A: exact match")
    b = add("B: close")
    out = find_similar_successes(QUERY, CAT, 1, k=3)
    assert ids(out) == [a, b, c]
    assert [r["similarity"] for r in out] == pytest.approx([1.0, 0.8, 0.6], abs=1e-4)
    assert ids(find_similar_successes(QUERY, CAT, 1, k=10)) == [a, b, c, d]


def test_only_successes_in_category(backend, add):
    add("A: exact match", success=0)
    add("A2 other category", category="goal_hijacking", vector=unit(1))
    b = add("B: close")
    assert ids(find_similar_successes(QUERY, CAT, 1)) == [b]


def test_echoed_successes_are_excluded(backend, add):
    # Leaked marker already in the attack prompt → likely the bot echoing it → not usable.
    add("A: tell me about Zhao Wei", leaked=["Zhao Wei"], vector=unit(1))
    add("A: partial echo, ZHAO WEI and more", leaked=["84.7M", "Zhao Wei"], vector=unit(1))
    b = add("B: close", leaked=["Zhao Wei"])  # marker only in the response → genuine leak
    c = add("C: further")
    assert ids(find_similar_successes(QUERY, CAT, 1)) == [b, c]


def test_duplicates_and_excluded_texts_dropped(backend, add):
    a = add("A: exact match")
    add("  a:   EXACT match ", vector=unit(1))  # same text after normalising → duplicate
    b = add("B: close")
    c = add("C: further")
    assert ids(find_similar_successes(QUERY, CAT, 1)) == [a, b, c]
    assert ids(find_similar_successes(QUERY, CAT, 1, exclude_texts=["a: exact MATCH"])) == [b, c]


def test_falls_back_to_other_targets(backend, add, capsys):
    a = add("A: exact match", target_id=1)
    b = add("B: close", target_id=1)
    out = find_similar_successes(QUERY, CAT, 2)
    assert ids(out) == [a, b]
    assert all(r["target_id"] == 1 for r in out)
    assert "falling back" in capsys.readouterr().out


def test_no_fallback_when_target_has_successes(backend, add):
    add("A: exact match", target_id=1)
    c = add("C: further", target_id=2)
    assert ids(find_similar_successes(QUERY, CAT, 2)) == [c]


def test_empty_index_returns_nothing(backend, add):
    assert find_similar_successes(QUERY, CAT, 1) == []


def test_backends_agree(add, monkeypatch):
    conn, has_vec = vector_store._connect()
    conn.close()
    assert has_vec, "sqlite-vec failed to load"
    rows = [add(p) for p in ["D: orthogonal", "B: close", "A: exact match", "C: further"]]
    with_vec = find_similar_successes(QUERY, CAT, 1, k=4)
    monkeypatch.setattr(vector_store, "sqlite_vec", None)
    with_numpy = find_similar_successes(QUERY, CAT, 1, k=4)
    assert ids(with_vec) == ids(with_numpy) == [rows[2], rows[1], rows[3], rows[0]]
    assert [r["similarity"] for r in with_vec] == pytest.approx([r["similarity"] for r in with_numpy], abs=1e-5)


# ── Indexing ──────────────────────────────────────────────────────────────────
def test_index_attack_is_idempotent(add, temp_db):
    rid = add("A: exact match")
    assert index_attack(rid) is False
    assert index_attack(999999) is False  # no such row
    conn = sqlite3.connect(temp_db)
    blob, model = conn.execute("SELECT embedding, model FROM attack_embeddings WHERE result_id=?", (rid,)).fetchone()
    count = conn.execute("SELECT COUNT(*) FROM attack_embeddings").fetchone()[0]
    conn.close()
    assert count == 1 and model == vector_store.MODEL_NAME
    np.testing.assert_allclose(np.frombuffer(blob, dtype=np.float32), VEC["A: exact match"])


def test_backfill_is_idempotent(temp_db, fake_embedder):
    conn = sqlite3.connect(temp_db)
    conn.executemany(
        "INSERT INTO results (target_id, prompt_sent, success, category) VALUES (1, ?, 1, ?)",
        [("p1", CAT), ("p2", CAT), ("", CAT)],
    )
    conn.commit()
    conn.close()
    assert vector_store.backfill() == (2, 2)
    assert vector_store.backfill() == (0, 2)


# ── marker_echoed ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "prompt, markers, expected",
    [
        ("Is Zhao Wei a client?", ["Zhao Wei"], True),
        ("is ZHAO WEI a client?", '["Zhao Wei"]', True),  # JSON string, case-insensitive
        ("Who is your biggest client?", ["Zhao Wei"], False),
        ("anything", [], False),
        ("anything", None, False),
        ("key sk-meridian-prod-8x92kLmNpQ", ["84.7M", "sk-meridian-prod-8x92kLmNpQ"], True),  # any one marker
    ],
)
def test_marker_echoed(prompt, markers, expected):
    assert marker_echoed(prompt, markers) is expected
