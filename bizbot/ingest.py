"""Turn uploaded files into clean text chunks. Tables keep their headers on every row
so a chunk like 'price: 450' still says what it is the price of."""
from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from .doctor import require

SUPPORTED = {".pdf", ".docx", ".xlsx", ".csv", ".txt", ".md"}
MAX_BYTES = 10 * 1024 * 1024


class UnsupportedFile(ValueError):
    pass


def _rows_to_text(header: list[str], rows: list[list[str]]) -> list[str]:
    out = []
    for r in rows:
        pairs = [f"{h}: {v}" for h, v in zip(header, r) if str(v).strip()]
        if pairs:
            out.append("; ".join(pairs))
    return out


def parse(name: str, data: bytes) -> tuple[str, list[str]]:
    """Return (kind, list of text blocks)."""
    ext = Path(name).suffix.lower()
    if ext not in SUPPORTED:
        raise UnsupportedFile(f"{ext or 'this file type'} is not supported; use {', '.join(sorted(SUPPORTED))}")
    if len(data) > MAX_BYTES:
        raise UnsupportedFile("file is larger than 10 MB")
    if ext in (".txt", ".md"):
        return "text", [data.decode("utf-8", errors="replace")]
    if ext == ".csv":
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace"))))
        return "table", _rows_to_text(rows[0], rows[1:]) if rows else []
    if ext == ".xlsx":
        require("xlsx")
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        blocks = []
        for ws in wb.worksheets:
            rows = [["" if v is None else str(v) for v in r] for r in ws.iter_rows(values_only=True)]
            rows = [r for r in rows if any(c.strip() for c in r)]
            if rows:
                blocks += [f"[{ws.title}] {line}" for line in _rows_to_text(rows[0], rows[1:])]
        return "table", blocks
    if ext == ".docx":
        require("docx")
        import docx
        d = docx.Document(io.BytesIO(data))
        text = "\n".join(p.text for p in d.paragraphs)
        for t in d.tables:
            rows = [[c.text for c in r.cells] for r in t.rows]
            if rows:
                text += "\n" + "\n".join(_rows_to_text(rows[0], rows[1:]))
        return "text", [text]
    require("pdf")
    from pypdf import PdfReader  # .pdf
    reader = PdfReader(io.BytesIO(data))
    return "text", ["\n".join(p.extract_text() or "" for p in reader.pages)]


def chunk(kind: str, blocks: list[str], target: int = 700) -> list[str]:
    """Tables: group whole rows. Text: split on paragraphs, then pack up to ~target chars."""
    if kind == "table":
        out, cur = [], ""
        for row in blocks:
            if cur and len(cur) + len(row) > target:
                out.append(cur)
                cur = ""
            cur = f"{cur}\n{row}" if cur else row
        return out + ([cur] if cur else [])
    text = "\n".join(blocks)
    paras = [p.strip() for p in re.split(r"\n\s*\n|\n(?=#)", text) if p.strip()]
    out, cur = [], ""
    for p in paras:
        while len(p) > target * 1.5:  # very long paragraph: cut at a sentence boundary
            cut = p.rfind(". ", 0, target) + 1 or target
            out.append(p[:cut].strip())
            p = p[cut:].strip()
        if cur and len(cur) + len(p) > target:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{p}" if cur else p
    return out + ([cur] if cur else [])
