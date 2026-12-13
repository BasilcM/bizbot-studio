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

from . import doctor, ingest, whatsapp
from .errors import AppError, ErrorLog, install_handlers
from .chat import SYSTEM, answer
from .crypto import Vault, mask
from .dataset import generate
from .jobs import Events, start_training
from .providers import DEFAULT_CATALOG, KINDS, Provider, ProviderError
from .retrieval import tokens
from .store import Store

WEB = Path(__file__).resolve().parent.parent / "web"


def create_app(data_dir: str | None = None) -> FastAPI:
    data_dir = data_dir or os.environ.get("BIZBOT_DATA", "./data")
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    store = Store(str(Path(data_dir) / "bizbot.db"))
    vault = Vault(os.environ.get("BIZBOT_SECRET") or store.get("_secret") or _first_secret(store))
    admin_token = os.environ.get("BIZBOT_ADMIN_TOKEN") or store.get("_admin_token") or _first_admin(store)
    # Platform admin: manages which providers/models users can pick, and decides requests.
    platform_token = (os.environ.get("BIZBOT_PLATFORM_TOKEN") or store.get("_platform_token")
                      or _first_token(store, "_platform_token", "Platform admin token"))
    if store.get("catalog") is None:
        store.set("catalog", DEFAULT_CATALOG)
    events = Events()
    public_hits: dict[str, list[float]] = defaultdict(list)

    app = FastAPI(title="BizBot Studio", version="0.2.0")
    errlog = ErrorLog()
    install_handlers(app, errlog)
    installer = doctor.Installer(events.emit)
    app.state.store, app.state.events, app.state.errors = store, events, errlog
    for f in doctor.report()["features"]:  # startup self-check: warn, never crash
        if not f["ok"]:
            print(f"  [doctor] {f['label']} is off: missing {', '.join(f['missing'])}", flush=True)

    def admin(x_admin_token: str = Header(default="")):
        if not secrets.compare_digest(x_admin_token, admin_token):
            raise HTTPException(401, "admin token required")

    def platform(x_platform_token: str = Header(default="")):
        if not secrets.compare_digest(x_platform_token, platform_token):
            raise HTTPException(401, "platform admin token required")

    def catalog() -> list[dict]:
        return store.get("catalog", DEFAULT_CATALOG)

    def find_provider(pid: str) -> dict | None:
        return next((p for p in catalog() if p["id"] == pid), None)

    def provider() -> Provider:
        cfg = store.get("provider", {"name": "offline", "model": "extractive", "key": ""})
        entry = find_provider(cfg["name"]) or {"kind": "offline", "base_url": ""}
        key = vault.open(cfg["key"]) if cfg.get("key") else ""
        return Provider(entry["kind"], cfg["model"], key or "", base_url=entry.get("base_url", ""))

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
        provider: str = Field(max_length=40)
        model: str = Field(default="", max_length=100)
        api_key: str = Field(default="", max_length=400)

    @app.post("/api/connect", dependencies=[Depends(admin)])
    def connect(c: Connect):
        entry = find_provider(c.provider)
        if not entry:
            raise HTTPException(400, "unknown provider; request it from the admin")
        enabled = [m["id"] for m in entry["models"] if m.get("enabled", True)]
        model = c.model or (enabled[0] if enabled else "")
        if model not in enabled:
            raise HTTPException(400, f"model {model!r} isn't enabled for {entry['label']}; request it from the admin")
        if entry.get("needs_key", True) and not c.api_key:
            raise HTTPException(400, "API key required for this provider")
        p = Provider(entry["kind"], model, c.api_key, timeout=30, base_url=entry.get("base_url", ""))
        try:  # prove the key works before saving it
            p.complete("Reply with the single word OK.", "ping", max_tokens=16)
        except ProviderError as e:
            raise AppError("provider_error", f"{entry['label']} didn't accept the connection test.",
                           hint=f"{e}. Check the API key, and that your account can use {model}.", status=400)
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

    # ------------------------------------------------------------------ health, diagnosis, self-repair
    @app.get("/api/health", dependencies=[Depends(admin)])
    def health():
        return doctor.report()

    class Diagnose(BaseModel):
        error_id: str = Field(default="", max_length=20)
        message: str = Field(default="", max_length=1000)

    @app.post("/api/diagnose", dependencies=[Depends(admin)])
    def diagnose(d: Diagnose):
        """Explain an error in plain words. The AI may only *suggest* a fix from the allow-list;
        it can never run anything."""
        rec = errlog.get(d.error_id) if d.error_id else None
        err = {k: (rec or {}).get(k) for k in ("code", "message", "hint", "path")} if rec else \
              {"code": "client", "message": d.message[:1000]}
        if not err.get("message"):
            raise AppError("invalid_input", "Tell me which error to explain.")
        allowed = {fid: f["label"] for fid, f in doctor.FEATURES.items()}
        p = provider()
        explanation, fix_feature = _rule_based(err), None
        if (err.get("code") == "missing_dependency" and rec and rec.get("fix")):
            fix_feature = rec["fix"].get("feature")
        if p.name != "offline":
            try:
                raw = p.complete(
                    "You help non-technical business owners understand app errors. Be brief, calm and concrete. "
                    "Reply with JSON only: {\"explanation\": \"2-3 sentences\", \"steps\": [\"...\"], "
                    "\"install_feature\": one of " + json.dumps(list(allowed)) + " or null}. "
                    "Never suggest shell commands.",
                    "ERROR:\n" + json.dumps(err), max_tokens=400)
                j = json.loads(raw[raw.find("{"): raw.rfind("}") + 1])
                explanation = {"explanation": str(j.get("explanation", ""))[:800],
                               "steps": [str(x)[:200] for x in j.get("steps", [])][:5]}
                if j.get("install_feature") in allowed:
                    fix_feature = j["install_feature"]
            except Exception:
                pass  # the rule-based explanation still stands; diagnosis must never fail loudly
        return {**explanation, "install_feature": fix_feature,
                "install_label": allowed.get(fix_feature or "", ""), "source": "ai" if p.name != "offline" else "rules"}

    class FixRequest(BaseModel):
        feature: str = Field(max_length=40)
        error_id: str = Field(default="", max_length=20)
        note: str = Field(default="", max_length=300)

    @app.post("/api/fixes", dependencies=[Depends(admin)])
    def request_fix(r: FixRequest):
        if r.feature not in doctor.FEATURES:
            raise AppError("unknown_feature", "That can't be installed from here.")
        if doctor.feature_status(r.feature)["ok"]:
            return {"status": "already_ok"}
        dup = store.one("SELECT id FROM fix_requests WHERE feature=? AND status IN ('pending','installing')", (r.feature,))
        if dup:
            return {"id": dup["id"], "duplicate": True}
        rid = store.exec("INSERT INTO fix_requests(feature,error_id,note,created_at) VALUES(?,?,?,?)",
                         (r.feature, r.error_id, r.note, store.now()))
        events.emit("fix_request", f"Install requested: {doctor.FEATURES[r.feature]['label']}", fix_id=rid)
        return {"id": rid}

    @app.get("/api/fixes", dependencies=[Depends(admin)])
    def my_fixes():
        return store.rows("SELECT id,feature,status,result,created_at,decided_at FROM fix_requests ORDER BY id DESC LIMIT 20")

    @app.get("/api/platform/system", dependencies=[Depends(platform)])
    def system():
        return {**doctor.report(), "errors": errlog.recent(30), "installing": installer.busy,
                "fixes": store.rows("SELECT * FROM fix_requests ORDER BY id DESC LIMIT 30")}

    class FixDecision(BaseModel):
        approve: bool
        note: str = Field(default="", max_length=300)

    def _finish_install(rid):
        def done(fid, ok, detail, log_text):
            store.exec("UPDATE fix_requests SET status=?, result=?, log=?, decided_at=? WHERE id=?",
                       ("installed" if ok else "failed", detail, log_text, store.now(), rid))
        return done

    @app.post("/api/platform/fixes/{rid}", dependencies=[Depends(platform)])
    def decide_fix(rid: int, d: FixDecision):
        req = store.one("SELECT * FROM fix_requests WHERE id=?", (rid,))
        if not req:
            raise AppError("not_found", "That request no longer exists.", status=404)
        if req["status"] != "pending":
            raise AppError("conflict", f"That request is already {req['status']}.", status=409)
        if not d.approve:
            store.exec("UPDATE fix_requests SET status='rejected', result=?, decided_at=? WHERE id=?",
                       (d.note or "Rejected by admin", store.now(), rid))
            events.emit("install_failed", f"Install of {doctor.FEATURES[req['feature']]['label']} was declined")
            return {"status": "rejected"}
        store.exec("UPDATE fix_requests SET status='installing' WHERE id=?", (rid,))  # before start: no race
        try:
            installer.start(req["feature"], _finish_install(rid))
        except AppError:
            store.exec("UPDATE fix_requests SET status='pending' WHERE id=?", (rid,))
            raise
        return {"status": "installing"}

    @app.post("/api/platform/install/{feature}", dependencies=[Depends(platform)])
    def admin_install(feature: str):
        rid = store.exec("INSERT INTO fix_requests(feature,note,status,created_at) VALUES(?,?,?,?)",
                         (feature, "started by admin", "installing", store.now()))
        try:
            installer.start(feature, _finish_install(rid))
        except AppError:
            store.exec("DELETE FROM fix_requests WHERE id=?", (rid,))
            raise
        return {"id": rid, "status": "installing"}

    # ------------------------------------------------------------------ model catalog + requests
    @app.get("/api/catalog", dependencies=[Depends(admin)])
    def get_catalog():
        """What the user's dropdowns show: enabled models only, no URLs or internals."""
        return [{"id": p["id"], "label": p["label"], "needs_key": p.get("needs_key", True),
                 "models": [{"id": m["id"], "label": m.get("label", m["id"])}
                            for m in p["models"] if m.get("enabled", True)]}
                for p in catalog() if any(m.get("enabled", True) for m in p["models"])]

    class ModelRequest(BaseModel):
        kind: Literal["model", "provider"]
        provider: str = Field(min_length=2, max_length=60)
        model: str = Field(default="", max_length=100)
        note: str = Field(default="", max_length=500)

    @app.post("/api/model_requests", dependencies=[Depends(admin)])
    def request_model(r: ModelRequest):
        if r.kind == "model" and not r.model.strip():
            raise HTTPException(400, "say which model you need")
        dup = store.one("SELECT id FROM model_requests WHERE status='pending' AND kind=? AND lower(provider)=lower(?) "
                        "AND lower(coalesce(model,''))=lower(?)", (r.kind, r.provider.strip(), r.model.strip()))
        if dup:
            return {"id": dup["id"], "duplicate": True}
        rid = store.exec("INSERT INTO model_requests(kind,provider,model,note,created_at) VALUES(?,?,?,?,?)",
                         (r.kind, r.provider.strip(), r.model.strip(), r.note.strip(), store.now()))
        what = f"{r.provider} / {r.model}" if r.model else r.provider
        events.emit("request", f"New {r.kind} request: {what}", request_id=rid)
        return {"id": rid}

    @app.get("/api/model_requests", dependencies=[Depends(admin)])
    def my_requests():
        return store.rows("SELECT id,kind,provider,model,note,status,admin_note,created_at,decided_at "
                          "FROM model_requests ORDER BY id DESC LIMIT 50")

    @app.get("/api/platform/catalog", dependencies=[Depends(platform)])
    def platform_catalog():
        return catalog()

    @app.get("/api/platform/requests", dependencies=[Depends(platform)])
    def platform_requests(status: str = "pending"):
        return store.rows("SELECT * FROM model_requests WHERE status=? OR ?='all' ORDER BY id DESC", (status, status))

    def _check_base_url(url: str) -> str:
        # The admin sets this, never the end user: a user-chosen URL would let anyone make the
        # server call arbitrary hosts (SSRF). Plain http is only allowed for a local model server.
        if not re.match(r"^https://[a-z0-9.-]+(:\d+)?(/[\w./-]*)?$", url, re.I) and \
           not re.match(r"^http://(localhost|127\.0\.0\.1|host\.docker\.internal)(:\d+)?(/[\w./-]*)?$", url, re.I):
            raise HTTPException(400, "base_url must be https:// (or http://localhost for a local model server)")
        return url.rstrip("/")

    def _slug(text: str) -> str:
        return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "provider"

    class Decision(BaseModel):
        approve: bool
        admin_note: str = Field(default="", max_length=500)
        # for provider requests: how to reach it (OpenAI-compatible endpoint)
        base_url: str = Field(default="", max_length=300)
        needs_key: bool = True
        models: list[str] = Field(default_factory=list, max_length=20)
        # for model requests: final model id (admin may correct the spelling) and which provider
        model_id: str = Field(default="", max_length=100)
        provider_id: str = Field(default="", max_length=40)

    @app.post("/api/platform/requests/{rid}", dependencies=[Depends(platform)])
    def decide(rid: int, d: Decision):
        req = store.one("SELECT * FROM model_requests WHERE id=?", (rid,))
        if not req:
            raise HTTPException(404, "request not found")
        if req["status"] != "pending":
            raise HTTPException(409, f"request already {req['status']}")
        cat = catalog()
        if d.approve and req["kind"] == "model":
            pid = d.provider_id or next((p["id"] for p in cat if p["id"] == req["provider"].lower()
                                         or p["label"].lower() == req["provider"].lower()), "")
            entry = next((p for p in cat if p["id"] == pid), None)
            if not entry:
                raise HTTPException(400, "choose which provider this model belongs to (provider_id)")
            mid = (d.model_id or req["model"]).strip()
            existing = next((m for m in entry["models"] if m["id"] == mid), None)
            if existing:
                existing["enabled"] = True
            else:
                entry["models"].append({"id": mid, "label": mid, "enabled": True})
        elif d.approve:  # new provider, reached through an OpenAI-compatible API
            if not d.models:
                raise HTTPException(400, "list at least one model id for the new provider")
            pid = _slug(req["provider"])
            if any(p["id"] == pid for p in cat):
                raise HTTPException(409, f"provider {pid!r} already exists")
            cat.append({"id": pid, "label": req["provider"], "kind": "openai_compatible",
                        "base_url": _check_base_url(d.base_url), "needs_key": d.needs_key,
                        "models": [{"id": m.strip(), "label": m.strip(), "enabled": True}
                                   for m in d.models if m.strip()]})
        store.set("catalog", cat)
        status = "approved" if d.approve else "rejected"
        store.exec("UPDATE model_requests SET status=?, admin_note=?, decided_at=? WHERE id=?",
                   (status, d.admin_note, store.now(), rid))
        what = f"{req['provider']} / {req['model']}" if req["model"] else req["provider"]
        events.emit("request_decided", f"Your request for {what} was {status}"
                    + (f": {d.admin_note}" if d.admin_note else ""), request_id=rid, status=status)
        return {"ok": True, "status": status}

    class CatalogModel(BaseModel):
        provider_id: str = Field(max_length=40)
        model_id: str = Field(min_length=1, max_length=100)
        label: str = Field(default="", max_length=100)
        enabled: bool = True

    @app.post("/api/platform/catalog/model", dependencies=[Depends(platform)])
    def upsert_model(m: CatalogModel):
        cat = catalog()
        entry = next((p for p in cat if p["id"] == m.provider_id), None)
        if not entry:
            raise HTTPException(404, "unknown provider")
        cur = next((x for x in entry["models"] if x["id"] == m.model_id), None)
        if cur:
            cur.update(enabled=m.enabled, label=m.label or cur.get("label", m.model_id))
        else:
            entry["models"].append({"id": m.model_id, "label": m.label or m.model_id, "enabled": m.enabled})
        store.set("catalog", cat)
        return {"ok": True}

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
            except AppError as e:
                errors.append({"file": f.filename, "error": e.message, "hint": e.hint, "fix": e.fix})
                continue
            except Exception as e:
                errors.append({"file": f.filename, "error": f"couldn't read this file ({type(e).__name__})",
                               "hint": "It may be damaged or password-protected. Try saving it again."})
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
            raise AppError("provider_error", "The AI provider couldn't generate examples right now.",
                           hint=str(e), status=502, fix={"type": "diagnose"})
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
        if not (secrets.compare_digest(token, admin_token) or secrets.compare_digest(token, platform_token)):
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
            raise AppError("provider_error", "The AI provider didn't answer.", hint=str(e), status=502,
                           fix={"type": "diagnose"})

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


