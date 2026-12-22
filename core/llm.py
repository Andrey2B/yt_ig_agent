"""Адаптеры LLM: Ollama (локально) / GigaChat (РФ-API) / произвольный OpenAI-совместимый.

Единый интерфейс: chat(messages, temperature, max_tokens) -> str
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import requests


class LLMError(RuntimeError):
    pass


class BaseLLM:
    name = "base"

    def chat(self, messages: list[dict], temperature: float = 0.1,
             max_tokens: int = 1200) -> str:
        raise NotImplementedError

    def chat_json(self, messages: list[dict], **kw) -> Any:
        """Просим строгий JSON; терпим ```-обёртки и мусор вокруг."""
        raw = self.chat(messages, **kw)
        return extract_json(raw)


def _salvage_objects(text: str) -> list[dict]:
    """Достаём из обрезанного/битого JSON все完整-объекты вида {...}.

    llama 3.1 8b часто не закрывает ответ: «[{"id":...},{"id":...},{"id":...«обры
    на середине строки. Восстановить целиком нельзя, но целые объекты — можно:
    сканируем скобки с учётом строк и кавычек, берём самые внешние сбалансированные {}.
    """
    objects: list[dict] = []
    depth, start, in_str, esc = 0, -1, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start != -1:
                    chunk = text[start:i + 1]
                    try:
                        obj = json.loads(chunk)
                        if isinstance(obj, dict):
                            objects.append(obj)
                    except Exception:
                        pass
                    start = -1
    return objects


def extract_json(raw: str) -> Any:
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw[:4].lower() == "json":
            raw = raw[4:]
    raw = raw.strip()
    try:
        return json.loads(raw)
    except Exception:
        pass
    # ищем первую [ и последнюю ] — полный массив
    i, j = raw.find("["), raw.rfind("]")
    if i != -1 and j > i:
        try:
            return json.loads(raw[i:j + 1])
        except Exception:
            pass
    # одиночный объект (один фрагмент в запросе) — только если он там действительно один
    i, j = raw.find("{"), raw.rfind("}")
    if i != -1 and j > i and raw.count('{"') <= 1:
        try:
            return json.loads(raw[i:j + 1])
        except Exception:
            pass
    # ответ обрезан — вытаскиваем целые объекты поштучно
    salvaged = [o for o in _salvage_objects(raw) if "score" in o or "id" in o]
    if salvaged:
        return salvaged
    raise LLMError(f"LLM вернула не-JSON: {raw[:200]!r}")


class OllamaLLM(BaseLLM):
    name = "ollama"

    def __init__(self, host: str = "http://127.0.0.1:11434",
                 model: str = "qwen2.5:7b-instruct", timeout: int = 180,
                 num_ctx: int = 8192):
        self.host = host.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.num_ctx = num_ctx

    def chat(self, messages, temperature=0.1, max_tokens=1200) -> str:
        url = f"{self.host}/api/chat"
        payload = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "format": "json",
            "options": {"temperature": temperature, "num_predict": max_tokens,
                        # Ollama по умолчанию режет контекст до 4096 токенов —
                        # батч русских фрагментов в него не влезает
                        "num_ctx": self.num_ctx},
        }
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                r = requests.post(url, json=payload, timeout=self.timeout)
                r.raise_for_status()
                data = r.json()
                return (data.get("message") or {}).get("content", "")
            except Exception as e:  # noqa: BLE001
                last_err = e
                if attempt < 2:
                    time.sleep(1.5 * (attempt + 1))
        raise LLMError(f"Ollama недоступна ({self.host}, модель {self.model}): {last_err}")


class GigaChatLLM(BaseLLM):
    name = "gigachat"

    def __init__(self, auth_url: str, api_url: str, model: str = "GigaChat", timeout: int = 120):
        self.auth_key = os.environ.get("GIGACHAT_AUTH_KEY", "")
        if not self.auth_key:
            raise LLMError("Не задан env GIGACHAT_AUTH_KEY")
        self.auth_url, self.api_url, self.model, self.timeout = auth_url, api_url, model, timeout
        self._token, self._token_ts = "", 0.0

    def _get_token(self) -> str:
        import uuid
        if self._token and time.time() - self._token_ts < 1500:
            return self._token
        r = None
        for attempt in range(3):          # Сбер с серверов GitHub отвечает нестабильно
            try:
                r = requests.post(
                    self.auth_url,
                    headers={"Authorization": f"Basic {self.auth_key}",
                             "RqUID": str(uuid.uuid4()),
                             "Accept": "application/json",
                             "Content-Type": "application/x-www-form-urlencoded"},
                    data={"scope": "GIGACHAT_API_PERS"},
                    timeout=60, verify=False,  # у Сбера цепочка сертификатов НУЦ Минцифры
                )
                break
            except requests.Timeout:
                if attempt == 2:
                    raise
                time.sleep(5)

        r.raise_for_status()
        self._token, self._token_ts = r.json()["access_token"], time.time()
        return self._token

    def chat(self, messages, temperature=0.1, max_tokens=1200) -> str:
        """Один поток у физлиц: при 429/5xx ждём и повторяем, при 401 — новый токен."""
        delays = [20, 40, 60, 90, 120]          # ожидание перед повтором, с
        last = ""
        for attempt in range(len(delays) + 1):
            try:
                r = requests.post(
                    self.api_url,
                    headers={"Authorization": f"Bearer {self._get_token()}",
                             "Content-Type": "application/json"},
                    json={"model": self.model, "messages": messages,
                          "temperature": temperature, "max_tokens": max_tokens},
                    timeout=self.timeout,
                    verify=False,  # цепочка НУЦ Минцифры — как и у запроса токена
                )
            except requests.RequestException as e:
                last = f"сеть: {str(e)[:120]}"
            else:
                if r.status_code == 200:
                    return r.json()["choices"][0]["message"]["content"]
                last = f"HTTP {r.status_code}: {r.text[:160]}"
                if r.status_code == 401:
                    self._token = ""            # токен живёт ~30 мин — берём новый
                elif r.status_code not in (429, 500, 502, 503, 504):
                    raise LLMError(f"GigaChat отклонила запрос ({last})")
            if attempt < len(delays):
                time.sleep(delays[attempt])
        raise LLMError(f"GigaChat: повторы исчерпаны ({last})")


class OpenAICompatLLM(BaseLLM):
    name = "openai_compatible"

    def __init__(self, base_url: str, model: str, api_key_env: str = "OPENAI_COMPAT_API_KEY",
                 timeout: int = 180, api_key_file: str = "", extra_params: dict | None = None,
                 extra_headers: dict | None = None):
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key_env = api_key_env
        # доп. параметры запроса из config (напр. thinking: {type: disabled} у GLM/DeepSeek)
        self.extra_params = dict(extra_params or {})
        # доп. заголовки (напр. у Agent Router обязателен фингерпринт клиента:
        # User-Agent codex_cli_rs/... + originator — иначе401 unauthorized client)
        self.extra_headers = {str(k): str(v) for k, v in dict(extra_headers or {}).items()}
        # ключ:1) env-переменная, 2) файл (путь из config, напр. ~/.dossier_agent_key)
        self.api_key = os.environ.get(api_key_env, "").strip()
        if not self.api_key and api_key_file:
            try:
                for line in Path(api_key_file).expanduser().read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        self.api_key = line
                        break
            except OSError:
                pass
        self.timeout = timeout
        # удалённый эндпоинт без ключа — ошибка сразу с подсказкой
        if not self.api_key and "localhost" not in self.base_url and "127.0.0.1" not in self.base_url:
            raise LLMError(
                f"Не задан ключ: env {api_key_env} или файл {api_key_file} "
                f"(для {self.base_url}) — вставьте ключ при запуске Запуск.bat")

    def chat(self, messages, temperature=0.1, max_tokens=1200) -> str:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        payload = {"model": self.model, "messages": messages,
                   "temperature": temperature, "max_tokens": max_tokens}
        payload.update(self.extra_params)
        last: LLMError | None = None
        #4 попытки:429 у бесплатных тарифов лечится длинной паузой (30/60/90с),
        # обрывы связи и5xx — короткой;401/403 — без повторов
        for attempt in range(4):
            try:
                r = requests.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers, json=payload, timeout=self.timeout,
                )
            except requests.RequestException as e:
                last = LLMError(f"Не удалось достучаться до {self.base_url}: {e}")
                if attempt < 3:
                    time.sleep(2 * (attempt + 1))
                    continue
                raise last from e
            if r.status_code in (401, 403):
                raise LLMError(f"LLM отказала {r.status_code}: ключ {self.api_key_env} "
                               f"не принят на {self.base_url} — проверьте ключ и название модели")
            if r.status_code == 429 or r.status_code >= 500:
                last = LLMError(f"LLM ответила {r.status_code}: {r.text[:200]}")
                if attempt < 3:
                    time.sleep(30 * (attempt + 1) if r.status_code == 429
                              else 3 * (attempt + 1))
                    continue
                raise last
            if not r.ok:
                raise LLMError(f"LLM ответила {r.status_code}: {r.text[:200]}")
            data = r.json()
            ch = (data.get("choices") or [{}])[0]
            content = (ch.get("message") or {}).get("content")
            if not content or not content.strip():
                # у GLM-4.7 thinking включён по умолчанию: размышления съедают
                # max_tokens, а в content приходит пусто — нужна явная диагностика
                raise LLMError(
                    "модель вернула пустой ответ "
                    f"(finish={ch.get('finish_reason')}, "
                    f"ключи message={sorted((ch.get('message') or {}).keys())}, "
                    f"usage={data.get('usage')})")
            return content
        raise last if last else LLMError("LLM: неизвестная ошибка")


class RotatingLLM(BaseLLM):
    """Несколько моделей по очереди: лимит429/мёртвая модель → следующая."""

    def __init__(self, llms: list):
        self.llms = [x for x in llms if x]
        first = str(getattr(self.llms[0], "model", "?")) if self.llms else "?"
        self.name = first + (f"(+{len(self.llms) - 1})" if len(self.llms) > 1 else "")

    def chat(self, messages: list[dict], temperature: float = 0.1,
             max_tokens: int = 1200) -> str:
        if len(self.llms) == 1:
            return self.llms[0].chat(messages, temperature=temperature,
                                     max_tokens=max_tokens)
        last: Exception | None = None
        for i, sub in enumerate(self.llms):
            mt = max_tokens
            if "gpt-oss" in str(getattr(sub, "model", "")):
                mt = max(mt, 8000)  # reasoning съедает лимит на «мысли»
            try:
                return sub.chat(messages, temperature=temperature, max_tokens=mt)
            except LLMError as e:
                last = e
                if i + 1 < len(self.llms):
                    print(f"  ↻ {getattr(sub, 'model', '?')} недоступна "
                          f"({str(e)[:60]}) → пробую резерв")
        raise last if last else LLMError("нет доступных моделей LLM")


def build_llm(cfg: dict, force_provider: str | None = None) -> BaseLLM:
    llm_cfg = cfg.get("llm", {})
    prov = force_provider or llm_cfg.get("provider", "ollama")
    if prov == "ollama":
        o = llm_cfg.get("ollama", {})
        return OllamaLLM(o.get("host", "http://127.0.0.1:11434"),
                         o.get("model", "qwen2.5:7b-instruct"),
                         int(o.get("timeout", 180)),
                         int(o.get("num_ctx", 8192)))
    if prov == "gigachat":
        g = llm_cfg.get("gigachat", {})
        return GigaChatLLM(g.get("auth_url"), g.get("api_url"), g.get("model", "GigaChat"))
    if prov == "openai_compatible":
        o = llm_cfg.get("openai_compatible", {})
        primary = OpenAICompatLLM(o.get("base_url", ""), o.get("model", ""),
                                  o.get("api_key_env", "OPENAI_COMPAT_API_KEY"),
                                  api_key_file=o.get("api_key_file", ""),
                                  extra_params=o.get("extra_params"),
                                  extra_headers=o.get("extra_headers"))
        fbs = []
        for fb in (llm_cfg.get("fallbacks") or []):
            fbs.append(OpenAICompatLLM(
                fb.get("base_url", ""), fb.get("model", ""),
                fb.get("api_key_env", "OPENAI_COMPAT_API_KEY"),
                api_key_file=fb.get("api_key_file", ""),
                extra_params=fb.get("extra_params"),
                extra_headers=fb.get("extra_headers")))
        return RotatingLLM([primary, *fbs]) if fbs else primary
    raise LLMError(f"Неизвестный провайдер LLM: {prov}")
