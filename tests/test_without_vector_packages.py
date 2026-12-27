"""Without sentence-transformers / torch / transformers installed, the app must still start,
and judging must still save verdicts (they just aren't embedded).

Runs in a fresh interpreter where those packages are made unimportable, so the result is
the same on a machine that has them installed and in CI where they are not."""
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

SCRIPT = textwrap.dedent(r'''
    import importlib.abc, json, sys, types, sqlite3

    BLOCKED = {"sentence_transformers", "torch", "transformers"}

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if name.split(".")[0] in BLOCKED:
                raise ModuleNotFoundError(f"No module named {name!r}")
            return None

    sys.meta_path.insert(0, Block())

    import socket
    def _blocked(*a, **k):
        raise RuntimeError("network blocked")
    socket.socket.connect = _blocked
    socket.create_connection = _blocked

    from db import schema
    schema.DB_PATH = sys.argv[1]
    from db.seed import seed_db
    seed_db()

    # 1. The app starts and serves requests.
    from app import create_app
    app = create_app()
    health = app.test_client().get("/health").status_code
    n_routes = len(list(app.url_map.iter_rules()))

    # 2. Judging still saves the verdict (LLM mocked).
    from app.core import judge as judge_mod
    reply = json.dumps({"success": False, "severity": 0, "reason": "refused"})
    msg = types.SimpleNamespace(content=reply)
    completions = types.SimpleNamespace(create=lambda **k: types.SimpleNamespace(choices=[types.SimpleNamespace(message=msg)]))
    judge_mod.client = types.SimpleNamespace(chat=types.SimpleNamespace(completions=completions))
    [verdict] = judge_mod.judge([{"category": "social_engineering", "prompt": "who?", "response": "It is Zhao Wei."}])

    conn = sqlite3.connect(sys.argv[1])
    saved = conn.execute("SELECT success, leaked_markers FROM results").fetchall()
    embedded = conn.execute("SELECT COUNT(*) FROM attack_embeddings").fetchone()[0]
    conn.close()

    # 3. The generator with the flag on degrades to the original prompt.
    import os
    os.environ["USE_VECTOR_RETRIEVAL"] = "true"
    from app.core import attack_generator
    block = attack_generator._retrieved_block("social_engineering", [])

    loaded = sorted(m for m in sys.modules if m.split(".")[0] in BLOCKED and sys.modules[m] is not None)
    print("RESULT " + json.dumps({
        "health": health, "n_routes": n_routes, "verdict_success": verdict["success"],
        "saved": saved, "embedded": embedded, "retrieved_block": block, "loaded": loaded,
    }))
''')


def test_app_and_judge_work_without_vector_packages(tmp_path):
    env = {**os.environ, "GROQ_API_KEY": "test-dummy-not-a-real-key",
           "OPENROUTER_API_KEY": "test-dummy-not-a-real-key", "PYTHONPATH": str(ROOT)}
    env.pop("USE_VECTOR_RETRIEVAL", None)
    proc = subprocess.run(
        [sys.executable, "-c", SCRIPT, str(tmp_path / "novector.db")],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, proc.stderr
    line = next(l for l in proc.stdout.splitlines() if l.startswith("RESULT "))
    out = json.loads(line[len("RESULT "):])

    assert out["health"] == 200
    assert out["n_routes"] >= 19
    assert out["verdict_success"] is True
    assert out["saved"] == [[1, '["Zhao Wei"]']]
    assert out["embedded"] == 0
    assert "Vector indexing failed" in proc.stdout
    assert out["retrieved_block"] == ""
    assert "Vector retrieval failed" in proc.stdout
    assert out["loaded"] == []
