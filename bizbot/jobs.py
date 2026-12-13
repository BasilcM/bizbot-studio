"""Background jobs with live progress events (shown as notifications in the dashboard).

The 'train' job does three real things and one optional one:
  1. export approved Q&A pairs to chat-format JSONL,
  2. evaluate the current bot on them (does retrieval find the answer?),
  3. save a versioned report,
  4. fine-tune: runs scripts/train_lora.py when BIZBOT_TRAINER=lora (needs a GPU);
     otherwise it is clearly labelled as a simulated run so the UI flow can be demoed.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from .chat import retrieve
from .dataset import export_jsonl
from .retrieval import tokens
from .store import Store


class Events:
    def __init__(self):
        self._items: list[dict] = []
        self._lock = threading.Lock()

    def emit(self, kind: str, message: str, **data):
        with self._lock:
            self._items.append({"id": len(self._items) + 1, "ts": time.time(), "kind": kind,
                                "message": message, **data})
            self._items = self._items[-500:]

    def since(self, last_id: int) -> list[dict]:
        with self._lock:
            return [e for e in self._items if e["id"] > last_id]


def evaluate(store: Store) -> dict:
    rows = store.rows("SELECT question, answer FROM dataset WHERE approved=1")
    if not rows:
        return {"examples": 0, "answer_found_rate": None}
    found = 0
    for r in rows:
        ctx = " ".join(h["text"] for h in retrieve(store, r["question"], "internal", k=4))
        key = set(tokens(r["answer"]))
        if key and len(key & set(tokens(ctx))) / len(key) >= 0.6:
            found += 1
    return {"examples": len(rows), "answer_found_rate": round(found / len(rows), 3)}


def start_training(store: Store, events: Events, data_dir: str, system_prompt: str) -> int:
    job_id = store.exec("INSERT INTO jobs(kind,status,progress,created_at) VALUES(?,?,?,?)",
                        ("train", "running", 0.0, store.now()))
    mode = os.environ.get("BIZBOT_TRAINER", "simulated")

    def step(p: float, detail: str):
        store.exec("UPDATE jobs SET progress=?, detail=? WHERE id=?", (p, detail, job_id))
        events.emit("job", detail, job_id=job_id, progress=p)

    def run():
        try:
            out = Path(data_dir) / f"job-{job_id}"
            out.mkdir(parents=True, exist_ok=True)
            step(0.05, "Exporting approved examples")
            jsonl = export_jsonl(store, system_prompt)
            n = len([l for l in jsonl.splitlines() if l.strip()])
            if n < 10:
                raise RuntimeError(f"only {n} approved examples; approve at least 10 in the Dataset tab")
            (out / "train.jsonl").write_text(jsonl)
            step(0.15, f"Evaluating current bot on {n} examples")
            before = evaluate(store)
            if mode == "lora":
                step(0.2, "Fine-tuning with LoRA (this can take a while)")
                subprocess.run([sys.executable, "scripts/train_lora.py", "--data", str(out / "train.jsonl"),
                                "--out", str(out / "adapter")], check=True)
            else:
                for i in range(1, 9):  # simulated epochs so the UI flow can be seen end to end
                    time.sleep(0.6)
                    step(0.2 + i * 0.09, f"[simulated] training step {i}/8")
            metrics = {"mode": mode, "examples": n, "eval": before}
            (out / "report.json").write_text(json.dumps(metrics, indent=2))
            store.exec("UPDATE jobs SET status='succeeded', progress=1, metrics=?, finished_at=?, detail=? WHERE id=?",
                       (json.dumps(metrics), store.now(), "Done", job_id))
            events.emit("job_done", f"Training job #{job_id} finished", job_id=job_id, metrics=metrics)
        except Exception as e:  # report every failure to the UI
            store.exec("UPDATE jobs SET status='failed', detail=?, finished_at=? WHERE id=?",
                       (str(e), store.now(), job_id))
            events.emit("job_failed", f"Training job #{job_id} failed: {e}", job_id=job_id)

    threading.Thread(target=run, daemon=True).start()
    return job_id
