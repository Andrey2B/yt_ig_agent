"""Метрика тем на золотом наборе: три источника против eval/gold.jsonl.

  1) dossier4 — темы, которые выдал текущий пайплайн (досье-4);
  2) st      — аргмакс косинуса к фразам тем (core/topics.py);
  3) rules   — ключевые слова (core/filter.py TOPIC_KEYWORDS).

Запуск из корня проекта:  python eval/topics_eval.py
После правки фраз/промпта — просто перезапусти и сравни accuracy.
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.filter import TOPIC_KEYWORDS          # noqa: E402
from core.topics import TOPIC_PHRASES, _embed   # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))


def _load():
    gold = {}
    for line in open(os.path.join(HERE, "gold.jsonl"), encoding="utf-8"):
        r = json.loads(line)
        gold[r["eid"]] = r["gold"]
    rows = {}
    for line in open(os.path.join(HERE, "dossier4_topics.jsonl"), encoding="utf-8"):
        r = json.loads(line)
        if r["eid"] in gold:
            rows[r["eid"]] = r
    return rows, gold


def pred_rules(text: str) -> str:
    low = (text or "").lower()
    topic, best = "SHUM", 0
    for t, kw in TOPIC_KEYWORDS.items():
        hits = len(re.findall(kw, low, flags=re.IGNORECASE))
        if hits > best:
            topic, best = t, hits
    return topic


def pred_st(texts: list[str]) -> list[str]:
    prof, vecs, _ = _embed(TOPIC_PHRASES, texts, {})
    out = []
    for v in vecs:
        if v is None or len(v) == 0:
            out.append("SHUM")
            continue
        sims = {t: max((_dot(v, p) for p in pv), default=0.0)
                for t, pv in prof.items()}
        out.append(max(sims, key=sims.get))
    return out


def _dot(a, b):
    try:
        import numpy as np
        return float(np.dot(a, b))
    except Exception:
        return sum(x * y for x, y in zip(a, b))


def report(name: str, preds: dict, gold: dict):
    ids = sorted(gold)
    ok = sum(1 for i in ids if preds.get(i) == gold[i])
    acc = ok / len(ids)
    print(f"\n── {name}: accuracy {acc:.1%} ({ok}/{len(ids)})")
    conf = Counter((gold[i], preds.get(i)) for i in ids if preds.get(i) != gold[i])
    for (g, p), n in conf.most_common(8):
        print(f"   путаница: gold {g:11} → предсказ {p:11} ×{n}")
    return acc


def extract_dossier(path: str) -> list[dict]:
    """Парсит dossier.md: секции «## Тема» + «### [N/10] ...» и таблицу аудита."""
    import re as _re
    SEC = {"Кино": "KINO", "Музыка": "MUZYKA", "Культура и книги": "KULTURA",
           "Общество": "OBSHCHESTVO", "Профессия и ремесло": "PROFESSIYA",
           "Ценности и убеждения": "TSENNOSTI"}
    src = open(path, encoding="utf-8").read()
    items, cur, lines, i = [], None, src.splitlines(), 0
    while i < len(lines):
        ln = lines[i]
        if ln.startswith("## ") and not ln.startswith("## Что"):
            cur = SEC.get(ln[3:].strip())
        m = _re.match(r"^### \[(\d+(?:\.\d+)?)/10\]", ln)
        if m and cur:
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            quote = []
            while j < len(lines) and (lines[j].startswith("> ") or lines[j] == ">"):
                quote.append(lines[j].lstrip("> ").strip())
                j += 1
            text = " ".join(quote).strip()
            if text:
                items.append({"topic": cur, "text": text[:700]})
            i = j
            continue
        i += 1
    for m in _re.finditer(
            r"^\| (\d+(?:\.\d+)?) \| `([A-Z]+)` \| ([^|]*)\| [^|]*\| ([^|]*)\|",
            src, _re.M):
        sc, tp, _, frag = m.groups()
        frag = frag.strip()
        if frag and not frag.startswith("["):
            items.append({"topic": tp, "text": frag[:700]})
    return items


def _norm(t: str) -> str:
    return " ".join((t or "").split()).lower()[:400]


def report_dossier(path: str):
    """Считает accuracy НОВОГО досье против золотого набора (по совпадению текстов)."""
    rows, gold = _load()
    by_text = {_norm(rows[e]["text"]): g for e, g in gold.items()}
    items = extract_dossier(path)
    matched, ok = 0, 0
    for it in items:
        g = by_text.get(_norm(it["text"]))
        if g is None:
            continue
        matched += 1
        ok += 1 if it["topic"] == g else 0
    cov = len({k for k in by_text if any(_norm(i["text"]) == k for i in items)})
    acc = ok / matched if matched else 0.0
    print(f"\n── {path}")
    print(f"   accuracy {acc:.1%} ({ok}/{matched}) | покрытие золота: {cov}/{len(gold)}")
    return acc


def main():
    if "--dossier" in sys.argv:
        report_dossier(sys.argv[sys.argv.index("--dossier") + 1])
        return
    rows, gold = _load()
    ids = sorted(gold)
    texts = [rows[i]["text"] for i in ids]

    a1 = report("темы досье-4 (текущий пайплайн)",
                {i: rows[i]["topic_dossier"] for i in ids}, gold)
    a2 = report("правила (ключевые слова)", {i: pred_rules(rows[i]["text"]) for i in ids}, gold)
    st_preds = pred_st(texts)
    a3 = report("ST-семантика (аргмакс по фразам)", dict(zip(ids, st_preds)), gold)
    print(f"\nИТОГО: dossier4={a1:.1%} | rules={a2:.1%} | st={a3:.1%}")


if __name__ == "__main__":
    main()