def _rule_based(err: dict) -> dict:
    code = err.get("code") or ""
    texts = {
        "missing_dependency": ("A part this feature needs isn't installed on the server yet. Nothing is broken; "
                               "only this feature is switched off.",
                               ["Ask your admin to approve the install", "You'll get a notification when it's ready"]),
        "provider_error": ("The AI provider didn't answer as expected. This is usually a wrong or expired API key, "
                           "a model your account can't use, or a short outage on their side.",
                           ["Check the key in Connect model", "Try another model", "Try again in a minute"]),
        "rate_limited": ("Too many messages arrived at once, so the app is pausing briefly to protect itself.",
                         ["Wait a minute and try again"]),
        "internal": ("Something unexpected happened on the server. The app kept running and the error was logged.",
                     ["Try again", "If it repeats, send the error id to your admin"]),
    }
    exp, steps = texts.get(code, ("The app couldn't finish that action.", ["Try again", "Contact your admin if it repeats"]))
    return {"explanation": exp, "steps": steps}


def _first_secret(store: Store) -> str:
    s = secrets.token_urlsafe(32)
    store.set("_secret", s)
    return s


def _first_admin(store: Store) -> str:
    return _first_token(store, "_admin_token", "BizBot admin token")


def _first_token(store: Store, key: str, label: str) -> str:
    t = secrets.token_urlsafe(16)
    store.set(key, t)
    print(f"\n  {label} (save it): {t}\n", flush=True)
    return t


app = create_app() if os.environ.get("BIZBOT_NO_AUTOAPP") != "1" else None
