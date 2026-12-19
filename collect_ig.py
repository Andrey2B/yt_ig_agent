#!/usr/bin/env python3
"""Сбор постов Instagram для облака (GitHub Actions) и для локального запуска.

В облаке (вне РФ): коды постов из выдачи Bing/RSS + ПОЛНЫЕ подписи и лайки
из embed-страниц instagram.com → data/ig_posts.txt («ссылка<TAB>текст»).
Локально (Instagram заблокирован): embed молча пропускаются, остаются подписи
из сниппетов поисковиков.

Запуск:
  python collect_ig.py --user varlamov
  python collect_ig.py --user varlamov --out data/ig_posts.txt --passes 2
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))


def _import_pkg():
    """Импорт collectors.instagram + resolver — как бы папка ни называлась."""
    try:
        from agent.collectors import instagram, resolver
        return instagram, resolver
    except ImportError:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "agent", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["agent"] = mod
        spec.loader.exec_module(mod)
        from agent.collectors import instagram, resolver
        return instagram, resolver


ig, resolver = _import_pkg()


def _ig_reachable() -> str:
    """Быстрая проверка: отвечает ли instagram.com (облако vs локальная сеть)."""
    try:
        r = requests.get("https://www.instagram.com/p/Ddoyh1NuxR-/embed/captioned/",
                         headers=ig.EMBED_HEADERS, timeout=15)
        return "да" if r.ok else f"HTTP {r.status_code}"
    except Exception as e:  # noqa: BLE001
        return f"нет ({type(e).__name__})"


def harvest(username: str, passes: int = 2) -> list[dict]:
    """Коды постов из выдачи поисковиков (все движки), несколько проходов.
    Печатает диагностику каждого запроса — по логу видно, где именно пусто."""
    codes: dict[str, dict] = {}
    dump_n = 0

    def add(posts: list[dict]) -> None:
        for pp in posts:
            codes.setdefault(pp["shortcode"], pp)

    for pass_no in range(1, passes + 1):
        for engine in ig.ENGINES:
            for q in ig._engine_queries(engine, username):
                page = ""
                for attempt in range(2):   #5xx/таймаут — повторяем один раз
                    page = ig._engine_fetch(engine, q)
                    if page:
                        break
                    st = ig.LAST_FETCH.get(engine, "")
                    if not (st.startswith("HTTP 5") or "ошибка" in st or st == ""):
                        break
                    time.sleep(2.5)
                if not page:
                    print(f"  [{pass_no}] {engine}: {ig.LAST_FETCH.get(engine, 'нет ответа')} | q={q['q']!r}")
                    continue
                dump_n += 1
                ig._dump_serp(f"gh_{engine}", dump_n, page)
                if engine == "bing_rss":
                    posts, st = ig._posts_from_rss(page, username)
                    print(f"  [{pass_no}] {engine}: {st} | q={q['q']!r}")
                    add(posts)
                else:
                    posts = ig._posts_from_page(page, username)
                    extra = ""
                    if not posts and ig.ANTIBOT_RE.search(page[:300000]):
                        extra = " · капча/антибот"
                    print(f"  [{pass_no}] {engine}: {ig.LAST_FETCH.get(engine, '?')}, "
                          f"постов={len(posts)}{extra} | {ig._page_stats(page, username)} | q={q['q']!r}")
                    add(posts)
                    for _pos, code, kind in ig._code_positions(ig._clean_page(page)):
                        codes.setdefault(code, {"shortcode": code, "kind": kind,
                                                "caption": "",
                                                "is_video": kind in ("reel", "reels")})
                time.sleep(0.4)
    posts = list(codes.values())
    for pp in posts:
        pp.setdefault("is_video", pp.get("kind") in ("reel", "reels"))
    return posts




def _dedup_by_caption(lines: list[str]) -> list[str]:
    """Одинаковая подпись под разными кодами (repost/перезалив) → одна строка.

    Ключ — нормализованные первые55 символов подписи; при коллизии остаётся
    самая длинная строка (в ней больше контекста).
    """
    out: list[str] = []
    owner: dict[str, int] = {}
    for line in lines:
        cap = line.split("\t", 1)[-1] if "\t" in line else line
        key = re.sub(r"[^\wа-яё]+", " ", cap.lower()).strip()[:55]
        if not key:
            out.append(line)
            continue
        if key not in owner:
            owner[key] = len(out)
            out.append(line)
        elif len(line) > len(out[owner[key]]):
            out[owner[key]] = line
    return out

def _line_key(line: str) -> str:
    """Ключ дедупликации: код поста из ссылки, иначе нормализованная подпись."""
    m = re.search(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(?:p|reel|tv|reels)/([A-Za-z0-9_-]{8,})", line)
    if m:
        return "code:" + m.group(1)
    text = line.split("\t", 1)[-1]
    norm = re.sub(r"[^\wа-яё]+", " ", text.lower()).strip()[:55]
    return "cap:" + (norm or text[:55])


def main() -> int:
    ap = argparse.ArgumentParser(description="Сбор постов Instagram → data/ig_posts.txt")
    ap.add_argument("--name", default="Илья Варламов",
                    help="ФИО — по нему автопоиском находится Instagram-ник (Википедия)")
    ap.add_argument("--user", default="",
                    help="username без @ (если известен; пусто → автопоиск по --name)")
    ap.add_argument("--out", default=str(ROOT / "data" / "ig_posts.txt"))
    ap.add_argument("--passes", type=int, default=2, help="сколько раз обойти поисковики")
    a = ap.parse_args()

    user = (a.user or "").strip().lstrip("@")
    if not user:
        print(f"автопоиск Instagram-ника по имени «{a.name}»...")
        try:
            found, how = resolver.find_instagram_username(a.name, [], {})
        except Exception as e:  # noqa: BLE001
            found, how = "", ""
            print(f"  ! резолвер споткнулся: {type(e).__name__}: {e}")
        if found:
            user = found
            print(f"  ✓ @{user} (источник: {how})")
        else:
            print("::error::Ник не найден по имени — заполните поле ig при запуске workflow")
            return 2

    print(f"сеть: instagram.com → {_ig_reachable()}; "
          f"движки: {', '.join(ig.ENGINES)}")
    posts = harvest(user, passes=a.passes)
    print(f"кодов из выдачи поисковиков: {len(posts)}")

    n, err = ig.enrich_posts_via_embed(posts)
    print(f"обогащено из instagram.com: {n}/{len(posts)}" + (f" (ошибка: {err})" if err else ""))

    fresh: dict[str, str] = {}
    for pp in sorted(posts, key=lambda x: x.get("published") or "", reverse=True):
        cap = (pp.get("caption") or "").strip()
        if len(cap) < 30:
            continue
        kind = "reel" if pp.get("is_video") else "p"
        url = pp.get("url") or f"https://www.instagram.com/{kind}/{pp['shortcode']}/"
        fresh[_line_key(f"{url}\t{cap}")] = f"{url}\t{cap}"

    if not fresh:
        # новые посты не пришли (движки пустые/капча) — но если сохранённый
        # файл для этого же человека есть, прогон не роняем: досье соберётся
        # на вчерашних постах, свежие догоним в следующем запуске
        outp = Path(a.out)
        saved, person_ok = 0, True
        if outp.exists():
            raw = outp.read_text(encoding="utf-8").splitlines()
            existing_person = ""
            for line in raw[:10]:
                if line.lower().startswith("# person:"):
                    existing_person = line.split(":", 1)[1].strip()
                    break
                if line.strip() and not line.startswith("#"):
                    break
            saved = sum(1 for l in raw if l.strip() and not l.startswith("#"))
            person_ok = (not existing_person
                         or existing_person.lower() == a.name.strip().lower())
        if saved and person_ok:
            print(f"⚠ новых постов нет (движки сегодня пустые) — сохранённые не трогаю: "
                  f"{saved} постов → {a.out}; прогон продолжается")
            return 0
        print("::error::Новых постов не собрано и сохранённых для этого человека нет "
              "— посмотрите диагностику выше")
        return 2

    # слияние с уже лежащим файлом: облако КОПИТ посты, а не перезаписывает их
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    merged: dict[str, str] = {}
    old_n = 0
    if out.exists():
        raw = out.read_text(encoding="utf-8").splitlines()
        existing_person = ""
        for line in raw[:10]:
            if line.lower().startswith("# person:"):
                existing_person = line.split(":", 1)[1].strip()
                break
            if line.strip() and not line.startswith("#"):
                break
        if existing_person and existing_person.lower() != a.name.strip().lower():
            print(f"⚠ файл собран для «{existing_person}», а запрос про «{a.name}» — начинаю заново")
        else:
            for line in raw:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                merged[_line_key(line)] = line
                old_n += 1
    old_keys = set(merged)
    for k, line in fresh.items():
        if k in merged:
            # один пост — оставляем более длинную подпись
            if len(line.split("\t", 1)[-1]) > len(merged[k].split("\t", 1)[-1]):
                merged[k] = line
        else:
            merged[k] = line
    merged = _dedup_by_caption(list(merged.values()))
    added = sum(1 for line in merged if _line_key(line) not in old_keys)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"# person: {a.name}\n" + "\n".join(merged) + "\n", encoding="utf-8")
    print(f"OK: новых {len(fresh)}, добавлено {added}, всего {len(merged)} постов → {out}")
    for l in list(fresh.values())[:5]:
        u, t = l.split("\t", 1)
        print(f"  · {u.split('/')[-2]:14s} {len(t):4d}х  {t[:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
