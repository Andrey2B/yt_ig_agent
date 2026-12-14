"""Модель данных: один Fragment = один оцениваемый кусок контента."""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any


@dataclass
class Fragment:
    id: str
    source: str            # youtube | instagram | file
    person: str
    platform: str
    url: str
    title: str = ""
    author: str = ""       # канал / аккаунт
    published: str = ""
    kind: str = "post"     # post | caption | comment | transcript | answer | description
    text: str = ""
    meta: dict[str, Any] = field(default_factory=dict)

    def public_dict(self) -> dict:
        return asdict(self)


@dataclass
class Score:
    id: str
    relevant: bool
    score: float
    topic: str             # KINO | MUZYKA | KULTURA | OBSHCHESTVO | PROFESSIYA | TSENNOSTI | PERSONAL | SHUM
    reason: str = ""
    tags: list[str] = field(default_factory=list)
    summary: str = ""
    engine: str = ""       # llm | rules | llm-fallback-rules

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class WebItem:
    """Что нашли в вебе (Instagram-посты через web_profile_info, YouTube-видео)."""
    platform: str
    url: str
    title: str = ""
    author: str = ""
    published: str = ""
    text: str = ""
    meta: dict[str, Any] = field(default_factory=dict)
