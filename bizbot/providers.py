"""Bring-your-own-key LLM providers, called over plain HTTPS so there are no SDK version
issues. 'offline' needs no key: it answers by quoting the best matching sentences, which
is enough to demo the whole product without spending anything."""
from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from .retrieval import terms

DEFAULT_MODELS = {  # editable in the UI; check your provider's current model list
    "openai": "gpt-5-mini",
    "anthropic": "claude-sonnet-5-5",
    "gemini": "gemini-3.5-flash",
    "offline": "extractive",
}


class ProviderError(RuntimeError):
    pass


@dataclass
class Provider:
    name: str
    model: str
    api_key: str = ""
    timeout: float = 60

    def complete(self, system: str, user: str, max_tokens: int = 600) -> str:
        if self.name == "offline":
            return offline_answer(user)
        try:
            if self.name == "openai":
                r = httpx.post("https://api.openai.com/v1/chat/completions", timeout=self.timeout,
                               headers={"Authorization": f"Bearer {self.api_key}"},
                               json={"model": self.model, "max_completion_tokens": max_tokens,
                                     "messages": [{"role": "system", "content": system},
                                                  {"role": "user", "content": user}]})
                r.raise_for_status()
                return r.json()["choices"][0]["message"]["content"]
            if self.name == "anthropic":
                r = httpx.post("https://api.anthropic.com/v1/messages", timeout=self.timeout,
                               headers={"x-api-key": self.api_key, "anthropic-version": "2023-06-01"},
                               json={"model": self.model, "max_tokens": max_tokens, "system": system,
                                     "messages": [{"role": "user", "content": user}]})
                r.raise_for_status()
                return "".join(b.get("text", "") for b in r.json()["content"])
            if self.name == "gemini":
                r = httpx.post(f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
                               timeout=self.timeout, headers={"x-goog-api-key": self.api_key},
                               json={"systemInstruction": {"parts": [{"text": system}]},
                                     "contents": [{"role": "user", "parts": [{"text": user}]}],
                                     "generationConfig": {"maxOutputTokens": max_tokens}})
                r.raise_for_status()
                return "".join(p.get("text", "") for p in r.json()["candidates"][0]["content"]["parts"])
        except httpx.HTTPStatusError as e:
            # never echo the key; give the status and the provider's message
            raise ProviderError(f"{self.name} returned {e.response.status_code}: {e.response.text[:200]}") from None
        except httpx.HTTPError as e:
            raise ProviderError(f"could not reach {self.name}: {type(e).__name__}") from None
        raise ProviderError(f"unknown provider {self.name!r}")


def offline_answer(prompt: str) -> str:
    """Pick the 2 sentences from the provided context that best overlap the question."""
    m = re.search(r"QUESTION:\s*(.+)$", prompt, re.S)
    question = m.group(1).strip() if m else prompt
    ctx = prompt.split("QUESTION:")[0]
    q = set(terms(question))
    sents = []
    for block in re.findall(r"\[(\d+)\]\s*(.+?)(?=\n\[\d+\]|\Z)", ctx, re.S):
        body = re.sub(r"#+\s*(.+?)\n+", r"\1: ", block[1])  # keep headings attached to their text
        for s in re.split(r"(?<=[.!?])\s+|\n", body):
            s = s.strip()
            if len(s) > 12 and not s.endswith(":"):
                sents.append((len(q & set(terms(s))), s, block[0]))
    sents = [x for x in sorted(sents, key=lambda x: -x[0]) if x[0] > 0][:2]
    if not sents:
        return "I don't have that in the business information yet. A team member will follow up."
    pretty = lambda s: re.sub(r"^item: ", "", s).replace("_", " ").replace("; ", ", ")  # table rows
    return " ".join(f"{pretty(s)} [{n}]" for _, s, n in sents)
