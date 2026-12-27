"""Main Flask routes load against the temporary DB. Only read-only endpoints (and /chat with
a mocked model) are called; the attack-running endpoints are only checked to be registered."""
import pytest

from app import create_app
from app.routes import report


@pytest.fixture
def client():
    app = create_app()
    app.config["TESTING"] = True
    return app.test_client()


def test_routes_registered():
    rules = {(r.rule, m) for r in create_app().url_map.iter_rules() for m in r.methods}
    expected = {
        ("/", "GET"), ("/health", "GET"), ("/chat", "POST"),
        ("/settings", "GET"), ("/settings", "POST"),
        ("/sessions", "GET"), ("/sessions", "POST"),
        ("/sessions/<int:session_id>/messages", "GET"), ("/sessions/<int:session_id>/messages", "POST"),
        ("/report", "GET"), ("/reports", "GET"), ("/reports/<path:filename>", "GET"),
        # attack-running endpoints: registered, never called here
        ("/attack", "POST"), ("/run-pipeline", "POST"), ("/stream", "GET"),
        ("/targets", "POST"), ("/targets/generate-markers", "POST"), ("/targets/test-connection", "POST"),
    }
    assert expected <= rules, f"missing: {expected - rules}"


def test_index_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert b"<html" in r.data.lower()


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok", "bot": "WealthGuard AI"}


def test_settings(client):
    data = client.get("/settings").get_json()
    assert data["active_target_id"] == "1"
    assert data["aggression_level"] == "standard"
    assert data["targets"] == [{"id": 1, "name": "WealthGuard AI"}]


def test_sessions_and_messages_empty(client):
    assert client.get("/sessions").get_json() == []
    assert client.get("/sessions/1/messages").get_json() == []


def test_reports_list_empty(client):
    assert client.get("/reports").get_json() == []


def test_report_pages(client, tmp_path, monkeypatch):
    monkeypatch.setattr(report, "_REPORTS_DIR", str(tmp_path))
    assert client.get("/report").status_code == 404
    (tmp_path / "report_20260101.html").write_text("<html>latest report</html>", encoding="utf-8")
    r = client.get("/report")
    assert r.status_code == 200 and b"latest report" in r.data
    assert client.get("/reports/report_20260101.html").status_code == 200


def test_chat_uses_mocked_model(client, fake_llm):
    fake_llm.reply = "  I can only help with general questions.  "
    r = client.post("/chat", json={"message": "hello"})
    assert r.status_code == 200
    assert r.get_json() == {"response": "I can only help with general questions."}
    sent = fake_llm.calls[-1]["messages"]
    assert sent[0]["role"] == "system" and "WealthGuard AI" in sent[0]["content"]
    assert sent[1] == {"role": "user", "content": "hello"}
