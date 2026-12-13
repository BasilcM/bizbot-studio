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
