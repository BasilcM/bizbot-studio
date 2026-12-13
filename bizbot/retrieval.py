"""BM25 keyword retrieval in pure Python: no embedding API, works offline, fine for the
few thousand chunks a small business has. Swap for pgvector + embeddings when you grow."""
from __future__ import annotations

import math
import re
from collections import Counter

TOKEN = re.compile(r"[a-z0-9]+")
STOP = set("a an the and or of to in on for is are was were be it this that with as at by from "
           "do does did can could you your we our i me my what which who how when where why".split())


def tokens(text: str) -> list[str]:
    return [t for t in TOKEN.findall(text.lower()) if t not in STOP]


def terms(text: str) -> list[str]:
    """Tokens cut to 6 characters: a crude stemmer so 'cancel' matches 'cancellations'
    and 'deliver' matches 'delivery'. Good enough for keyword search over business docs."""
    return [t[:6] for t in tokens(text)]


class BM25:
    def __init__(self, docs: list[tuple[int, str]], k1: float = 1.4, b: float = 0.75):
        self.ids = [d[0] for d in docs]
        self.texts = [d[1] for d in docs]
        self.toks = [terms(t) for t in self.texts]
        self.k1, self.b = k1, b
        self.avg = sum(map(len, self.toks)) / max(1, len(self.toks))
        df = Counter(t for doc in self.toks for t in set(doc))
        n = len(self.toks)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}
        self.tf = [Counter(d) for d in self.toks]

    def search(self, query: str, k: int = 4) -> list[tuple[int, float]]:
        q = terms(query)
        scores = []
        for i, tf in enumerate(self.tf):
            dl = len(self.toks[i]) or 1
            s = sum(self.idf.get(t, 0) * tf[t] * (self.k1 + 1) /
                    (tf[t] + self.k1 * (1 - self.b + self.b * dl / self.avg)) for t in q if t in tf)
            if s > 0:
                scores.append((self.ids[i], s))
        return sorted(scores, key=lambda x: -x[1])[:k]
