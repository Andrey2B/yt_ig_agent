"""Мелкие общие утилиты."""
from __future__ import annotations

import hashlib
import re
from typing import Iterable


def stable_id(*parts: str) -> str:
    h = hashlib.sha1("\x1f".join(p or "" for p in parts).encode("utf-8"))
    return h.hexdigest()[:12]


def norm_ws(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def slugify(text: str) -> str:
    text = (text or "").lower().strip()
    text = re.sub(r"[^\w\u0400-\u04FF]+", "-", text)
    return re.sub(r"-{2,}", "-", text).strip("-") or "person"


def chunk_text(text: str, max_chars: int = 900) -> list[str]:
    """Режем длинный текст (транскрипт, описание) на смысловые куски по предложениям."""
    text = norm_ws(text)
    if not text:
        return []
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    chunks, cur = [], ""
    for s in sentences:
        if len(cur) + len(s) + 1 <= max_chars:
            cur = (cur + " " + s).strip()
        else:
            if cur:
                chunks.append(cur)
            cur = s
    if cur:
        chunks.append(cur)
    return chunks


def uniq(seq: Iterable[str]) -> list[str]:
    seen, out = set(), []
    for x in seq:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out
