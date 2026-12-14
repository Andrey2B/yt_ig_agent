"""Генерация досье: Markdown + JSON + CSV всех оценок (для аудита фильтра)."""
from __future__ import annotations

import csv
import json
import re
from datetime import date
from pathlib import Path

from .models import Fragment, Score

TOPIC_RU = {
    "KINO": "Кино", "MUZYKA": "Музыка", "KULTURA": "Культура и книги",
    "OBSHCHESTVO": "Общество", "PROFESSIYA": "Профессия и ремесло",
    "TSENNOSTI": "Ценности и убеждения", "PERSONAL": "Личное/быт", "SHUM": "Шум",
}
TOPIC_ORDER = ["KINO", "MUZYKA", "KULTURA", "OBSHCHESTVO", "PROFESSIYA", "TSENNOSTI",
               "PERSONAL", "SHUM"]


def _fmt_date(d: str) -> str:
    d = (d or "").strip()
    if len(d) == 8 and d.isdigit():
        return f"{d[:4]}-{d[4:6]}-{d[6:]}"
    return d or "—"


def build_report(person: str, query: str, fragments: list[Fragment], scores: list[Score],
                 profiles: dict, out_dir: Path, engine: str, threshold: float,
                 keep_shum: int = 40) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    by_id = {f.id: f for f in fragments}
    scored = sorted(scores, key=lambda s: -s.score)
    relevant = [s for s in scored if s.relevant]

    # ── JSON ────────────────────────────────────────────────────────────────
    (out_dir / "dossier.json").write_text(json.dumps({
        "person": person, "query": query, "date": date.today().isoformat(),
        "engine": engine, "threshold": threshold,
        "profiles": profiles,
        "stats": {
            "fragments_total": len(fragments),
            "relevant": len(relevant),
            "noise": len(scores) - len(relevant),
            "avg_score_relevant": round(sum(s.score for s in relevant) / len(relevant), 2) if relevant else 0,
        },
        "items": [{**by_id[s.id].public_dict(), **s.to_dict()} for s in relevant],
        "noise_sample": [{**by_id[s.id].public_dict(), **s.to_dict()} for s in scored if not s.relevant][:keep_shum],
    }, ensure_ascii=False, indent=2), encoding="utf-8")

    # ── CSV всех оценок ─────────────────────────────────────────────────────
    with (out_dir / "scores.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "source", "platform", "kind", "published", "score", "topic",
                    "relevant", "reason", "summary", "url", "text"])
        for s in scored:
            f = by_id[s.id]
            w.writerow([s.id, f.source, f.platform, f.kind, _fmt_date(f.published),
                        s.score, s.topic, int(s.relevant), s.reason, s.summary, f.url,
                        f.text[:500].replace("\n", " ")])

    # ── Markdown ────────────────────────────────────────────────────────────
    L: list[str] = []
    L.append(f"# Досье: {person}\n")
    L.append(f"**Запрос:** {query}  \n**Дата сборки:** {date.today().isoformat()}  \n"
             f"**Движок оценки:** `{engine}` · порог релевантности: {threshold}/10\n")

    ig = profiles.get("instagram") or {}
    yt = profiles.get("youtube") or {}
    if ig or yt:
        L.append("## Профили\n")
        if ig:
            L.append(f"- **Instagram:** [{ig.get('username')}]({ig.get('url', '')}) — "
                     f"{ig.get('full_name', '')}; подписчиков: {ig.get('followers', '—')}; "
                     f"постов: {ig.get('posts_count', '—')}")
            if ig.get("bio"):
                L.append(f"  - Био: «{ig.get('bio')}»")
        if yt:
            L.append(f"- **YouTube:** обработано видео: {yt.get('videos', 0)}; "
                     f"с субтитрами: {yt.get('with_subs', 0)}")
        L.append("")

    L.append("## Сводка\n")
    L.append("| Показатель | Значение |\n|---|---|")
    L.append(f"| Всего фрагментов оценено | {len(fragments)} |")
    L.append(f"| Прошли фильтр | **{len(relevant)}** ({_pct(len(relevant), len(fragments))}) |")
    L.append(f"| Отсеяно как шум | {len(scores) - len(relevant)} ({_pct(len(scores) - len(relevant), len(fragments))}) |")
    if relevant:
        L.append(f"| Средний балл значимых | {sum(s.score for s in relevant)/len(relevant):.1f}/10 |")
    L.append("")

    if not relevant:
        L.append("> Содержательных фрагментов не найдено. Проверьте, что контент доступен "
                 "(VPN/cookies для Instagram, субтитры для YouTube), или снизьте порог в config.yaml.\n")

    by_topic: dict[str, list[Score]] = {}
    for s in relevant:
        by_topic.setdefault(s.topic, []).append(s)
    if by_topic:
        L.append("### Распределение по темам\n")
        for t in TOPIC_ORDER:
            if t in by_topic:
                n = len(by_topic[t])
                L.append(f"- **{TOPIC_RU[t]}** (`{t}`): {n} — {'█' * n}")
        L.append("")

    for t in TOPIC_ORDER:
        if t not in by_topic:
            continue
        L.append(f"## {TOPIC_RU[t]}\n")
        for s in by_topic[t]:
            f = by_id[s.id]
            L.append(f"### [{s.score:g}/10] {s.summary or f.title or 'Без заголовка'}\n")
            quar = f.text.strip().replace("\n", " ")
            quote = quar if len(quar) <= 700 else quar[:700].rsplit(" ", 1)[0] + "…"
            L.append(f"> {quote}\n")
            src = f"[{f.platform}]" + (f" {f.title}" if f.title else "")
            L.append(f"- Источник: [{src}]({f.url}) · {f.author or '—'} · {_fmt_date(f.published)} · тип: {f.kind}")
            warn = " ⚠ оценено правилами (LLM не ответила)" if "fallback" in (s.engine or "") else ""
            L.append(f"- Оценка: {s.score}/10 — {s.reason or '—'}" +
                     (f" · теги: {', '.join(s.tags)}" if s.tags else "") + warn)
            L.append("")

    noise = [s for s in scored if not s.relevant][:keep_shum]
    if noise:
        L.append("## Что отсеяно (аудит)\n")
        L.append("| Балл | Тема | Причина | Движок | Фрагмент | Источник |\n|---|---|---|---|---|---|")
        for s in noise:
            f = by_id[s.id]
            t = re.sub(r"\s+", " ", (f.text or ""))[:70].replace("|", "\\|")
            L.append(f"| {s.score:g} | `{s.topic}` | {s.reason[:60]} | {s.engine} | {t}… | [{f.platform}]({f.url}) |")
        L.append("")

    text = "\n".join(L)
    (out_dir / "dossier.md").write_text(text, encoding="utf-8")
    return out_dir / "dossier.md"


