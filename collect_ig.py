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
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))


def _import_ig():
    """Импорт collectors.instagram — как бы папка ни называлась."""
    try:
        from agent.collectors import instagram
        return instagram
    except ImportError:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "agent", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules["agent"] = mod
        spec.loader.exec_module(mod)
        from agent.collectors import instagram
        return instagram


ig = _import_ig()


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
                page = ig._engine_fetch(engine, q)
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


def main() -> int:
    ap = argparse.ArgumentParser(description="Сбор постов Instagram → data/ig_posts.txt")
    ap.add_argument("--user", default="varlamov", help="username без @")
    ap.add_argument("--out", default=str(ROOT / "data" / "ig_posts.txt"))
    ap.add_argument("--passes", type=int, default=2, help="сколько раз обойти поисковики")
    a = ap.parse_args()

    print(f"сеть: instagram.com → {'отвечает' if _ig_reachable() else 'недоступен'}; "
          f"движки: {', '.join(ig.ENGINES)}")
    posts = harvest(a.user, passes=a.passes)
    print(f"кодов из выдачи поисковиков: {len(posts)}")

    n, err = ig.enrich_posts_via_embed(posts)
    print(f"обогащено из instagram.com: {n}/{len(posts)}" + (f" (ошибка: {err})" if err else ""))

    lines = []
    for pp in sorted(posts, key=lambda x: x.get("published") or "", reverse=True):
        cap = (pp.get("caption") or "").strip()
        if len(cap) < 30:
            continue
        kind = "reel" if pp.get("is_video") else "p"
        url = pp.get("url") or f"https://www.instagram.com/{kind}/{pp['shortcode']}/"
        lines.append(f"{url}\t{cap}")

    if not lines:
        print("::error::Постов не собрано — посмотрите диагностику выше")
        return 2

    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"OK: {len(lines)} постов → {out}")
    for l in lines[:5]:
        u, t = l.split("\t", 1)
        print(f"  · {u.split('/')[-2]:14s} {len(t):4d}х  {t[:60]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
