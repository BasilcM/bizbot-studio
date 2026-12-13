import hashlib
import hmac
import io
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SAMPLES = Path(__file__).resolve().parent.parent / "samples"
H = {"X-Admin-Token": "test-admin"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("BIZBOT_SECRET", "test-secret")
    monkeypatch.setenv("BIZBOT_ADMIN_TOKEN", "test-admin")
    monkeypatch.setenv("BIZBOT_PLATFORM_TOKEN", "test-platform")
    monkeypatch.setenv("BIZBOT_NO_AUTOAPP", "1")
    from bizbot.app import create_app
    c = TestClient(create_app(str(tmp_path)))
    files = [("files", (p.name, p.read_bytes())) for p in [SAMPLES / "faq.md", SAMPLES / "menu.csv"]]
    assert c.post("/api/documents", headers=H, files=files, data={"visibility": "public"}).status_code == 200
    c.post("/api/documents", headers=H, files=[("files", ("internal-notes.txt", (SAMPLES / "internal-notes.txt").read_bytes()))],
           data={"visibility": "internal"})
    return c


def test_admin_endpoints_need_token(client):
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"X-Admin-Token": "wrong"}).status_code == 401
    s = client.get("/api/status", headers=H).json()
    assert s["documents"] == 3 and s["chunks"] > 3


def test_answers_with_sources(client):
    r = client.post("/api/chat", headers=H, json={"question": "Is delivery free?"}).json()
    assert "800" in r["answer"] and r["sources"]


def test_table_rows_keep_headers(client):
    r = client.post("/api/chat", headers=H, json={"question": "price of Kerala plum cake"}).json()
    assert "650" in r["answer"]


def test_public_never_sees_internal(client):
    q = {"question": "What is the staff discount?"}
    pub = client.post("/api/public/chat", json=q).json()["answer"]
    staff = client.post("/api/chat", headers=H, json={**q, "audience": "internal"}).json()["answer"]
    assert "15%" not in pub and "15%" in staff


def test_unknown_question_is_admitted_and_reported(client):
    r = client.post("/api/public/chat", json={"question": "Do you sell bicycles?"}).json()
    assert "don't have" in r["answer"].lower()
    s = client.get("/api/admin/summary", headers=H).json()
    assert "Do you sell bicycles?" in s["unanswered"]


def test_rules_apply_without_retraining(client):
    client.post("/api/memory", headers=H, json={"text": "Always greet customers in Malayalam first."})
    assert len(client.get("/api/memory", headers=H).json()) == 1


def test_dataset_and_training_job(client):
    assert client.post("/api/dataset/generate", headers=H).json()["added"] >= 10
    client.post("/api/dataset/approve_all", headers=H)
    jid = client.post("/api/train", headers=H).json()["job_id"]
    for _ in range(40):
        job = client.get("/api/jobs", headers=H).json()[0]
        if job["status"] != "running":
            break
        time.sleep(0.3)
    assert job["id"] == jid and job["status"] == "succeeded"
    assert job["metrics"]["mode"] == "simulated" and job["metrics"]["eval"]["answer_found_rate"] > 0.5


def test_training_refuses_without_approved_examples(client):
    jid = client.post("/api/train", headers=H).json()["job_id"]
    time.sleep(0.5)
    job = client.get("/api/jobs", headers=H).json()[0]
    assert job["id"] == jid and job["status"] == "failed" and "approve" in job["detail"]


def test_feedback_and_promote_to_dataset(client):
    r = client.post("/api/public/chat", json={"question": "When are you open on Sunday?"}).json()
    assert client.post("/api/feedback", json={"message_id": r["message_id"], "rating": 1}).status_code == 200
    assert client.post(f"/api/feedback/{r['message_id']}/to_dataset", headers=H).status_code == 200
    rows = client.get("/api/dataset", headers=H).json()
    assert rows[0]["origin"] == "feedback" and rows[0]["approved"] == 1


def test_api_key_is_encrypted_and_never_returned(client, tmp_path):
    r = client.post("/api/connect", headers=H, json={"provider": "openai", "api_key": ""})
    assert r.status_code == 400
    client.post("/api/connect", headers=H, json={"provider": "offline"})
    assert "key" not in json.dumps(client.get("/api/status", headers=H).json()["provider"]).replace("key_hint", "")


def test_upload_rejects_unsupported(client):
    r = client.post("/api/documents", headers=H, files=[("files", ("x.exe", b"MZ"))]).json()
    assert r["errors"] and not r["added"]


