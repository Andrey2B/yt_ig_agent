"""Импорт YouTube, собранного локально (collect_yt.py) → WebItem/Fragment.

Зачем: YouTube и Invidious режут IP датацентров (GitHub Actions), а домашняя сеть
работает. Поэтому сбор YouTube делается локально и кладётся в data/yt/<slug>.json,
а облачный прогон читает этот файл вместо собственного поиска по YouTube.
"""
from __future__ import annotations

import json
from pathlib import Path

from ..core.models import Fragment, WebItem


def load_yt_file(path: str, person: str) -> tuple[list[WebItem], list[Fragment], str, bool]:
    """Возвращает (видео, фрагменты, пояснение, ok). ok=False — файл не подходит."""
    p = Path(path)
    if not p.exists():
        return [], [], "файла нет", False
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        return [], [], f"файл не читается: {str(e)[:80]}", False
    saved_person = (data.get("person") or "").strip()
    if saved_person.lower() != (person or "").strip().lower():
        return [], [], f"файл собран для «{saved_person}», а запрос про «{person}»", False
    try:
        items = [WebItem(**x) for x in data.get("items", [])]
        frags = [Fragment(**x) for x in data.get("fragments", [])]
    except TypeError as e:
        return [], [], f"формат файла не совпадает: {str(e)[:80]}", False
    note = f"собрано {data.get('collected_at', '?')}, видео {len(items)}, фрагментов {len(frags)}"
    return items, frags, note, True
