"""Build a question/answer dataset from the uploaded data. With a provider key the LLM
writes realistic customer questions; offline, we derive simple ones from table rows and
headings. Either way a human approves rows before they are used for training."""
from __future__ import annotations

import json
import re

from .providers import Provider
from .store import Store

PROMPT = """From this business information, write {n} realistic customer questions and the
correct answer to each, using only facts in the text. Reply with JSON only:
[{{"question": "...", "answer": "..."}}]

TEXT:
{text}"""


def _offline_pairs(text: str) -> list[dict]:
    pairs = []
    for line in text.splitlines():
        kv = dict(p.split(": ", 1) for p in line.split("; ") if ": " in p)
        if len(kv) >= 2:
            first_key, first_val = next(iter(kv.items()))
            for k, v in list(kv.items())[1:3]:
                pairs.append({"question": f"What is the {k.lower()} for {first_val}?",
                              "answer": f"The {k.lower()} for {first_val} is {v}."})
    for m in re.finditer(r"^#+\s*(.+?)\n+(.+?)(?=\n#|\Z)", text, re.M | re.S):
        pairs.append({"question": f"Tell me about {m.group(1).strip().lower()}.",
                      "answer": " ".join(m.group(2).split())[:400]})
    return pairs


def generate(store: Store, provider: Provider, per_chunk: int = 3, limit_chunks: int = 40) -> int:
    chunks = store.rows("SELECT c.text, d.name FROM chunks c JOIN documents d ON d.id=c.document_id "
                        "ORDER BY c.id LIMIT ?", (limit_chunks,))
    added = 0
    for c in chunks:
        if provider.name == "offline":
            pairs = _offline_pairs(c["text"])
        else:
            raw = provider.complete("You create training data. Output JSON only.",
                                    PROMPT.format(n=per_chunk, text=c["text"]), max_tokens=800)
            try:
                pairs = json.loads(raw[raw.find("["): raw.rfind("]") + 1])
            except (ValueError, json.JSONDecodeError):
                continue
        for p in pairs[:per_chunk + 2]:
            if p.get("question") and p.get("answer"):
                store.exec("INSERT INTO dataset(question,answer,source,origin,created_at) VALUES(?,?,?,?,?)",
                           (p["question"][:500], p["answer"][:2000], c["name"], "generated", store.now()))
                added += 1
    return added


def export_jsonl(store: Store, system: str) -> str:
    """Chat-format JSONL accepted by most SFT/LoRA trainers."""
    rows = store.rows("SELECT question, answer FROM dataset WHERE approved=1")
    return "\n".join(json.dumps({"messages": [{"role": "system", "content": system},
                                              {"role": "user", "content": r["question"]},
                                              {"role": "assistant", "content": r["answer"]}]})
                     for r in rows)
