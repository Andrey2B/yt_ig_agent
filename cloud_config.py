#!/usr/bin/env python3
"""Выбор LLM для облачного прогона (GitHub Actions) → правка config.yaml.

Приоритет:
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
  3. GitHub Models        — вообще без секретов: GITHUB_TOKEN самого workflow,
     если эндпоинт models.github.ai жив (проверяется шагом выше);
  4. иначе                — без LLM: агент честно отработает на правилах
     (engine=rules в шапке досье).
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
                 "Authorization": f"Bearer {key}",
                 **(block.get("extra_headers") or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read(4000).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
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
        # llama-3.3-70b-versatile выключен Groq16.08.2026 (free/dev) —
        # актуальная бесплатная модель: openai/gpt-oss-120b (рекомендация Groq)
        candidates.append(("Groq (gpt-oss-120b)", _block(
            "https://api.groq.com/openai/v1", "openai/gpt-oss-120b", "GROQ_API_KEY")))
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
    # GitHub Models — всегда последний кандидат: без секретов, решит сама проба
    candidates.append(("GitHub Models (gpt-4o-mini)", _block(
        "https://models.github.ai/v1", "openai/gpt-4o-mini", "GITHUB_TOKEN")))

    import time as _time
    for name, block in candidates:
        ok, why = _probe(block)
        if not ok and "429" in why:
            # минутный лимит может отдать429 на самой пробе — ждём и повторяем
            _time.sleep(3)
            ok, why = _probe(block)
        if ok:
            llm["provider"] = "openai_compatible"
            llm["openai_compatible"] = block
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
