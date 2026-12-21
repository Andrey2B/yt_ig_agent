"""Локальный сбор YouTube → data/yt/<slug>.json (облачное досье подхватит этот файл).

Запускать на домашнем компьютере, где YouTube и yt-dlp работают:
    python collect_yt.py --name "Илья Варламов"            # сбор + коммит и push в GitHub
    python collect_yt.py --name "Илья Варламов" --no-push  # только локальный файл
    python collect_yt.py --name "..." --yt-url https://youtube.com/@канал

Пуш работает, если папка проекта — git-клон репозитория с правом записи.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import main as M  # тот же пакет и те же загрузчики, что у досье

ROOT = M.ROOT


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def push_file(path: Path, person: str) -> bool:
    if _git("rev-parse", "--is-inside-work-tree").returncode != 0:
        print("✖ папка не git-репозиторий — push пропущен. Загрузите файл вручную: " + str(path))
        return False
    _git("add", str(path))
    if _git("diff", "--cached", "--quiet").returncode == 0:
        print("  · файл не изменился — коммит не нужен")
        return True
    today = dt.date.today().isoformat()
    _git("commit", "-m", f"yt: локальный сбор YouTube для «{person}» ({today})")
    for i in range(1, 4):
        if _git("push").returncode == 0:
            print("✔ запушено в GitHub")
            return True
        if _git("pull", "--rebase", "--autostash", "origin", "main").returncode != 0:
            # конфликт (например, одновременный облачный прогон) — решаем кэш/посты сами
            subprocess.run([sys.executable, str(ROOT / "git_resolve.py")], cwd=str(ROOT))
    print("✖ push не прошёл после 3 попыток — проверьте git и права доступа")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description="Локальный сбор YouTube для облачного досье")
    ap.add_argument("--name", required=True, help="Имя и фамилия человека")
    ap.add_argument("--query", help="Поисковый запрос (по умолчанию «<имя> интервью»)")
    ap.add_argument("--yt-url", dest="yt_url", help="Конкретное видео/канал")
    ap.add_argument("--out", help="Куда писать (по умолчанию data/yt/<slug>.json)")
    ap.add_argument("--config", help="Путь к config.yaml")
    ap.add_argument("--no-push", dest="no_push", action="store_true",
                    help="Не коммитить и не пушить в GitHub (по умолчанию пушится)")
    args = ap.parse_args()

    cfg = M.load_cfg(args.config)
    query = args.query or f"{args.name} интервью"
    print(f"▶ Локальный сбор YouTube: «{query}»")
    items, frags = M.yt_mod.collect_youtube(args.name, query, cfg, url=args.yt_url)

    out = Path(args.out) if args.out else ROOT / "data" / "yt" / f"{M.slugify(args.name)}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "person": args.name,
        "query": query,
        "collected_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "items": [asdict(i) for i in items],
        "fragments": [asdict(f) for f in frags],
    }
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    with_text = sum(1 for f in frags if f.kind in ("transcript", "answer"))
    print(f"✔ {out}: видео {len(items)}, фрагментов {len(frags)}, с текстом интервью {with_text}")
    if not args.no_push:
        push_file(out, args.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
