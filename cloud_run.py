#!/usr/bin/env python3
"""Локальный триггер облачного прогона: имя → GitHub Actions → ждём → досье.

Запуск (обычно из Запуск.bat):
  python cloud_run.py --name "Илья Варламов" [--ig varlamov]

Один раз потребуется GitHub-токен (классический, scope repo): страница создания
откроется сама, токен вставляется в это окно и сохраняется в ~/.dossier_agent_gh.token.
Дальше bat только спрашивает имя и ник.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

REPO_DEFAULT = "Andrey2B/yt_ig_agent"
TOKEN_FILE = Path.home() / ".dossier_agent_gh.token"
API = "https://api.github.com"
WORKFLOW = "dossier.yml"
RUN_TIMEOUT = 100 * 60       # облако: сбор + YouTube + LLM (первый прогон >55 мин)
POLL_EVERY = 15


def _req(url: str, token: str, data: bytes | None = None, method: str | None = None,
         accept: str = "application/vnd.github+json"):
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", accept)
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        if not body:
            return {}
        if "json" in (resp.headers.get("Content-Type") or ""):
            return json.loads(body)
        return body.decode("utf-8", "replace")


def _http_error_text(e: urllib.error.HTTPError) -> str:
    try:
        detail = e.read().decode("utf-8", "replace")[:300]
    except Exception:  # noqa: BLE001
        detail = ""
    return f"HTTP {e.code} {detail}"


def get_token() -> str:
    """Токен один раз: либо из файла, либо ввод с экрана (страница откроется сама)."""
    if TOKEN_FILE.exists():
        tok = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if tok:
            return tok
    print("Нужен GitHub-токен — один раз, чтобы отправлять прогоны отсюда.")
    print("1) Сейчас откроется github.com → Settings → Tokens (галочка repo уже стоит) → Generate token.")
    print("2) Скопируй токен (ghp_...) и вставь в это окно.")
    try:
        import webbrowser
        webbrowser.open("https://github.com/settings/tokens/new?scopes=repo&description=dossier-agent")
    except Exception:  # noqa: BLE001
        print("   Открой вручную: https://github.com/settings/tokens/new?scopes=repo")
    for _ in range(3):
        try:
            tok = input("Вставь токен и нажми Enter: ").strip()
        except EOFError:
            tok = ""
        if not tok:
            print("Пусто. Ещё раз (или Ctrl+C — выход).")
            continue
        try:
            _req(f"{API}/user", tok)
        except urllib.error.HTTPError as e:
            print(f"Токен не принят ({_http_error_text(e)}) — проверь, что при создании стояла галочка repo.")
            continue
        TOKEN_FILE.write_text(tok + "\n", encoding="utf-8")
        try:
            TOKEN_FILE.chmod(0o600)
        except Exception:  # noqa: BLE001
            pass
        print(f"Токен сохранён: {TOKEN_FILE} — больше не спрошу.")
        return tok
    raise SystemExit("без токена облачный запуск невозможен (Ctrl+C = отмена)")


def dispatch(repo: str, token: str, name: str, ig: str) -> None:
    payload = json.dumps({"ref": "main", "inputs": {"name": name, "ig": ig}}).encode("utf-8")
    url = f"{API}/repos/{repo}/actions/workflows/{WORKFLOW}/dispatches"
    try:
        _req(url, token, data=payload, method="POST")
    except urllib.error.HTTPError as e:
        msg = _http_error_text(e)
        if e.code == 404:
            raise SystemExit(
                "Workflow не найден (404): залей ВСЮ папку проекта поверх репозитория —\n"
                "в репозитории должен появиться файл .github/workflows/dossier.yml") from e
        if e.code == 401:
            raise SystemExit("GitHub отклонил токен (401) — удали ~/.dossier_agent_gh.token "
                             "и запусти снова, чтобы ввести новый.") from e
        raise SystemExit(f"Не удалось отправить прогон: {msg}") from e


def wait_run(repo: str, token: str, since: str) -> bool:
    """Ждём появления свежего запуска dossier и его завершения."""
    list_url = f"{API}/repos/{repo}/actions/runs?per_page=15&event=workflow_dispatch"
    deadline = time.time() + RUN_TIMEOUT
    run_id = None
    while time.time() < deadline and run_id is None:
        try:
            runs = _req(list_url, token).get("workflow_runs", [])
        except urllib.error.HTTPError as e:
            raise SystemExit(f"Не удалось получить список запусков: {_http_error_text(e)}") from e
        for run in runs:
            if run.get("name") == "dossier" and (run.get("created_at") or "") >= since:
                run_id = run["id"]
                break
        if run_id is None:
            print(".", end="", flush=True)
            time.sleep(5)
    if run_id is None:
        raise SystemExit("Запуск не появился за 5 минут — открой "
                         f"https://github.com/{repo}/actions и посмотри вручную.")

    last = ""
    while time.time() < deadline:
        run = _req(f"{API}/repos/{repo}/actions/runs/{run_id}", token)
        status = run.get("status", "")
        conclusion = run.get("conclusion") or ""
        line = status + (f" / {conclusion}" if conclusion else "")
        if line != last:
            print(f"\n  прогон в облаке: {line}", flush=True)
            last = line
        if status == "completed":
            if conclusion == "success":
                return True
            raise SystemExit(
                f"Прогон в облаке завершился: {conclusion}.\n"
                f"Журнал: {run.get('html_url', '')}")
        time.sleep(POLL_EVERY)
    print("Прогон НЕ закончился за 100 минут, но ОН ЗАПУЩЕН и продолжается.")
    print(f"Дождись результата в журнале: https://github.com/{repo}/actions")
    print("Досье появится в репозитории (data/out/...) после завершения.")
    return False


def fetch_dossier(repo: str, name: str, dest: Path) -> str:
    """Скачивает data/out/last/dossier.md (raw, публичный репозиторий) с ретраями:
    CDN raw.githubusercontent может отдать старый файл сразу после коммита."""
    url = f"https://raw.githubusercontent.com/{repo}/main/data/out/last/dossier.md"
    want = f"# Досье: {name}".lower()
    text = ""
    for attempt in range(6):
        try:
            with urllib.request.urlopen(url, timeout=30) as resp:
                text = resp.read().decode("utf-8", "replace")
        except Exception as e:  # noqa: BLE001
            print(f"  скачивание досье: {type(e).__name__} (попытка {attempt + 1}/6)")
            time.sleep(10)
            continue
        if want in text.lower():
            break
        print(f"  жду свежий файл с досье (попытка {attempt + 1}/6)…")
        time.sleep(10)
    if not text:
        raise SystemExit(f"Не удалось скачать досье: {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    return text


def main() -> int:
    ap = argparse.ArgumentParser(description="Запуск досье в облаке GitHub")
    ap.add_argument("--name", required=True, help="ФИО человека")
    ap.add_argument("--ig", default="", help="Instagram-ник без @ (необязательно)")
    ap.add_argument("--repo", default=os.environ.get("DOSSIER_REPO", REPO_DEFAULT),
                    help="репозиторий вида owner/name")
    a = ap.parse_args()

    token = get_token()
    since = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    print(f"Отправляю прогон в облако: «{a.name}»" + (f" (@{a.ig})" if a.ig else ""))
    dispatch(a.repo, token, a.name, a.ig)
    print("Отправлено. Сбор + YouTube + LLM в облаке обычно занимает 5–30 минут, жду…")

    if not wait_run(a.repo, token, since):
        return 0

    dest = Path("data") / "out" / "last" / "dossier.md"
    text = fetch_dossier(a.repo, a.name, dest)

    head = "\n".join(text.splitlines()[:6])
    print("\nГотово! Досье скачано:")
    print("  " + str(dest.resolve()))
    print("  " + head.replace("\n", "\n  "))
    try:
        os.startfile(str(dest.resolve()))  # type: ignore[attr-defined]  # Windows
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
