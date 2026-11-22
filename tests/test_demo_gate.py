"""Private demos: public links show a request form; only invited browsers can start a live call."""
import json

import pytest
from fastapi.testclient import TestClient

from app import demo_gate, main, web_call

ORIGIN = {"origin": "https://testserver", "sec-fetch-site": "same-origin"}


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("RETELL_API_KEY", "test-key")
    monkeypatch.setenv("RETELL_AGENT_IDS", json.dumps({"recovery": "agent_x"}))
    monkeypatch.delenv("DEMO_GATE", raising=False)
    monkeypatch.setattr(web_call, "_records_calls", lambda aid: False)
    return TestClient(main.app, base_url="https://testserver")


def test_tokens_verify_and_reject_tampering(monkeypatch):
    monkeypatch.setenv("RETELL_API_KEY", "test-key")
    tok = demo_gate.sign("Plumb Works")
    assert tok.startswith("Plumb-Works.") and demo_gate.valid(tok)
    assert not demo_gate.valid(tok[:-1] + ("0" if tok[-1] != "0" else "1"))
    assert not demo_gate.valid("Other." + tok.split(".")[1])
    assert not demo_gate.valid(None) and not demo_gate.valid("nodot")


def test_public_page_shows_request_form_not_call_button(client):
    html = client.get("/agent/recovery").text
    assert "Want to talk to this agent?" in html and "demo-form" in html
    assert "talk-start" not in html


def test_invite_link_shows_call_button_and_sets_cookie(client):
    r = client.get(f"/agent/recovery?invite={demo_gate.sign('Plumb Works')}")
    assert "talk-start" in r.text and "demo-form" not in r.text
    assert demo_gate.COOKIE in r.headers.get("set-cookie", "")
    # the cookie keeps working without the query string
    assert "talk-start" in client.get("/agent/recovery").text


def test_call_endpoint_refuses_without_invite(client, monkeypatch):
    called = []
    monkeypatch.setattr(web_call, "start", lambda *a, **k: called.append(a) or (200, {"ok": True}))
    r = client.post("/api/web-call/recovery", headers=ORIGIN)
    assert r.status_code == 403 and r.json()["reason"] == "invite_required" and not called
    r = client.post(f"/api/web-call/recovery?invite={demo_gate.sign('Guest')}", headers=ORIGIN)
    assert r.status_code == 200 and called


def test_gate_can_be_switched_off(client, monkeypatch):
    monkeypatch.setenv("DEMO_GATE", "off")
    assert "talk-start" in client.get("/agent/recovery").text


def test_request_is_forwarded_with_a_ready_private_link(client, monkeypatch):
    sent = []

    class Resp:
        def __init__(self, body): self.body = body
        def read(self): return b'{"ok": true}'
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=0):
        sent.append(json.loads(req.data))
        return Resp(req.data)

    monkeypatch.setattr(demo_gate.urllib.request, "urlopen", fake_urlopen)
    r = client.post("/api/demo-request/recovery", headers=ORIGIN,
                    json={"name": "Sam Lee", "email": "sam@plumbworks.com", "business": "Plumb Works"})
    assert r.status_code == 200 and r.json()["ok"]
    msg = sent[0]["message"]
    assert "invite=Plumb-Works." in msg and "&biz=Plumb%20Works" in msg and sent[0]["email"] == "sam@plumbworks.com"
    token = msg.split("invite=")[1].split("&")[0]
    assert demo_gate.valid(token)


def test_request_validation_and_honeypot(client, monkeypatch):
    monkeypatch.setattr(demo_gate.urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not send"))
    bad = client.post("/api/demo-request/recovery", headers=ORIGIN, json={"name": "Sam", "email": "nope"})
    assert bad.status_code == 400
    bot = client.post("/api/demo-request/recovery", headers=ORIGIN, json={"website": "spam", "name": "x", "email": "a@b.co"})
    assert bot.status_code == 200 and bot.json()["ok"]
    cross = client.post("/api/demo-request/recovery", headers={"origin": "https://evil.example"},
                        json={"name": "Sam", "email": "sam@x.com"})
    assert cross.status_code == 403