def build_audit(person: str, query: str, fragments: list[Fragment], scores: list[Score],
                out_dir: Path, engine: str, threshold: float) -> Path:
    """Отдельный файл аудита: ВСЁ отсеянное и ВСЁ сохранённое, с причиной и движком.

    Смысл — проверить фильтр глазами: не улетело ли ценное в шум и не просочился ли мусор.
    В отличие от таблицы в dossier.md, здесь списки полные (без обрезки keep_shum_examples)
    и с полным текстом фрагмента.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    by_id = {f.id: f for f in fragments}
    scored = sorted(scores, key=lambda s: -s.score)
    saved = [s for s in scored if s.relevant]
    dropped = [s for s in scored if not s.relevant]

    def _pct(a: int, b: int) -> str:
        return f"{a / b * 100:.1f}%" if b else "0%"

    def _block(s: Score, mark: str) -> list[str]:
        f = by_id[s.id]
        body = re.sub(r"\s+", " ", f.text or "").strip()
        lines = [
            f"### {mark} Блок `{f.id}` — балл {s.score:g}/10 · тема `{s.topic}` · движок `{s.engine}`",
            f"- Причина: {s.reason or '—'}" + (f" · теги: {', '.join(s.tags)}" if s.tags else ""),
            f"- Источник: [{f.platform}]({f.url})" + (f" · {f.title}" if f.title else "") +
            (f" · {f.author}" if f.author else "") + f" · {_fmt_date(f.published)} · тип: {f.kind}",
            f"> {body}",
            "",
        ]
        return lines

    L: list[str] = [
        f"# Аудит фильтрации: {person}",
        f"**Запрос:** {query}  ",
        f"**Дата:** {date.today().isoformat()}  ",
        f"**Движок:** `{engine}` · порог: {threshold}/10",
        "",
        f"- Всего фрагментов: **{len(fragments)}**",
        f"- Сохранено (сигнал): **{len(saved)}** ({_pct(len(saved), len(fragments))})",
        f"- Отсеяно (шум): **{len(dropped)}** ({_pct(len(dropped), len(fragments))})",
        "",
        "---",
        "",
        "## ОТСЕЯННЫЙ МАТЕРИАЛ (проверка: не удалили ли нужное?)",
        "Ниже — всё, что фильтр выбросил. Проверьте, нет ли среди этого ценных мыслей.",
        "",
    ]
    for s in dropped:
        L.extend(_block(s, "❌"))

    L.extend([
        "---",
        "",
        "## СОХРАНЁННЫЙ МАТЕРИАЛ (проверка: не просочился ли мусор?)",
        "Ниже — всё, что попало в досье.",
        "",
    ])
    for s in saved:
        L.extend(_block(s, "✅"))

    path = out_dir / "AUDIT.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path


def _pct(a: int, b: int) -> str:
    return f"{a / b * 100:.0f}%" if b else "0%"
