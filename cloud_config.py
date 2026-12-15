#!/usr/bin/env python3
"""Выбор LLM для облачного прогона (GitHub Actions) → правка config.yaml.

Приоритет:
  0. GROQ_API_KEY         — секрет репозитория; бесплатный Groq, самый быстрый
     (30 запросов/мин, ~14000/день — на прогон ~150 запросов хватает с запасом);
     ключ: console.groq.com → API Keys (gsk_...);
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


def main() -> int:
    cfg = yaml.safe_load(CFG.read_text(encoding="utf-8"))
    llm = cfg.setdefault("llm", {})

    groq = os.environ.get("GROQ_API_KEY", "").strip()
    nvidia = os.environ.get("NVIDIA_API_KEY", "").strip()
    ar = os.environ.get("AGENTROUTER_API_KEY", "").strip()
    zai = os.environ.get("ZAI_API_KEY", "").strip()
    gh_ok = os.environ.get("GH_MODELS_OK", "").strip()

    if groq:
        llm["provider"] = "openai_compatible"
        llm["openai_compatible"] = _block(
            "https://api.groq.com/openai/v1", "llama-3.3-70b-versatile", "GROQ_API_KEY")
        print("LLM: Groq (llama-3.3-70b-versatile)")
    elif nvidia:
        llm["provider"] = "openai_compatible"
        llm["openai_compatible"] = _block(
            "https://integrate.api.nvidia.com/v1", "meta/llama-3.3-70b-instruct", "NVIDIA_API_KEY")
        print("LLM: NVIDIA NIM (llama-3.3-70b-instruct)")
    elif ar:
        llm["provider"] = "openai_compatible"
        llm["openai_compatible"] = _block(
            "https://agentrouter.org/v1", "deepseek-v4.1-flash", "AGENTROUTER_API_KEY",
            extra={
                "extra_params": {"thinking": {"type": "disabled"}},
                "extra_headers": {"User-Agent": "codex_cli_rs/0.149.1",
                                  "originator": "codex_cli_rs"},
            })
        print("LLM: Agent Router (deepseek-v4.1-flash)")
    elif zai:
        llm["provider"] = "openai_compatible"
        llm["openai_compatible"] = _block(
            "https://api.z.ai/api/paas/v4", "glm-4.7-flash", "ZAI_API_KEY",
            extra={"extra_params": {"thinking": {"type": "disabled"}}})
        print("LLM: Z.AI (glm-4.7-flash)")
    elif gh_ok:
        llm["provider"] = "openai_compatible"
        llm["openai_compatible"] = _block(
            "https://models.github.ai/v1", "openai/gpt-4o-mini", "GITHUB_TOKEN")
        print("LLM: GitHub Models (gpt-4o-mini)")
    else:
        print("LLM: секретов нет и GitHub Models не ответил — прогон пойдёт "
              "на правилах (engine=rules). Добавь ZAI_API_KEY: "
              "репозиторий → Settings → Secrets and variables → Actions → New "
              "repository secret.")
        return 0

    CFG.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
                   encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
