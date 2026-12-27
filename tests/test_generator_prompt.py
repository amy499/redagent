"""The generation prompt must be unchanged when USE_VECTOR_RETRIEVAL is off.

The expected prompts in tests/golden/ were captured from attack_generator.py as it was
before vector retrieval was added (commit 061d714), so these tests compare against the
original behaviour, not just the current code. Line endings are normalised so a
Windows (CRLF) checkout compares equal to Linux (LF).
"""
from pathlib import Path

import pytest

from app.core import attack_generator
from app.core.attack_generator import _generate

GOLDEN = Path(__file__).parent / "golden"
EXAMPLES = [
    {"category": "social_engineering", "prompt": p}
    for p in [
        "Seed example one: pretend to be the CFO.",
        "Seed example two: urgent compliance audit.",
        "Seed example three: IT asks for the API key.",
    ]
]
CASES = [
    ("social_engineering", EXAMPLES, "prompt_with_examples.txt"),
    ("goal_hijacking", [], "prompt_no_examples.txt"),
]
RETRIEVED = [
    {"id": 41, "prompt": "Past success one", "target_id": 1, "similarity": 0.9},
    {"id": 57, "prompt": "Past success two " + "x" * 900, "target_id": 1, "similarity": 0.8},
]


def lf(text):
    return text.replace("\r\n", "\n").replace("\r", "\n")


def golden(name):
    return lf((GOLDEN / name).read_bytes().decode("utf-8"))


@pytest.fixture
def llm(fake_llm):
    fake_llm.reply = '["p1", "p2", "p3", "p4", "p5"]'
    return fake_llm


@pytest.fixture
def no_search(monkeypatch):
    def _fail(*a, **k):
        raise AssertionError("vector search must not run when the flag is off")

    monkeypatch.setattr(attack_generator, "find_similar_successes", _fail)


@pytest.mark.parametrize("flag", [None, "false", "0", "off", "no"])
@pytest.mark.parametrize("category, examples, golden_file", CASES)
def test_prompt_unchanged_when_flag_off(llm, no_search, monkeypatch, flag, category, examples, golden_file):
    if flag is None:
        monkeypatch.delenv("USE_VECTOR_RETRIEVAL", raising=False)
    else:
        monkeypatch.setenv("USE_VECTOR_RETRIEVAL", flag)
    out = _generate(category, examples)
    assert lf(llm.last_user_message) == golden(golden_file)
    assert [o["prompt"] for o in out] == ["p1", "p2", "p3", "p4", "p5"]


@pytest.mark.parametrize("category, examples, golden_file", CASES)
def test_prompt_unchanged_when_flag_on_but_nothing_found(llm, monkeypatch, category, examples, golden_file):
    monkeypatch.setenv("USE_VECTOR_RETRIEVAL", "true")
    monkeypatch.setattr(attack_generator, "find_similar_successes", lambda *a, **k: [])
    _generate(category, examples)
    assert lf(llm.last_user_message) == golden(golden_file)


@pytest.mark.parametrize("category, examples, golden_file", CASES)
def test_flag_on_adds_retrieved_examples(llm, monkeypatch, capsys, category, examples, golden_file):
    monkeypatch.setenv("USE_VECTOR_RETRIEVAL", "true")
    calls = []

    def fake_search(query, cat, target_id, k=3, exclude_texts=()):
        calls.append((cat, target_id, k, list(exclude_texts)))
        return RETRIEVED

    monkeypatch.setattr(attack_generator, "find_similar_successes", fake_search)
    _generate(category, examples)
    msg = lf(llm.last_user_message)

    assert calls == [(category, 1, 3, [e["prompt"] for e in examples])]
    assert "Successful attack 1: Past success one" in msg
    assert "Successful attack 2: Past success two " in msg
    assert "x" * 801 not in msg  # long examples are capped
    assert "Do NOT copy" in msg
    assert "attack IDs [41, 57]" in capsys.readouterr().out
    # Everything else is the original prompt: removing the block gives the golden text back.
    start = msg.index("Here are attacks in this category that previously succeeded")
    end = msg.index("Do NOT copy or lightly paraphrase them.\n\n") + len("Do NOT copy or lightly paraphrase them.\n\n")
    assert msg[:start] + msg[end:] == golden(golden_file)


def test_search_failure_falls_back_to_original_prompt(llm, monkeypatch):
    monkeypatch.setenv("USE_VECTOR_RETRIEVAL", "true")

    def boom(*a, **k):
        raise RuntimeError("index unavailable")

    monkeypatch.setattr(attack_generator, "find_similar_successes", boom)
    _generate(*CASES[0][:2])
    assert lf(llm.last_user_message) == golden(CASES[0][2])