def test_whatsapp_webhook(client, monkeypatch):
    client.post("/api/channels/whatsapp", headers=H, json={
        "verify_token": "verify-me-123", "access_token": "EAAG-test-token", "phone_number_id": "123456789",
        "app_secret": "app-secret-xyz"})
    ok = client.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "verify-me-123",
                                                 "hub.challenge": "42"})
    assert ok.text == "42"
    assert client.get("/webhook/whatsapp", params={"hub.mode": "subscribe", "hub.verify_token": "nope",
                                                   "hub.challenge": "42"}).status_code == 403
    sent = []
    monkeypatch.setattr("bizbot.whatsapp.send_text", lambda tok, pid, to, body: sent.append((to, body)))
    body = json.dumps({"entry": [{"changes": [{"value": {"messages": [
        {"from": "919800000000", "type": "text", "text": {"body": "What are your opening hours?"}}]}}]}]}).encode()
    bad = client.post("/webhook/whatsapp", content=body, headers={"x-hub-signature-256": "sha256=00"})
    assert bad.status_code == 401 and not sent
    sig = "sha256=" + hmac.new(b"app-secret-xyz", body, hashlib.sha256).hexdigest()
    assert client.post("/webhook/whatsapp", content=body, headers={"x-hub-signature-256": sig}).status_code == 200
    assert sent and sent[0][0] == "919800000000" and "8 am" in sent[0][1]


def test_parsers(tmp_path):
    from openpyxl import Workbook
    import docx
    from bizbot import ingest
    wb = Workbook(); ws = wb.active; ws.append(["item", "price"]); ws.append(["Tea", 30])
    b = io.BytesIO(); wb.save(b)
    kind, blocks = ingest.parse("menu.xlsx", b.getvalue())
    assert kind == "table" and "item: Tea; price: 30" in blocks[0]
    d = docx.Document(); d.add_paragraph("Hello from Word"); b = io.BytesIO(); d.save(b)
    assert "Hello from Word" in ingest.parse("a.docx", b.getvalue())[1][0]


P = {"X-Platform-Token": "test-platform"}


def test_catalog_drives_dropdowns(client):
    cat = client.get("/api/catalog", headers=H).json()
    ids = [p["id"] for p in cat]
    assert ids[:4] == ["offline", "openai", "anthropic", "gemini"]
    assert all("base_url" not in p and "kind" not in p for p in cat)  # internals stay server-side
    # a model that isn't in the catalog can't be connected
    r = client.post("/api/connect", headers=H, json={"provider": "openai", "model": "my-secret-model", "api_key": "x"})
    assert r.status_code == 400 and "request it" in r.json()["detail"]
    assert client.post("/api/connect", headers=H, json={"provider": "acme"}).status_code == 400


def test_platform_routes_need_platform_token(client):
    assert client.get("/api/platform/requests", headers=H).status_code == 401  # workspace token is not enough
    assert client.get("/api/platform/requests", headers=P).status_code == 200


def test_model_request_approved_appears_in_dropdown(client):
    rid = client.post("/api/model_requests", headers=H, json={
        "kind": "model", "provider": "Anthropic Claude", "model": "claude-opus-4-8", "note": "better reasoning"}).json()["id"]
    # same request again is de-duplicated
    assert client.post("/api/model_requests", headers=H, json={
        "kind": "model", "provider": "anthropic claude", "model": "CLAUDE-OPUS-4-8"}).json()["duplicate"]
    pending = client.get("/api/platform/requests", headers=P).json()
    assert [r["id"] for r in pending] == [rid]
    assert client.post(f"/api/platform/requests/{rid}", headers=P, json={"approve": True}).json()["status"] == "approved"
    models = {p["id"]: [m["id"] for m in p["models"]] for p in client.get("/api/catalog", headers=H).json()}
    assert "claude-opus-4-8" in models["anthropic"]
    mine = client.get("/api/model_requests", headers=H).json()
    assert mine[0]["status"] == "approved"
    assert client.post(f"/api/platform/requests/{rid}", headers=P, json={"approve": True}).status_code == 409


def test_provider_request_becomes_openai_compatible(client):
    rid = client.post("/api/model_requests", headers=H, json={
        "kind": "provider", "provider": "Groq", "note": "fast and cheap"}).json()["id"]
    bad = client.post(f"/api/platform/requests/{rid}", headers=P, json={
        "approve": True, "base_url": "http://169.254.169.254/latest", "models": ["llama-3.3-70b"]})
    assert bad.status_code == 400  # no arbitrary hosts: blocks SSRF to cloud metadata
    ok = client.post(f"/api/platform/requests/{rid}", headers=P, json={
        "approve": True, "base_url": "https://api.groq.com/openai/v1", "models": ["llama-3.3-70b-versatile"]})
    assert ok.status_code == 200
    groq = next(p for p in client.get("/api/catalog", headers=H).json() if p["id"] == "groq")
    assert groq["models"][0]["id"] == "llama-3.3-70b-versatile"
    full = next(p for p in client.get("/api/platform/catalog", headers=P).json() if p["id"] == "groq")
    assert full["kind"] == "openai_compatible" and full["base_url"].endswith("/v1")


