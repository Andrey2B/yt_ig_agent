#!/usr/bin/env python3
"""Выбор LLM для облачного прогона (GitHub Actions) → правка config.yaml.

Приоритет:
  00. GIGACHAT_AUTH_KEY    — секрет репозитория; GigaChat-2-Pro (бесплатно, 40 млн токенов), приоритет
  0. GROQ_API_KEY         — секрет репозитория; бесплатный Groq, самый быстрый
     (с14.12.2026:10-30 запросов/мин,100-1000/день,8K токенов/мин — на прогон
     ~5 запросов хватает с огромным запасом); ключ: console.groq.com → API Keys
     (gsk_...); модель: openai/gpt-oss-120b (llama-3.3-70b выключен16.08.2026);
  0b. NVIDIA_API_KEY      — секрет репозитория; бесплатный NVIDIA NIM (40 запросов/мин),
     ключ: build.nvidia.com → API Keys (nvapi-...);
  1. AGENTROUTER_API_KEY  — секрет репозитория; быстрый Agent Router
     (в консоли должен быть поднят лимит токена: 编辑 → 额度 ≥ $20, иначе
      прогон упрётся в $1 и уйдёт на правила);
  2. ZAI_API_KEY          — секрет репозитория; бесплатный GLM, стабильно;
  3. иначе                — без LLM: агент честно отработает на правилах
     (engine=rules в шапке досье). GitHub Models больше в списке — сервис
     закрыт30.07.2026.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import yaml

CFG = Path(__file__).resolve().parent / "config.yaml"


def _block(base_url: str, model: str, env: str, extra: dict | None = None) -> dict:
    block = {
        "base_url": base_url,
        "model": model,
        "api_key_env": env,
        "api_key_file": "",  # в облаке файла ключа нет — только env
        "max_retries": 4,
    }
    if extra:
        block.update(extra)
    return block


def _gc_key_hint(raw: str) -> tuple[str, str]:
    """Нормализует ключ и подсказывает, если вставлено не то.

    Нужна строка «ключ авторизации» из кабинета GigaChat (base64). Частые ошибки:
    вставили client_id:client_secret, добавили слово Basic, перенос строки или кавычки.
    """
    import base64, re
    key = (raw or "").strip().strip('"').strip("'").strip()
    if key.lower().startswith("basic "):
        key = key[6:].strip()
    if re.search(r"\s", key):
        return key, "в ключе есть пробелы или переносы строки — вставьте ключ без них"
    if ":" in key:
        return key, "ключ похож на client_id:client_secret — нужна готовая строка «ключ авторизации» (base64)"
    try:
        base64.b64decode(key, validate=True)
    except Exception:  # noqa: BLE001
        return key, "ключ не похож на base64 — проверьте, что скопирован ключ авторизации целиком"
    return key, ""


def _probe_gigachat(auth_key: str) -> tuple[bool, str]:
    """Токен + один пробный запрос к GigaChat-2-Pro (max_tokens=1).

    Возвращает (ok, причина). Причина содержит код ответа и кусок текста ответа Сбера —
    по нему видно, что именно исправить.
    """
    import uuid
    import requests
    import urllib3
    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    key, hint = _gc_key_hint(auth_key)
    if hint:
        return False, hint
    try:
        # сервер Сбера с серверов GitHub отвечает нестабильно: до 3 попыток, по 60 с
        r = None
        for attempt in range(3):
            try:
                r = requests.post(
                    "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                    headers={"Authorization": f"Basic {key}", "RqUID": str(uuid.uuid4()),
                             "Content-Type": "application/x-www-form-urlencoded",
                             "Accept": "application/json"},
                    data={"scope": "GIGACHAT_API_PERS"}, timeout=60, verify=False)
                break
            except requests.Timeout as e:
                last_timeout = e
                if attempt == 2:
                    raise
                import time as _t
                _t.sleep(5)
        if r.status_code != 200:
            return False, f"токен: HTTP {r.status_code} {r.text[:120]!r}"
        token = r.json()["access_token"]
        r2 = requests.post(
            "https://api.giga.chat/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"model": "GigaChat-2-Pro", "messages": [{"role": "user", "content": "1"}],
                  "max_tokens": 1, "temperature": 0},
            timeout=30, verify=False)
        if r2.status_code != 200:
            return False, f"запрос к модели: HTTP {r2.status_code} {r2.text[:120]!r}"
        return True, "ok"
    except Exception as e:  # noqa: BLE001
        return False, f"сеть: {type(e).__name__}: {str(e)[:100]}"


def _probe(block: dict, timeout: int = 25) -> tuple[bool, str]:
    """Пробный запрос (max_tokens=1): жив ли провайдер — ключ, квота, модель.

    Без проверки мёртвый провайдер (например, исчерпанная квота Agent Router)
    выбирался бы первым и весь прогон уходил на правила.
    """
    import json as _json
    import urllib.error
    import urllib.request
    env = block.get("api_key_env", "")
    key = (os.environ.get(env, "") or "").strip() if env else ""
    if env and env != "GITHUB_TOKEN" and not key:
        return False, f"нет ключа {env}"
    payload = {"model": block["model"],
               "messages": [{"role": "user", "content": "1"}],
               "max_tokens": 1, "temperature": 0}
    payload.update(block.get("extra_params") or {})
    req = urllib.request.Request(
        block["base_url"].rstrip("/") + "/chat/completions",
        data=_json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json",
                 "Accept": "application/json",
                 # стандартный Python-urllib UA режется WAF Groq (403 при живом
                 # ключе — проверено: у groq-sdk/curl проходит)
                 "User-Agent": "dossier-agent/1.0 (yt_ig_agent probe)",
                 "Authorization": f"Bearer {key}",
                 **(block.get("extra_headers") or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        # тело ответа — это диагноз (Groq:401=ключ,403=доступ к модели и т.п.)
        try:
            detail = e.read(400).decode("utf-8", "replace").replace("\n", " ")[:160]
        except Exception:  # noqa: BLE001
            detail = ""
        return False, f"HTTP {e.code} {detail}".strip()
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {str(e)[:50]}"
    # живой ответ = JSON с choices; WAF-страница или заглушка с HTTP200 — не годится
    # (проверено: Agent Router за Aliyun WAF отдаёт HTML с кодом200)
    try:
        data = _json.loads(body)
        if isinstance(data, dict) and data.get("choices"):
            return True, "ok"
        err = data.get("error") if isinstance(data, dict) else None
        msg = str(err.get("message", ""))[:60] if isinstance(err, dict) else body[:40]
        return False, f"ответ без choices: {msg}"
    except ValueError:
        return False, f"не-JSON ответ: {body[:40]!r}"


def main() -> int:
    cfg = yaml.safe_load(CFG.read_text(encoding="utf-8"))
    llm = cfg.setdefault("llm", {})

    groq = os.environ.get("GROQ_API_KEY", "").strip()
    nvidia = os.environ.get("NVIDIA_API_KEY", "").strip()
    ar = os.environ.get("AGENTROUTER_API_KEY", "").strip()
    zai = os.environ.get("ZAI_API_KEY", "").strip()
    gh_ok = os.environ.get("GH_MODELS_OK", "").strip()

    candidates: list[tuple[str, dict]] = []
    if groq:
        # llama-3.3-70b выключен Groq16.08.2026 (free/dev); пробуем все три
        # бесплатные модели по порядку — какая отвечает, та и выигрывает
        # (некоторые аккаунты получают403 на конкретную модель)
        # qwen первый: проверено (блокнот пользователя) — возвращает контент;
        # gpt-oss — reasoning, при маленьком max_tokens отвечает пусто
        for gm in ("qwen/qwen3.8-27b", "openai/gpt-oss-20b", "openai/gpt-oss-120b"):
            candidates.append((f"Groq ({gm})", _block(
                "https://api.groq.com/openai/v1", gm, "GROQ_API_KEY")))
    if nvidia:
        candidates.append(("NVIDIA NIM (llama-3.3-70b-instruct)", _block(
            "https://integrate.api.nvidia.com/v1", "meta/llama-3.3-70b-instruct", "NVIDIA_API_KEY")))
    if ar:
        candidates.append(("Agent Router (deepseek-v4.1-flash)", _block(
            "https://agentrouter.org/v1", "deepseek-v4.1-flash", "AGENTROUTER_API_KEY",
            extra={"extra_params": {"thinking": {"type": "disabled"}},
                   "extra_headers": {"User-Agent": "codex_cli_rs/0.149.1",
                                     "originator": "codex_cli_rs"}})))
    if zai:
        candidates.append(("Z.AI (glm-4.7-flash)", _block(
            "https://api.z.ai/api/paas/v4", "glm-4.7-flash", "ZAI_API_KEY",
            extra={"extra_params": {"thinking": {"type": "disabled"}}})))
    # GitHub Models УДАЛЁН: полностью закрыт30.07.2026 (changelog github.blog),
    # эндпоинт отвечает заглушкой «OK». Резерв — только секреты выше.

    gc_key = os.environ.get("GIGACHAT_AUTH_KEY", "").strip()
    if gc_key:
        ok, why = _probe_gigachat(gc_key)
        if ok:
            llm["provider"] = "gigachat"
            llm["gigachat"] = {
                "auth_url": "https://ngw.devices.sberbank.ru:9443/api/v2/oauth",
                "api_url": "https://api.giga.chat/v1/chat/completions",
                "model": "GigaChat-2-Pro",
            }
            llm.pop("fallbacks", None)   # резерв — только для OpenAI-совместимых блоков
            print("LLM: GigaChat-2-Pro — проверена, отвечает")
            CFG.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
                           encoding="utf-8")
            return 0
        print(f"  ~ GigaChat не прошла проверку ({why}) — пробую другие провайдеры")

    import time as _time
    for idx, (name, block) in enumerate(candidates):
        ok, why = _probe(block)
        if not ok and "429" in why:
            # минутный лимит может отдать429 на самой пробе — ждём и повторяем
            _time.sleep(3)
            ok, why = _probe(block)
        if ok:
            llm["provider"] = "openai_compatible"
            llm["openai_compatible"] = block
            # резерв для ротации при429/лимитах: остальные кандидаты с живым
            # ключом в env (проба не тратится — их проверит сама ротация)
            rest = [b for _, b in candidates[idx + 1:]
                    if os.environ.get(str(b.get("api_key_env", "")), "").strip()]
            if rest:
                llm["fallbacks"] = rest
                print(f"LLM: {name} — проверена, отвечает; резерв: {len(rest)} моделей")
            else:
                print(f"LLM: {name} — проверена, отвечает")
            CFG.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
                           encoding="utf-8")
            return 0
        print(f"  ~ LLM {name} не прошла проверку ({why}) — пробую следующую")

    print("LLM: ни один провайдер не ответил (все ключи/квоты/эндпоинты) — "
          "прогон пойдёт на правилах (engine=rules).")
    return 0


    CFG.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
                   encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
