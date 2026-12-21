#!/usr/bin/env python3
"""Агент-досье: собирает публичный контент (YouTube + Instagram) и фильтрует
содержательное от бытового.

Примеры:
  python main.py --name "Иван Петров" --ig ivan_petrov --yt "Иван Петров интервью"
  python main.py --name "Иван Петров" --ig-url https://instagram.com/ivan_petrov --yt-url https://youtube.com/watch?v=...
  python main.py --name "Иван Петров" --import-ig data/ig_posts.txt --yt-file data/transcript.txt --yt-url https://youtube.com/watch?v=...
  python main.py --demo            # прогон фильтра на демо-данных без сети
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))  # чтобы работал `python main.py` из любой папки

def _import_pkg():
    """Импорт пакета из этой папки — как бы она ни называлась (agent / statan / dossier_agent)."""
    try:
        from agent.collectors import instagram, youtube            # noqa: F401
        return instagram, youtube
    except ImportError:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "agent", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["agent"] = mod
        spec.loader.exec_module(mod)
        from agent.collectors import instagram, youtube            # noqa: F401
        return instagram, youtube

ig_mod, yt_mod = _import_pkg()
from agent.collectors import resolver as ig_resolver
from agent.core.filter import filter_fragments
from agent.core.llm import LLMError, build_llm
from agent.core.models import Fragment
from agent.core.report import build_audit, build_report
from agent.core.utils import slugify


def load_cfg(path: str | None) -> dict:
    p = Path(path) if path else ROOT / "config.yaml"
    return yaml.safe_load(p.read_text(encoding="utf-8"))


def load_demo() -> tuple[list[Fragment], dict]:
    import json
    data = json.loads((ROOT / "data" / "demo" / "fragments.json").read_text(encoding="utf-8"))
    frags = [Fragment(**x) for x in data["fragments"]]
    return frags, data.get("profiles", {})


def main() -> int:
    ap = argparse.ArgumentParser(description="Персональное досье из открытых источников")
    ap.add_argument("--name", help="Имя и фамилия человека")
    ap.add_argument("--query", help="Поисковый запрос для YouTube (по умолчанию: имя + слово интервью)")
    ap.add_argument("--ig", help="Instagram username без @ (если не указан — ищется автоматически по имени)")
    ap.add_argument("--no-ig", action="store_true", help="Не искать и не собирать Instagram")
    ap.add_argument("--no-yt", action="store_true", help="Не собирать YouTube (только Instagram)")
    ap.add_argument("--ig-url", help="Ссылка на Instagram-профиль")
    ap.add_argument("--yt", help="Поисковый запрос YouTube (переопределяет --query)")
    ap.add_argument("--yt-url", help="Ссылка на конкретное видео/канал YouTube")
    ap.add_argument("--import-yt", dest="import_yt",
                    help="Файл YouTube, собранный локально (collect_yt.py). Если подходит — поиск YouTube пропускается")
    ap.add_argument("--import-ig", dest="import_ig",
                    help="Файл с постами Instagram вручную: строки «ссылка<TAB>текст» или просто текст")
    ap.add_argument("--yt-file", dest="yt_file", help="Файл с транскриптом видео (в паре с --yt-url)")
    ap.add_argument("--demo", action="store_true", help="Прогон на демо-данных, без сети")
    ap.add_argument("--rules-only", action="store_true",
                    help="Аварийный режим: фильтр без LLM (эвристики). Обычно НЕ нужен")
    ap.add_argument("--no-rules-fallback", action="store_true",
                    help="Запретить откат на правила: если LLM недоступна — падать с ошибкой")
    ap.add_argument("--threshold", type=float, help="Порог релевантности (переопределяет config)")
    ap.add_argument("--provider", help="Провайдер LLM: ollama | gigachat | openai_compatible")
    ap.add_argument("--model", help="Модель Ollama, напр. llama3.1:8b (переопределяет config)")
    ap.add_argument("--config", help="Путь к config.yaml")
    ap.add_argument("--out", help="Папка вывода")
    args = ap.parse_args()

    cfg = load_cfg(args.config)
    if args.threshold is not None:
        cfg.setdefault("filter", {})["threshold"] = args.threshold
    if args.model:
        cfg.setdefault("llm", {}).setdefault("ollama", {})["model"] = args.model
    threshold = float(cfg.get("filter", {}).get("threshold", 6.0))

    if not args.demo and not args.name:
        ap.error("Укажите --name (или запустите --demo)")

    person = args.name or "Демо-персона"
    full_query = args.yt or args.query or f"{person} интервью"
    parts: list[Fragment] = []
    profiles: dict = {}

    if args.demo:
        print("▶ Демо-режим: данные локальные, сеть не используется")
        parts, profiles = load_demo()
        full_query = args.query or "демо-прогон фильтра"
    else:
        yt_items: list = []
        if not args.no_yt:
            yt_loaded = False
            yt_frags: list = []
            if args.import_yt:
                from agent.collectors.yt_import import load_yt_file
                li, lf, note, ok = load_yt_file(args.import_yt, person)
                if ok:
                    yt_items, yt_frags = li, lf
                    yt_loaded = True
                    print(f"▶ YouTube: локальный сбор из {args.import_yt} ({note}) — поиск пропущен")
                elif Path(args.import_yt).exists():
                    print(f"  ~ {args.import_yt}: {note} — YouTube для этого человека пропущен")
            if not yt_loaded and args.import_yt:
                # облако YouTube не ищет: видео готовит локальный collect_yt.py
                print("▶ YouTube: локального файла для этого человека нет — YouTube пропущен")
            elif not yt_loaded:
                print(f"▶ YouTube: сбор по запросу «{full_query}»")
                manual_t = Path(args.yt_file).read_text(encoding="utf-8") if args.yt_file else None
                yt_items, yt_frags = yt_mod.collect_youtube(
                    person, full_query, cfg, url=args.yt_url, manual_transcript=manual_t)
            parts.extend(yt_frags)
            profiles["youtube"] = {
                "videos": len(yt_items),
                "with_subs": len({f.meta.get("video_id") for f in yt_frags if f.kind in ("transcript", "answer")}),
                "items": [{"url": i.url, "title": i.title, "author": i.author} for i in yt_items],
            }

        username = ig_mod.resolve_username(cfg, args.ig or "", args.ig_url or "")
        auto_ig = False
        imported = False
        if args.import_ig:
            if Path(args.import_ig).exists():
                hdr = ig_mod.import_person_header(args.import_ig)
                if hdr and person and hdr.strip().lower() != person.strip().lower():
                    print(f"  ~ файл {args.import_ig} собран для «{hdr}», а запрос про «{person}» — импорт пропущен")
                else:
                    print(f"▶ Instagram: ручной импорт из {args.import_ig}")
                    ig_frags = ig_mod.import_instagram_file(person, args.import_ig, username)
                    parts.extend(ig_frags)
                    profiles["instagram"] = {"username": username or "import", "posts_count": len(ig_frags),
                                             "full_name": person, "url": f"https://www.instagram.com/{username}/" if username else ""}
                    imported = True
            else:
                print(f"  ~ файл {args.import_ig} не найден — собираю обычным путём")
        if not username and not imported and not args.no_ig:
            print(f"▶ Instagram: автопоиск профиля по имени «{person}»...")
            try:
                found, how = ig_resolver.find_instagram_username(person, yt_items, cfg)
            except Exception as e:  # noqa: BLE001
                found, how = "", ""
                print(f"  ! автопоиск Instagram споткнулся: {str(e)[:100]}")
            cands = ig_resolver.describe_candidates() if hasattr(ig_resolver, "describe_candidates") else ""
            if cands:
                print(f"  · кандидаты: {cands}")
            if found:
                username, auto_ig = found, True
                print(f"  ✓ найден профиль @{username} (источник: {how})")
            else:
                print("  ~ профиль не найден автоматически (ник не совпал с именем или поисковики/Википедия "
                      "не дали ссылок); укажите ник вручную: --ig ник")
        if not imported and username:
            print(f"▶ Instagram: сбор @{username}" + (" (автоопределён, проверяю)" if auto_ig else ""))
            prof, ig_items, ig_frags = ig_mod.collect_instagram(person, username, cfg)
            parts.extend(ig_frags)
            if ig_frags:
                profiles["instagram"] = {**(prof or {"username": username}), "resolved_by": "auto" if auto_ig else "user"}
            else:
                # профиль не подтвердился (нет доступа/не тот ник) — пробуем ручной импорт, если он рядом
                imp = Path(args.import_ig) if args.import_ig else None
                profiles["instagram"] = {"username": username, "status": "посты не собраны",
                                         "hint": "Bing/DDG-сниппеты не дали постов; варианты: VPN (+ IG_COOKIES) "
                                                 "или ручной импорт --import-ig"}
                if args.import_ig:
                    ig_frags = ig_mod.import_instagram_file(person, args.import_ig, username)
                    parts.extend(ig_frags)
                    profiles["instagram"] = {"username": username or "import", "posts_count": len(ig_frags),
                                             "full_name": person, "resolved_by": "manual_import"}

    if not parts:
        # Ничего не собрали — всё равно пишем отчёт: видно, что нашлось (профили) и чего не хватило
        out_dir = Path(args.out) if args.out else ROOT / cfg.get("storage", {}).get("dir", "data") / "out" / slugify(person)
        md = build_report(person, full_query, [], [], profiles, out_dir, "нет данных", threshold, 0)
        build_audit(person, full_query, [], [], out_dir, "нет данных", threshold)
        print("✖ Данных не собрано — отчёт с диагностикой всё равно сохранён:")
        print(f"  · {md}")
        print("  Частые причины: YouTube просит cookies (YT_COOKIES) или у видео нет субтитров; "
              "Instagram недоступен без VPN+cookies (IG_PROXY / IG_COOKIES).")
        return 1

    print(f"▶ Собрано фрагментов: {len(parts)}. Запускаю фильтр (порог {threshold})...")
    llm = None if args.rules_only else _try_llm(cfg, args.provider)
    allow_fb = not args.no_rules_fallback and bool(cfg.get("filter", {}).get("allow_rules_fallback", True))
    if llm is None and not args.rules_only:
        if not allow_fb:
            print("✖ LLM недоступна, а фолбэк на правила запрещён (--no-rules-fallback). "
                  "Запустите `ollama serve` и повторите.")
            return 2
        print("  ! LLM недоступна — работаю на эвристиках (аварийный фолбэк).")
    try:
        scores, engine = filter_fragments(parts, cfg, llm, allow_rules_fallback=allow_fb)
    except LLMError as e:
        print(f"✖ {e}")
        return 2
    rel = sum(1 for s in scores if s.relevant)
    print(f"▶ Оценка завершена ({engine}): значимых {rel} из {len(scores)}")

    out_dir = Path(args.out) if args.out else ROOT / cfg.get("storage", {}).get("dir", "data") / "out" / slugify(person)
    md = build_report(person, full_query, parts, scores, profiles, out_dir, engine, threshold,
                      int(cfg.get("filter", {}).get("keep_shum_examples", 40)))
    audit = build_audit(person, full_query, parts, scores, out_dir, engine, threshold)
    print(f"✔ Готово: {md}")
    print(f"  · {out_dir / 'dossier.json'}")
    print(f"  · {audit} (полный аудит: всё отсеянное и всё сохранённое)")
    print(f"  · {out_dir / 'scores.csv'} (все оценки, для аудита фильтра)")
    return 0


def _try_llm(cfg: dict, provider: str | None):
    try:
        llm = build_llm(cfg, provider)
    except LLMError as e:
        print(f"  ! {e}")
        cfg["_llm_error"] = str(e)[:160]  # причина попадёт в строку движка досье
        return None
    # пинг: жёсткая ошибка (ключ/запрос) = нет смысла продолжать;
    # временная (429/5xx/обрыв) — идём в основной прогон, там будут повторы
    try:
        llm.chat([{"role": "user", "content": "ping"}], max_tokens=10)
        return llm
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        if any(k in msg for k in ("401", "403", "отказала", "400")):
            print(f"  ! LLM отклонила ключ или запрос: {e}")
            cfg["_llm_error"] = f"пинг: {msg[:140]}"
            return None
        print(f"  ! Пинг не прошёл ({msg[:90]}) — попробую в основном проходе")
        return llm


if __name__ == "__main__":
    raise SystemExit(main())