def test_rejected_request_and_disabled_model(client):
    rid = client.post("/api/model_requests", headers=H, json={"kind": "model", "provider": "OpenAI",
                                                               "model": "gpt-9"}).json()["id"]
    client.post(f"/api/platform/requests/{rid}", headers=P, json={"approve": False, "admin_note": "not released"})
    assert client.get("/api/model_requests", headers=H).json()[0]["admin_note"] == "not released"
    client.post("/api/platform/catalog/model", headers=P, json={"provider_id": "openai", "model_id": "gpt-5.1",
                                                                 "enabled": False})
    openai = next(p for p in client.get("/api/catalog", headers=H).json() if p["id"] == "openai")
    assert "gpt-5.1" not in [m["id"] for m in openai["models"]]


def test_openai_compatible_provider_call(monkeypatch):
    from bizbot.providers import Provider
    seen = {}

    class R:
        def raise_for_status(self): pass
        def json(self): return {"choices": [{"message": {"content": "hi"}}]}

    def fake_post(url, **kw):
        seen["url"], seen["auth"] = url, kw["headers"].get("Authorization")
        return R()
    monkeypatch.setattr("bizbot.providers.httpx.post", fake_post)
    out = Provider("openai_compatible", "m", "k", base_url="https://api.example.com/v1/").complete("s", "u")
    assert out == "hi" and seen["url"] == "https://api.example.com/v1/chat/completions" and seen["auth"] == "Bearer k"


def test_errors_have_one_friendly_shape(client):
    r = client.post("/api/chat", headers=H, json={"question": ""})
    assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_input"
    r = client.get("/api/status")
    assert r.json()["error"]["code"] == "unauthorized"


def test_unexpected_crash_is_caught_and_app_keeps_running(client, monkeypatch):
    import bizbot.app as appmod
    monkeypatch.setattr(appmod, "answer", lambda *a, **k: 1 / 0)
    c2 = TestClient(client.app, raise_server_exceptions=False)
    r = c2.post("/api/chat", headers=H, json={"question": "hi"})
    body = r.json()["error"]
    assert r.status_code == 500 and body["code"] == "internal" and body["error_id"].startswith("e-")
    assert "ZeroDivisionError" not in body["message"] and "Traceback" not in r.text  # no internals leak
    assert c2.get("/api/status", headers=H).status_code == 200  # still running
    sysinfo = c2.get("/api/platform/system", headers=P).json()
    assert any(e["error_id"] == body["error_id"] for e in sysinfo["errors"])
    d = c2.post("/api/diagnose", headers=H, json={"error_id": body["error_id"]}).json()
    assert d["explanation"] and d["source"] == "rules"


def test_missing_package_disables_feature_not_app(client, monkeypatch):
    from bizbot import doctor
    real = doctor.module_ok
    monkeypatch.setattr(doctor, "module_ok", lambda m: False if m == "pypdf" else real(m))
    r = client.post("/api/documents", headers=H, files=[("files", ("a.pdf", b"%PDF-1.4"))]).json()
    err = r["errors"][0]
    assert "isn't available" in err["error"] and err["fix"] == {"type": "install", "feature": "pdf"}
    assert client.post("/api/chat", headers=H, json={"question": "opening hours"}).status_code == 200


def test_install_requires_admin_approval_and_allowlist(client, monkeypatch):
    from bizbot import doctor
    monkeypatch.setattr(doctor, "module_ok", lambda m: m != "pypdf")
    assert client.post("/api/fixes", headers=H, json={"feature": "rm -rf /"}).status_code == 400
    rid = client.post("/api/fixes", headers=H, json={"feature": "pdf"}).json()["id"]
    assert client.post(f"/api/platform/fixes/{rid}", headers=H, json={"approve": True}).status_code == 401
    ran = []
    monkeypatch.setattr(doctor.Installer, "start", lambda self, fid, done: (ran.append(fid), done(fid, True, "ok", "")))
    assert client.post(f"/api/platform/fixes/{rid}", headers=P, json={"approve": True}).json()["status"] == "installing"
    assert ran == ["pdf"]
    assert client.get("/api/fixes", headers=H).json()[0]["status"] == "installed"


def test_installer_rolls_back_when_verification_fails(monkeypatch):
    from bizbot import doctor
    calls, done = [], []
    inst = doctor.Installer(lambda *a, **k: None)
    freezes = iter([{"a"}, {"a", "badpkg"}])
    monkeypatch.setattr(inst, "_freeze", lambda: next(freezes))
    monkeypatch.setattr(inst, "_problems", lambda: set())
    class R:  # pip install succeeds, import probe fails
        def __init__(self, rc): self.returncode, self.stdout, self.stderr = rc, "", ""
    monkeypatch.setattr(inst, "_pip", lambda *a, **k: (calls.append(a), R(0))[1])
    monkeypatch.setattr(doctor.subprocess, "run", lambda *a, **k: R(1))
    inst._run("pdf", lambda fid, ok, detail, log: done.append((ok, detail)))
    assert ("uninstall", "-y", "badpkg") in calls
    assert done[0][0] is False and "removed again" in done[0][1]
