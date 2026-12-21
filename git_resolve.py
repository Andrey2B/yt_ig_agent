"""Решает конфликты rebase для файлов, которые пишет сам прогон (кэш оценок и посты IG).

Вызывается из шага коммита, когда `git pull --rebase` упёрся в конфликт.
  • data/cache/scores.json — объединяем словари: при совпадении ключа берём версию
    текущего прогона (она свежее);
  • data/ig_posts.txt — строки удалённой версии + новые строки текущего прогона;
  • любой другой конфликтный файл — версия текущего прогона.
Затем доводит rebase до конца. Возвращает 0, если конфликты решены.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys


def _git(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", check=check)


def _stage(n: int, path: str) -> str:
    r = _git("show", f":{n}:{path}")
    return r.stdout if r.returncode == 0 else ""


def _merge_json(path: str) -> None:
    up, mine = _stage(2, path), _stage(3, path)
    try:
        a, b = json.loads(up or "{}"), json.loads(mine or "{}")
        merged = {**a, **b} if isinstance(a, dict) and isinstance(b, dict) else b
    except json.JSONDecodeError:
        merged = json.loads(mine) if mine.strip().startswith(("{", "[")) else {}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(merged, f, ensure_ascii=False)


def _header(lines: list[str]) -> str:
    return next((l for l in lines if l.lower().startswith("# person:")), "")


def _merge_lines(path: str) -> None:
    up, mine = _stage(2, path).splitlines(), _stage(3, path).splitlines()
    if _header(up) and _header(mine) and _header(up) != _header(mine):
        # файл относится к разным людям: общий «последний» файл берём от текущего прогона;
        # посты каждого человека и так лежат в data/ig/<slug>.txt
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(mine) + "\n")
        return
    seen = set(up)
    out = list(up)
    for line in mine:
        if line.strip() and line not in seen:
            out.append(line)
            seen.add(line)
    # заголовок «# person:» берём из текущего прогона, если он есть
    header = next((l for l in mine if l.lower().startswith("# person:")), None)
    if header and not any(l.lower().startswith("# person:") for l in out):
        out.insert(0, header)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out) + "\n")


def resolve_conflicts() -> int:
    files = _git("diff", "--name-only", "--diff-filter=U").stdout.split()
    for path in files:
        if path == "data/cache/scores.json":
            _merge_json(path)
        elif path == "data/ig_posts.txt":
            _merge_lines(path)
        else:
            _git("checkout", "--theirs", "--", path)
        _git("add", "--", path)
        print(f"  · конфликт решён: {path}")
    return len(files)


def rebase_in_progress() -> bool:
    gd = _git("rev-parse", "--git-dir").stdout.strip()
    return any(os.path.isdir(os.path.join(gd, d)) for d in ("rebase-merge", "rebase-apply"))


def finish_rebase() -> bool:
    """Решает конфликты и доводит rebase до конца. True — rebase завершён."""
    for _ in range(10):
        if not rebase_in_progress():
            return True
        resolve_conflicts()
        env = dict(os.environ, GIT_EDITOR="true")
        subprocess.run(["git", "rebase", "--continue"], env=env, capture_output=True, text=True)
    return not rebase_in_progress()


if __name__ == "__main__":
    ok = finish_rebase()
    print("rebase завершён" if ok else "rebase не завершён — нужна ручная проверка")
    sys.exit(0 if ok else 1)
