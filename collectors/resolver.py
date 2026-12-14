"""Автопоиск Instagram-ника человека по имени (без ручного ввода ссылок).

Каналы (в порядке надёжности, все — публичные и доступные из РФ):
  1) Википедия (ru/en): статья по имени → внешние ссылки → instagram.com/<ник>;
  2) описания найденных YouTube-видео: там часто есть ссылки на соцсети;
  3) Bing / DuckDuckGo HTML: site:instagram.com "<имя>" → ссылки на профили.

Кандидаты голосуются: ник из Википедии и/или встретившийся в нескольких каналах
приоритетнее; системные пути (/p/, /reel/, /explore/…) и посты отбрасываются.
"""
from __future__ import annotations

import re
import time
from urllib.parse import quote_plus

import requests

from ..core.utils import uniq

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SYSTEM_PATHS = {
    "p", "reel", "reels", "tv", "explore", "stories", "tags", "about", "developer",
    "directory", "legal", "accounts", "login", "share", "emails", "read", "channel",
    "instagram", "www", "oembed", "api", "graphql", "web",
}
IG_LINK_RE = re.compile(r"instagram\.com/([A-Za-z0-9_.]{2,30})", re.I)


def _clean(cands: list[str]) -> list[str]:
    out = []
    for c in cands:
        c = c.strip("/.").lower()
        if (not c or c in SYSTEM_PATHS or c.endswith(".js")
                or c.startswith(("p", "reel")) and len(c) <= 5):
            continue
        if re.fullmatch(r"[a-z0-9_.]{2,30}", c):
            out.append(c)
    return uniq(out)


def _get(url: str, params: dict | None = None, timeout: int = 20) -> str:
    try:
        r = requests.get(url, params=params, headers={"User-Agent": UA,
                                                      "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"},
                         timeout=timeout)
        return r.text if r.ok else ""
    except requests.RequestException:
        return ""


# ── Канал 1: Википедия ────────────────────────────────────────────────────────
def from_wikipedia(person: str, lang: str = "ru") -> list[str]:
    api = f"https://{lang}.wikipedia.org/w/api.php"
    r = requests.get(api, params={"action": "query", "list": "search", "srsearch": person,
                                  "srlimit": 3, "format": "json"},
                     headers={"User-Agent": "DossierAgent/1.0 (open-source research)"}, timeout=20)
    if not r.ok:
        return []
    titles = [x["title"] for x in r.json().get("query", {}).get("search", [])]
    found: list[str] = []
    for title in titles:
        time.sleep(0.3)
        r2 = requests.get(api, params={"action": "query", "prop": "extlinks", "titles": title,
                                       "ellimit": 500, "format": "json"},
                          headers={"User-Agent": "DossierAgent/1.0 (open-source research)"}, timeout=20)
        if not r2.ok:
            continue
        for page in r2.json().get("query", {}).get("pages", {}).values():
            for el in page.get("extlinks", []):
                found += IG_LINK_RE.findall(el.get("*", ""))
        if found:
            break
    return _clean(found)


# ── Канал 2: описания YouTube-видео ───────────────────────────────────────────
def from_youtube_descriptions(yt_items: list) -> list[str]:
    found: list[str] = []
    for it in yt_items or []:
        text = (getattr(it, "text", "") or "") + " " + str(getattr(it, "meta", {}).get("description", ""))
        found += IG_LINK_RE.findall(text)
    return _clean(found)


# ── Канал 3: поисковики (HTML, без API-ключей) ────────────────────────────────
def from_bing(person: str) -> list[str]:
    q = f'site:instagram.com "{person}"'
    html = _get("https://www.bing.com/search", {"q": q, "setlang": "ru"})
    return _clean(IG_LINK_RE.findall(html))


def from_duckduckgo(person: str) -> list[str]:
    q = f'site:instagram.com "{person}"'
    html = _get(f"https://html.duckduckgo.com/html/?q={quote_plus(q)}")
    return _clean(IG_LINK_RE.findall(html))


def _translit(text: str) -> str:
    table = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
             "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
             "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
             "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
             "я": "ya"}
    return "".join(table.get(ch, ch) for ch in text.lower())


LAST_CANDIDATES: list[dict] = []   # для лога: кто участвовал в выборе и почему отпал


def _name_tokens(person: str) -> list[str]:
    """Латинские токены имени: «Илья Варламов» -> ['ilya', 'varlamov']."""
    return [t for t in re.split(r"\W+", _translit(person)) if len(t) >= 3]


def find_instagram_username(person: str, yt_items: list | None = None,
                            cfg: dict | None = None) -> tuple[str, str]:
    """Ищет Instagram-ник по имени. Возвращает (ник, откуда найден) или ('', '').

    Главное правило: ник должен СООТВЕТСТВОВАТЬ имени (фамилии/имени в транслите).
    Иначе в описаниях чужих интервью легко подхватить аккаунт другого человека
    (например, у видео с Собчак в описании стоит её Instagram, а не героя запроса).
    """
    global LAST_CANDIDATES
    votes: dict[str, int] = {}
    sources: dict[str, list[str]] = {}

    def vote(cands: list[str], source: str, weight: int) -> None:
        for i, c in enumerate(cands[:5]):
            votes[c] = votes.get(c, 0) + weight + (2 - min(i, 2))
            sources.setdefault(c, []).append(source)

    vote(from_youtube_descriptions(yt_items or []), "youtube", 3)
    for lang in ("ru", "en"):
        try:
            vote(from_wikipedia(person, lang), f"wikipedia:{lang}", 4)
        except Exception:  # noqa: BLE001
            pass
    try:
        vote(from_bing(person), "bing", 1)
    except Exception:  # noqa: BLE001
        pass
    try:
        vote(from_duckduckgo(person), "ddg", 1)
    except Exception:  # noqa: BLE001
        pass

    name_tokens = _name_tokens(person)
    LAST_CANDIDATES = []
    for u, v in sorted(votes.items(), key=lambda kv: -kv[1]):
        matched = [t for t in name_tokens if t in u]
        LAST_CANDIDATES.append({"username": u, "votes": v, "sources": uniq(sources.get(u, [])),
                                "matched": matched, "ok": bool(matched)})

    if not votes:
        return "", ""

    good = [c for c in LAST_CANDIDATES if c["ok"]]
    if not good:
        # ни один ник не совпал с именем — не угадываем, пусть пользователь укажет --ig
        return "", ""

    # фамилия (последний токен имени) весит больше: «varlamov» для «Илья Варламов»
    surname = name_tokens[-1] if name_tokens else ""

    def rank(c: dict) -> int:
        bonus = sum(4 for t in c["matched"])
        if surname and surname in c["username"]:
            bonus += 6
        return c["votes"] + bonus

    best = max(good, key=rank)
    return best["username"], "+".join(best["sources"])


def describe_candidates(limit: int = 4) -> str:
    """Короткая строка для лога: кого рассматривали и почему отбросили."""
    parts = []
    for c in LAST_CANDIDATES[:limit]:
        mark = "✓" if c["ok"] else "✗"
        parts.append(f"{mark} @{c['username']} [{','.join(c['sources'])}]")
    return "; ".join(parts)


def verify_username(username: str, cfg: dict) -> bool:
    """Проверка существования профиля через web_profile_info (нужен доступ к Instagram)."""
    from .instagram import fetch_profile
    prof, _posts = fetch_profile(username, cfg)
    return bool(prof.get("username"))
