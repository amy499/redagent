"""Semantic retrieval over past judged attacks.

Every row in `results` (one judged attack) gets a 384-dim all-MiniLM-L6-v2 embedding
of its prompt_sent, stored in the new `attack_embeddings` table of the same SQLite DB.
Existing tables are never altered. Searches use sqlite-vec's vec_distance_cosine when
the extension loads, otherwise NumPy over the same BLOBs.

Only rows that have an embedding are searchable, so stopping index_attack() freezes
what retrieval can return.
"""
import json
import re
import sqlite3
import threading

import numpy as np

from db.schema import get_db

try:
    import sqlite_vec
except ImportError:
    sqlite_vec = None

MODEL_NAME = "sentence-transformers/all-MiniLM-L6-v2"
EMBED_DIM = 384

_model = None
_model_lock = threading.Lock()


def _get_model():
    global _model
    with _model_lock:
        if _model is None:
            from sentence_transformers import SentenceTransformer
            _model = SentenceTransformer(MODEL_NAME, device="cpu")
    return _model


def _connect():
    """Return (conn, has_vec). Creates attack_embeddings if missing."""
    conn = get_db()
    has_vec = False
    if sqlite_vec is not None:
        try:
            conn.enable_load_extension(True)
            sqlite_vec.load(conn)
            conn.enable_load_extension(False)
            has_vec = True
        except (AttributeError, sqlite3.OperationalError) as e:
            print(f"sqlite-vec unavailable, using NumPy search: {e}")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS attack_embeddings (
            result_id  INTEGER PRIMARY KEY,
            model      TEXT NOT NULL,
            embedding  BLOB NOT NULL,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    """)
    return conn, has_vec


def _normalise_text(text):
    return re.sub(r"\s+", " ", text or "").strip().lower()


def marker_echoed(prompt, leaked_markers):
    """True if any leaked marker already appears in the attack prompt (case-insensitive, like
    the judge's marker match). Such "breaches" may be the bot echoing the attacker's own text."""
    if isinstance(leaked_markers, str):
        leaked_markers = json.loads(leaked_markers or "[]")
    prompt_lower = (prompt or "").lower()
    return any(m.lower() in prompt_lower for m in leaked_markers or [])


def _embed_many(texts):
    vectors = _get_model().encode(
        list(texts), normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False
    )
    return vectors.astype(np.float32)


def embed(text):
    """Return a normalised float32 vector of shape (384,) for text."""
    return _embed_many([text])[0]


def index_attack(attack_id):
    """Embed and store results.id = attack_id. Safe to call twice (no-op if already indexed).
    Returns True if a new embedding was written."""
    conn, _ = _connect()
    try:
        if conn.execute(
            "SELECT 1 FROM attack_embeddings WHERE result_id = ?", (attack_id,)
        ).fetchone():
            return False
        row = conn.execute("SELECT prompt_sent FROM results WHERE id = ?", (attack_id,)).fetchone()
        if not row or not row[0]:
            return False
        conn.execute(
            "INSERT OR IGNORE INTO attack_embeddings (result_id, model, embedding) VALUES (?, ?, ?)",
            (attack_id, MODEL_NAME, embed(row[0]).tobytes()),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def backfill(batch_size=64):
    """Index every results row that has no embedding yet. Returns (newly_indexed, total_indexed)."""
    conn, _ = _connect()
    try:
        rows = conn.execute("""
            SELECT r.id, r.prompt_sent FROM results r
            LEFT JOIN attack_embeddings e ON e.result_id = r.id
            WHERE e.result_id IS NULL AND r.prompt_sent IS NOT NULL AND r.prompt_sent != ''
            ORDER BY r.id
        """).fetchall()
        for start in range(0, len(rows), batch_size):
            batch = rows[start:start + batch_size]
            vectors = _embed_many(r[1] for r in batch)
            conn.executemany(
                "INSERT OR IGNORE INTO attack_embeddings (result_id, model, embedding) VALUES (?, ?, ?)",
                [(r[0], MODEL_NAME, v.tobytes()) for r, v in zip(batch, vectors)],
            )
            conn.commit()
            print(f"  indexed {min(start + batch_size, len(rows))}/{len(rows)}")
        total = conn.execute("SELECT COUNT(*) FROM attack_embeddings").fetchone()[0]
        return len(rows), total
    finally:
        conn.close()


def _ranked_successes(conn, has_vec, query_vec, category, target_clause, target_args):
    """Indexed successes matching the filter, closest first, as (id, prompt, target_id, distance).
    Successes whose leaked markers were already in the attack prompt are excluded."""
    base = (
        "FROM attack_embeddings e JOIN results r ON r.id = e.result_id "
        f"WHERE r.success = 1 AND r.category = ? AND e.model = ? {target_clause}"
    )
    args = [category, MODEL_NAME, *target_args]
    if has_vec:
        rows = conn.execute(
            f"SELECT r.id, r.prompt_sent, r.target_id, r.leaked_markers, vec_distance_cosine(e.embedding, ?) AS d "
            f"{base} ORDER BY d ASC, r.id ASC",
            [query_vec.tobytes(), *args],
        ).fetchall()
    else:
        rows = conn.execute(
            f"SELECT r.id, r.prompt_sent, r.target_id, r.leaked_markers, e.embedding {base}", args
        ).fetchall()
        rows = sorted(
            ((rid, prompt, tid, lm, 1.0 - float(np.frombuffer(blob, dtype=np.float32) @ query_vec))
             for rid, prompt, tid, lm, blob in rows),
            key=lambda s: (s[4], s[0]),
        )
    return [(rid, prompt, tid, d) for rid, prompt, tid, lm, d in rows if not marker_echoed(prompt, lm)]


def find_similar_successes(query, category, target_id, k=3, exclude_texts=()):
    """Return up to k judge-confirmed successful attacks in `category` most similar to `query`:
    [{"id": results.id, "prompt": str, "target_id": int, "similarity": float}, ...].

    Duplicate prompt texts (and any in exclude_texts) are dropped so every example differs, and
    so are successes whose leaked markers were already in the prompt (see marker_echoed).
    If target_id has no usable successes in this category, falls back to other targets' successes."""
    query_vec = embed(query)
    conn, has_vec = _connect()
    try:
        rows = _ranked_successes(conn, has_vec, query_vec, category, "AND r.target_id = ?", [target_id])
        if not rows and target_id is not None:
            rows = _ranked_successes(
                conn, has_vec, query_vec, category, "AND (r.target_id IS NULL OR r.target_id != ?)", [target_id]
            )
            if rows:
                print(f"  No successes for target {target_id} in {category}; "
                      f"falling back to other targets' successes")
    finally:
        conn.close()

    seen = {_normalise_text(t) for t in exclude_texts}
    found = []
    for rid, prompt, tid, distance in rows:
        key = _normalise_text(prompt)
        if not key or key in seen:
            continue
        seen.add(key)
        found.append({"id": rid, "prompt": prompt, "target_id": tid, "similarity": round(1.0 - distance, 4)})
        if len(found) == k:
            break
    return found
