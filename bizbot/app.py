"""BizBot Studio API + dashboard.

    BIZBOT_SECRET=change-me BIZBOT_ADMIN_TOKEN=change-me uvicorn bizbot.app:app --port 8000
"""

import asyncio
import json
import os
import re
import secrets
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sse_starlette.sse import EventSourceResponse

from . import ingest, whatsapp
from .chat import SYSTEM, answer
from .crypto import Vault, mask
from .dataset import generate
from .jobs import Events, start_training
from .providers import DEFAULT_MODELS, Provider, ProviderError
from .retrieval import tokens
from .store import Store

WEB = Path(__file__).resolve().parent.parent / "web"


def create_app(data_dir: str | None = None) -> FastAPI:
    data_dir = data_dir or os.environ.get("BIZBOT_DATA", "./data")
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    store = Store(str(Path(data_dir) / "bizbot.db"))
    vault = Vault(os.environ.get("BIZBOT_SECRET") or store.get("_secret") or _first_secret(store))
    admin_token = os.environ.get("BIZBOT_ADMIN_TOKEN") or store.get("_admin_token") or _first_admin(store)
    events = Events()
    public_hits: dict[str, list[float]] = defaultdict(list)

    app = FastAPI(title="BizBot Studio", version="0.1.0")
    app.state.store, app.state.events = store, events

    def admin(x_admin_token: str = Header(default="")):
        if not secrets.compare_digest(x_admin_token, admin_token):
            raise HTTPException(401, "admin token required")

    def provider() -> Provider:
        cfg = store.get("provider", {"name": "offline", "model": "extractive", "key": ""})
        key = vault.open(cfg["key"]) if cfg.get("key") else ""
        return Provider(cfg["name"], cfg["model"], key or "")

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def index():
        return FileResponse(WEB / "index.html")

    @app.get("/widget.js")
    def widget():
        return FileResponse(WEB / "widget.js", media_type="application/javascript")

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    # ------------------------------------------------------------------ setup
    class Business(BaseModel):
        name: str = Field(min_length=1, max_length=120)

    @app.post("/api/business", dependencies=[Depends(admin)])
    def set_business(b: Business):
        store.set("business_name", b.name)
        return {"ok": True}

    class Connect(BaseModel):
        provider: Literal["openai", "anthropic", "gemini", "offline"]
        model: str = Field(default="", max_length=100)
        api_key: str = Field(default="", max_length=400)

    @app.post("/api/connect", dependencies=[Depends(admin)])
    def connect(c: Connect):
        model = c.model or DEFAULT_MODELS[c.provider]
        if c.provider != "offline" and not c.api_key:
            raise HTTPException(400, "API key required for this provider")
        p = Provider(c.provider, model, c.api_key, timeout=30)
        try:  # prove the key works before saving it
            p.complete("Reply with the single word OK.", "ping", max_tokens=16)
        except ProviderError as e:
            raise HTTPException(400, f"connection test failed: {e}")
        store.set("provider", {"name": c.provider, "model": model,
                               "key": vault.seal(c.api_key) if c.api_key else "",
                               "key_hint": mask(c.api_key) if c.api_key else ""})
        events.emit("info", f"Connected to {c.provider} ({model})")
        return {"ok": True, "provider": c.provider, "model": model}

    @app.get("/api/status", dependencies=[Depends(admin)])
    def status():
        cfg = store.get("provider", {"name": "offline", "model": "extractive", "key_hint": ""})
        wa = store.get("whatsapp", {})
        count = lambda t, w="1=1": store.one(f"SELECT COUNT(*) n FROM {t} WHERE {w}")["n"]
        return {"business_name": store.get("business_name", ""),
                "provider": {"name": cfg["name"], "model": cfg["model"], "key_hint": cfg.get("key_hint", "")},
                "documents": count("documents"), "chunks": count("chunks"), "rules": count("memory"),
                "dataset": count("dataset"), "approved": count("dataset", "approved=1"),
                "whatsapp_connected": bool(wa.get("phone_number_id"))}

    # ------------------------------------------------------------------ data
    @app.post("/api/documents", dependencies=[Depends(admin)])
    async def upload(files: list[UploadFile] = File(...),
                     visibility: Literal["public", "internal"] = Form("public")):
        added, errors = [], []
        for f in files:
            data = await f.read()
            try:
                kind, blocks = ingest.parse(f.filename or "file", data)
                chunks = ingest.chunk(kind, blocks)
                if not chunks:
                    raise ingest.UnsupportedFile("no readable text found")
            except Exception as e:
                errors.append({"file": f.filename, "error": str(e)})
                continue
            did = store.exec("INSERT INTO documents(name,kind,chars,visibility,created_at) VALUES(?,?,?,?,?)",
                             (f.filename, kind, sum(map(len, chunks)), visibility, store.now()))
            for i, ch in enumerate(chunks):
                store.exec("INSERT INTO chunks(document_id,ord,text) VALUES(?,?,?)", (did, i, ch))
            added.append({"id": did, "name": f.filename, "chunks": len(chunks)})
            events.emit("info", f"Indexed {f.filename}: {len(chunks)} chunks")
        return {"added": added, "errors": errors}

    @app.get("/api/documents", dependencies=[Depends(admin)])
    def documents():
        return store.rows("SELECT d.*, (SELECT COUNT(*) FROM chunks c WHERE c.document_id=d.id) chunks "
                          "FROM documents d ORDER BY d.id DESC")

    @app.delete("/api/documents/{doc_id}", dependencies=[Depends(admin)])
    def delete_document(doc_id: int):
        store.exec("DELETE FROM documents WHERE id=?", (doc_id,))
        return {"ok": True}

    # ------------------------------------------------------------------ dataset + training
    @app.post("/api/dataset/generate", dependencies=[Depends(admin)])
    def dataset_generate():
        try:
            n = generate(store, provider())
        except ProviderError as e:
            raise HTTPException(502, str(e))
        events.emit("info", f"Generated {n} question/answer pairs for review")
        return {"added": n}

    @app.get("/api/dataset", dependencies=[Depends(admin)])
    def dataset():
        return store.rows("SELECT * FROM dataset ORDER BY id DESC LIMIT 500")

    class Approve(BaseModel):
        approved: bool

    @app.post("/api/dataset/{row_id}/approve", dependencies=[Depends(admin)])
    def approve(row_id: int, a: Approve):
        store.exec("UPDATE dataset SET approved=? WHERE id=?", (int(a.approved), row_id))
        return {"ok": True}

    @app.post("/api/dataset/approve_all", dependencies=[Depends(admin)])
    def approve_all():
        store.exec("UPDATE dataset SET approved=1")
        return {"ok": True}

    @app.post("/api/train", dependencies=[Depends(admin)])
    def train():
        system = SYSTEM.format(business=store.get("business_name", "this business"), rules="")
        return {"job_id": start_training(store, events, data_dir, system)}

    @app.get("/api/jobs", dependencies=[Depends(admin)])
    def jobs():
        rows = store.rows("SELECT * FROM jobs ORDER BY id DESC LIMIT 20")
        for r in rows:
            r["metrics"] = json.loads(r["metrics"]) if r["metrics"] else None
        return rows

    @app.get("/api/events")
    async def stream(request: Request, token: str = "", last: int = 0):
        if not secrets.compare_digest(token, admin_token):  # EventSource can't send headers
            raise HTTPException(401, "admin token required")

        async def gen():
            cursor = last
            while not await request.is_disconnected():
                for e in events.since(cursor):
                    cursor = e["id"]
                    yield {"id": str(e["id"]), "data": json.dumps(e)}
                await asyncio.sleep(1)
        return EventSourceResponse(gen())

    # ------------------------------------------------------------------ memory (owner rules)
    class Rule(BaseModel):
        text: str = Field(min_length=3, max_length=500)

    @app.get("/api/memory", dependencies=[Depends(admin)])
    def memory():
        return store.rows("SELECT * FROM memory ORDER BY id")

    @app.post("/api/memory", dependencies=[Depends(admin)])
    def add_rule(r: Rule):
        rid = store.exec("INSERT INTO memory(text,created_at) VALUES(?,?)", (r.text.strip(), store.now()))
        events.emit("info", "Rule added; the bot uses it from the next message")
        return {"id": rid}

    @app.delete("/api/memory/{rid}", dependencies=[Depends(admin)])
    def delete_rule(rid: int):
        store.exec("DELETE FROM memory WHERE id=?", (rid,))
        return {"ok": True}

    # ------------------------------------------------------------------ chat
    class Ask(BaseModel):
        question: str = Field(min_length=1, max_length=2000)
        conversation_id: int | None = None
        audience: Literal["public", "internal"] = "public"

    @app.post("/api/chat", dependencies=[Depends(admin)])
    def chat_admin(a: Ask):
        try:
            return answer(store, provider(), a.question, audience=a.audience, channel="playground",
                          user_ref="admin", conversation_id=a.conversation_id)
        except ProviderError as e:
            raise HTTPException(502, str(e))

    class PublicAsk(BaseModel):
        question: str = Field(min_length=1, max_length=1000)
        conversation_id: int | None = None

    @app.post("/api/public/chat")
    def chat_public(a: PublicAsk, request: Request):
        ip = request.client.host if request.client else "?"
        now = time.time()
        public_hits[ip] = [t for t in public_hits[ip] if now - t < 60] + [now]
        if len(public_hits[ip]) > 20:
            raise HTTPException(429, "too many messages; try again in a minute")
        try:  # public audience: never sees documents marked internal, never sees admin data
            r = answer(store, provider(), a.question, audience="public", channel="website",
                       user_ref=ip, conversation_id=a.conversation_id)
        except ProviderError:
            raise HTTPException(502, "the assistant is unavailable right now")
        return {k: r[k] for k in ("answer", "conversation_id", "message_id")}

    class Feedback(BaseModel):
        message_id: int
        rating: Literal[-1, 1]
        note: str = Field(default="", max_length=500)

    @app.post("/api/feedback")
    def feedback(f: Feedback):
        if not store.one("SELECT id FROM messages WHERE id=? AND role='assistant'", (f.message_id,)):
            raise HTTPException(404, "unknown message")
        store.exec("INSERT INTO feedback(message_id,rating,note,created_at) VALUES(?,?,?,?)",
                   (f.message_id, f.rating, f.note, store.now()))
        return {"ok": True}

    @app.post("/api/feedback/{message_id}/to_dataset", dependencies=[Depends(admin)])
    def feedback_to_dataset(message_id: int):
        """Learning from interactions, safely: a human promotes a good answer into the dataset."""
        a = store.one("SELECT * FROM messages WHERE id=? AND role='assistant'", (message_id,))
        q = a and store.one("SELECT text FROM messages WHERE conversation_id=? AND id<? AND role='user' "
                            "ORDER BY id DESC LIMIT 1", (a["conversation_id"], message_id))
        if not q:
            raise HTTPException(404, "message not found")
        store.exec("INSERT INTO dataset(question,answer,source,origin,approved,created_at) VALUES(?,?,?,?,?,?)",
                   (q["text"], re.sub(r"\s*\[\d+\]", "", a["text"]), "conversation", "feedback", 1, store.now()))
        return {"ok": True}

    # ------------------------------------------------------------------ WhatsApp
    class WhatsAppCfg(BaseModel):
        verify_token: str = Field(min_length=8, max_length=200)
        access_token: str = Field(min_length=10, max_length=1000)
        phone_number_id: str = Field(pattern=r"^\d{5,30}$")
        app_secret: str = Field(min_length=8, max_length=200)

    @app.post("/api/channels/whatsapp", dependencies=[Depends(admin)])
    def whatsapp_cfg(c: WhatsAppCfg):
        store.set("whatsapp", {"verify_token": vault.seal(c.verify_token), "access_token": vault.seal(c.access_token),
                               "phone_number_id": c.phone_number_id, "app_secret": vault.seal(c.app_secret)})
        events.emit("info", "WhatsApp channel saved. Set the webhook URL in your Meta app.")
        return {"ok": True, "webhook_path": "/webhook/whatsapp"}

    @app.get("/webhook/whatsapp")
    def wa_verify(request: Request):
        q = request.query_params
        cfg = store.get("whatsapp", {})
        token = vault.open(cfg.get("verify_token", "")) if cfg else None
        if q.get("hub.mode") == "subscribe" and token and secrets.compare_digest(q.get("hub.verify_token", ""), token):
            return PlainTextResponse(q.get("hub.challenge", ""))
        raise HTTPException(403, "verification failed")

    @app.post("/webhook/whatsapp")
    async def wa_inbound(request: Request):
        cfg = store.get("whatsapp", {})
        if not cfg:
            raise HTTPException(404, "WhatsApp not configured")
        body = await request.body()
        if not whatsapp.valid_signature(vault.open(cfg["app_secret"]) or "", body,
                                        request.headers.get("x-hub-signature-256")):
            raise HTTPException(401, "bad signature")
        for sender, text in whatsapp.inbound_texts(json.loads(body or b"{}")):
            r = answer(store, provider(), text[:1000], audience="public", channel="whatsapp", user_ref=sender)
            reply = re.sub(r"\s*\[\d+\]", "", r["answer"])
            try:
                whatsapp.send_text(vault.open(cfg["access_token"]) or "", cfg["phone_number_id"], sender, reply)
            except Exception as e:
                events.emit("warn", f"WhatsApp send failed: {type(e).__name__}")
        return Response(status_code=200)  # always 200 quickly, or Meta retries

    # ------------------------------------------------------------------ admin analytics
    @app.get("/api/admin/summary", dependencies=[Depends(admin)])
    def summary():
        msgs = store.rows("SELECT m.*, c.channel FROM messages m JOIN conversations c ON c.id=m.conversation_id")
        asks = [m for m in msgs if m["role"] == "user"]
        replies = [m for m in msgs if m["role"] == "assistant"]
        fb = store.rows("SELECT rating FROM feedback")
        unanswered, last_q = [], {}
        for m in sorted(msgs, key=lambda m: m["id"]):
            if m["role"] == "user":
                last_q[m["conversation_id"]] = m["text"]
            elif re.search(r"don.t (have that|know)", m["text"].lower()) and m["conversation_id"] in last_q:
                unanswered.append(last_q[m["conversation_id"]])
        topics = Counter(t for m in asks for t in set(tokens(m["text"])) if len(t) > 3).most_common(8)
        lat = [r["latency_ms"] for r in replies if r["latency_ms"] is not None]
        return {"conversations": store.one("SELECT COUNT(*) n FROM conversations")["n"],
                "messages": len(asks),
                "by_channel": dict(Counter(m["channel"] for m in asks)),
                "avg_latency_ms": round(sum(lat) / len(lat)) if lat else None,
                "thumbs_up": sum(1 for f in fb if f["rating"] > 0),
                "thumbs_down": sum(1 for f in fb if f["rating"] < 0),
                "top_topics": topics, "unanswered": unanswered[-10:]}

    @app.get("/api/logs", dependencies=[Depends(admin)])
    def logs(limit: int = 50):
        rows = store.rows("SELECT m.id, m.conversation_id, m.role, m.text, m.latency_ms, m.created_at, c.channel, "
                          "(SELECT rating FROM feedback f WHERE f.message_id=m.id ORDER BY f.id DESC LIMIT 1) rating "
                          "FROM messages m JOIN conversations c ON c.id=m.conversation_id "
                          "ORDER BY m.id DESC LIMIT ?", (min(limit, 200),))
        return rows

    class AdminAsk(BaseModel):
        question: str = Field(min_length=3, max_length=500)

    @app.post("/api/admin/ask", dependencies=[Depends(admin)])
    def admin_ask(a: AdminAsk):
        """High-level questions about the bot itself ('what are customers asking about?').
        Only the admin can call this, and it only sees aggregates, never raw numbers or keys."""
        s = summary()
        p = provider()
        if p.name == "offline":
            text = (f"{s['messages']} customer messages in {s['conversations']} conversations "
                    f"({', '.join(f'{k}: {v}' for k, v in s['by_channel'].items()) or 'no channels yet'}). "
                    f"Top topics: {', '.join(t for t, _ in s['top_topics'][:5]) or 'none yet'}. "
                    f"Feedback: {s['thumbs_up']} up, {s['thumbs_down']} down. "
                    f"Unanswered questions: {len(s['unanswered'])}.")
        else:
            text = p.complete("You are an analytics assistant for a business owner. Use only the JSON given.",
                              f"DATA:\n{json.dumps(s)}\n\nQUESTION: {a.question}", max_tokens=400)
        return {"answer": text, "data": s}

    return app


def _first_secret(store: Store) -> str:
    s = secrets.token_urlsafe(32)
    store.set("_secret", s)
    return s


def _first_admin(store: Store) -> str:
    t = secrets.token_urlsafe(16)
    store.set("_admin_token", t)
    print(f"\n  BizBot admin token (save it): {t}\n", flush=True)
    return t


app = create_app() if os.environ.get("BIZBOT_NO_AUTOAPP") != "1" else None
