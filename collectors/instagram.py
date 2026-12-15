"""Instagram-коллектор.

⚠️ В РФ instagram.com заблокирован (DPI/обрыв соединения), без логина отдаёт 429.
Три пути сбора (collect.instagram.method: auto | direct | jina | manual):

  1) direct — прямой доступ: VPN/прокси (env IG_PROXY) + cookies из залогиненного
     браузера в формате Netscape (env IG_COOKIES) → полные подписи постов;
  2) jina   — резервный путь без VPN: r.jina.ai читает выдачу DuckDuckGo Lite
     (site:instagram.com/<ник>) и отдаёт её как markdown. Поисковики индексируют
     публичные посты, поэтому из выдачи достаются ссылки /p/…, /reel/… и подписи.
     Это СНИППЕТЫ, а не полные посты; с «плохих» IP r.jina.ai отвечает 401/451 —
     тогда помогает бесплатный ключ (env JINA_API_KEY) или VPN;
  3) manual  — ручной импорт файла: строки «ссылка<TAB>текст» или просто текст.

Парсер выдачи сделан по образцу коллектора из проекта statan (Jina + DDG Lite):
блоки «N.[Заголовок](duckduckgo.com/l/?uddg=…) / сниппет / url» разбираются
построчно, ссылки-редиректы DDG разворачиваются, из сниппета берутся подпись,
дата, лайки и комментарии.
"""
from __future__ import annotations

import os
import re
import time
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from urllib.parse import quote, unquote

import requests

from ..core.models import Fragment, WebItem
from ..core.utils import stable_id

APP_ID = "936619743392459"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
JINA_BASE = "https://r.jina.ai/"
JINA_BLOCKED = False          # 401/451 приходят по IP — дальше долбить бессмысленно

MONTHS = {m: i for i, m in enumerate(
    ["january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"], 1)}


# ── Путь 1: прямой доступ (VPN + cookies) ────────────────────────────────────
def _session(cfg: dict) -> requests.Session:
    icfg = cfg.get("collect", {}).get("instagram", {})
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "x-ig-app-id": APP_ID,
        "Accept": "*/*",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    })
    cookies_file = icfg.get("cookies_file") or os.environ.get("IG_COOKIES", "")
    if cookies_file and Path(cookies_file).exists():
        jar = MozillaCookieJar(cookies_file)
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            s.cookies.update(jar)
        except Exception as e:  # noqa: BLE001
            print(f"  ! cookies не загрузились: {e}")
    proxy = os.environ.get("IG_PROXY", "")
    if proxy:
        s.proxies = {"http": proxy, "https": proxy}
    return s


def resolve_username(cfg: dict, username: str = "", url: str = "") -> str:
    if username:
        return username.lstrip("@").strip()
    m = re.search(r"instagram\.com/([A-Za-z0-9_.]+)", url or "")
    return m.group(1) if m else ""


def fetch_profile(username: str, cfg: dict) -> tuple[dict, list[dict]]:
    """Возвращает (профиль, список постов). Пустой список — если доступа нет."""
    s = _session(cfg)
    icfg = cfg.get("collect", {}).get("instagram", {})
    pause = float(cfg.get("collect", {}).get("http", {}).get("pause_sec", 2.0))
    timeout = int(cfg.get("collect", {}).get("http", {}).get("timeout", 30))

    url = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={quote(username)}"
    try:
        r = s.get(url, timeout=timeout)
    except requests.RequestException as e:
        print(f"  ! Instagram недоступен ({e}). Нужен VPN/прокси: проверьте IG_PROXY.")
        return {}, []
    if r.status_code != 200:
        print(f"  ! Instagram ответил {r.status_code}. Обычно это значит: нет cookies или нет VPN.")
        return {}, []
    try:
        user = r.json()["data"]["user"]
    except Exception:  # noqa: BLE001
        print("  ! Неожиданный ответ Instagram (вероятно, заглушка/логин-волл).")
        return {}, []

    profile = {
        "username": user.get("username", username),
        "full_name": user.get("full_name", ""),
        "bio": user.get("biography", ""),
        "followers": (user.get("edge_followed_by") or {}).get("count"),
        "posts_count": (user.get("edge_owner_to_timeline_media") or {}).get("count"),
        "url": f"https://www.instagram.com/{username}/",
    }
    posts: list[dict] = []
    edges = ((user.get("edge_owner_to_timeline_media") or {}).get("edges") or [])
    max_posts = int(icfg.get("max_posts", 60))
    for e in edges[:max_posts]:
        n = e.get("node") or {}
        code = n.get("shortcode") or ""
        cap_edges = ((n.get("edge_media_to_caption") or {}).get("edges") or [])
        caption = cap_edges[0]["node"]["text"] if cap_edges else ""
        ts = n.get("taken_at_timestamp")
        posts.append({
            "shortcode": code,
            "url": f"https://www.instagram.com/p/{code}/" if code else "",
            "caption": caption,
            "published": time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts else "",
            "is_video": bool(n.get("is_video")),
            "likes": (n.get("edge_liked_by") or {}).get("count"),
            "comments": (n.get("edge_media_to_comment") or {}).get("count"),
            "media_type": n.get("__typename", ""),
        })
    time.sleep(pause)
    return profile, posts


# ── Путь 2: r.jina.ai + DuckDuckGo Lite (без VPN) ───────────────────────────
def _jina_fetch(url: str, timeout: int = 45) -> str:
    """Читает страницу через reader-прокси r.jina.ai. Пустая строка при отказе."""
    global JINA_BLOCKED
    if JINA_BLOCKED:
        return ""
    headers = {"User-Agent": UA}
    key = (os.environ.get("JINA_API_KEY") or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        r = requests.get(JINA_BASE + url, headers=headers, timeout=timeout)
    except requests.RequestException as e:
        print(f"  ! r.jina.ai недоступен ({str(e)[:80]})")
        return ""
    if r.status_code in (401, 451):
        JINA_BLOCKED = True
        print(f"  ! r.jina.ai отказал ({r.status_code}) на {url.split('/')[2]}: резервный путь Instagram "
              "закрыт для вашего IP. Варианты: (1) бесплатный ключ r.jina.ai → env JINA_API_KEY; "
              "(2) VPN + IG_COOKIES; (3) ручной --import-ig файл.txt")
        return ""
    if not r.ok:
        print(f"  ! r.jina.ai ответил {r.status_code} на {url.split('/')[2]}")
        return ""
    return r.text


def _decode_ddg(url: str) -> str:
    """Разворачивает редирект DuckDuckGo (uddg=...) в настоящий адрес."""
    m = re.search(r"[?&]uddg=([^&]+)", url or "")
    if m:
        try:
            return unquote(m.group(1))
        except Exception:
            pass
    return url or ""


def _iso_date(s: str) -> str:
    """«September 23, 2026» -> «2026-09-23»."""
    m = re.match(r"([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", (s or "").strip())
    if not m:
        return ""
    mon = MONTHS.get(m.group(1).lower())
    if not mon:
        return ""
    return f"{m.group(3)}-{int(mon):02d}-{int(m.group(2)):02d}"


def _parse_ddg_markdown(page: str, username: str) -> tuple[dict, list[dict]]:
    """Разбирает markdown-выдачу DDG Lite (через r.jina.ai) на профиль и посты.

    Блок выдачи (3 строки на результат):
        3.[Заголовок](https://duckduckgo.com/l/?uddg=https%3A%2F%2Fwww.instagram.com%2Fvarlamov%2Freel%2FCODE%2F&rut=…)
        1,892 likes, 43 comments - varlamov on September 23, 2026: "Подпись поста".
        www.instagram.com/varlamov/reel/CODE/
    """
    profile: dict = {}
    posts: list[dict] = []
    seen: set[str] = set()

    blocks: list[tuple[str, str, list[str]]] = []
    cur: tuple[str, str, list[str]] | None = None
    for raw in (page or "").splitlines():
        line = raw.strip()
        m = re.match(r"^\d+\.\[([^\]]+)\]\((https?://[^)]+)\)\s*$", line)
        if m:
            if cur:
                blocks.append(cur)
            cur = (m.group(1), _decode_ddg(m.group(2)), [])
        elif cur is not None and line:
            cur[2].append(line)
    if cur:
        blocks.append(cur)

    for title, url, tail in blocks:
        body = " ".join(tail)
        ig_m = re.search(r"instagram\.com/([A-Za-z0-9_.]+)(?:/(p|reel|tv)/([A-Za-z0-9_-]+))?", url, flags=re.I)
        if ig_m and ig_m.group(1).lower() != username.lower():
            continue                       # чужой аккаунт — мимо
        code = ig_m.group(3) if ig_m and ig_m.group(3) else ""
        kind = (ig_m.group(2) if ig_m else "") or "post"

        caption, published, likes, comments = "", "", None, None
        # «1,892 likes, 43 comments - varlamov on September 23, 2026: "…"»
        mm = re.search(r"([\d.,KkMm]+)\s*likes?,\s*([\d.,KkMm]+)\s*comments?\s*-\s*(\S+)\s+on\s+"
                       r"([A-Za-z]+\s+\d{1,2},?\s+\d{4}):\s*[\"«](.+?)[\"»]", body)
        if mm:
            likes, comments = mm.group(1), mm.group(2)
            published, caption = _iso_date(mm.group(4)), mm.group(5).strip()
        else:
            # «… - varlamov on September 2, 2024: "…"»  или без подписи
            mm = re.search(r"-\s*(\S+)\s+on\s+([A-Za-z]+\s+\d{1,2},?\s+\d{4})(?::\s*[\"«](.+?)[\"»])?", body)
            if mm:
                published = _iso_date(mm.group(2))
                caption = (mm.group(3) or "").strip()
            else:
                # профильная строка: «… on Instagram: "био"»
                mm = re.search(r"on Instagram:\s*[\"«](.+?)[\"»]", body)
                if mm and not profile:
                    profile = {"username": username, "bio": mm.group(1).strip(),
                               "url": f"https://www.instagram.com/{username}/"}

        # подпись из заголовка, если в сниппете её нет: «Илья Варламов | Подпись …»
        if not caption and title and "|" in title:
            part = title.split("|", 1)[1].strip().rstrip("…").strip()
            if len(part) >= 20:
                caption = part

        if not code:
            continue                       # ссылки на пост нет — брать нечего
        if code in seen:
            continue
        seen.add(code)
        if not caption:
            continue                       # без подписи оценивать нечего
        posts.append({
            "shortcode": code,
            "url": f"https://www.instagram.com/{kind}/{code}/",
            "caption": re.sub(r"\s+", " ", caption)[:2000],
            "published": published,
            "is_video": kind in ("reel", "tv"),
            "likes": likes,
            "comments": comments,
        })
    return profile, posts


def fetch_posts_via_jina(username: str, cfg: dict) -> tuple[dict, list[dict], str]:
    """Резервный сбор постов без VPN через r.jina.ai + DuckDuckGo Lite."""
    global JINA_BLOCKED
    JINA_BLOCKED = False
    if not username:
        return {}, [], ""
    queries = [
        f"https://lite.duckduckgo.com/lite/?q=site%3Ainstagram.com%2F{username}",
        f"https://lite.duckduckgo.com/lite/?q=site%3Ainstagram.com%2F{username}&s=25",
        f"https://lite.duckduckgo.com/lite/?q=site%3Ainstagram.com%2F{username}%2Fp",
        f"https://lite.duckduckgo.com/lite/?q=site%3Ainstagram.com%2F{username}%2Freel",
    ]
    profile: dict = {}
    all_posts: dict[str, dict] = {}
    for q in queries:
        if JINA_BLOCKED:
            break
        page = _jina_fetch(q)
        if not page:
            continue
        prof, posts = _parse_ddg_markdown(page, username)
        if prof and not profile:
            profile = prof
        for p in posts:
            all_posts.setdefault(p["shortcode"], p)
        time.sleep(0.5)
    if all_posts:
        profile = profile or {"username": username, "url": f"https://www.instagram.com/{username}/"}
        profile["method"] = "r.jina.ai + duckduckgo.com"
        profile["resolved_by"] = "jina"
        return profile, list(all_posts.values()), "jina"
    return {}, [], ""



# ── Путь 2a: выдача поисковиков напрямую (без прокси и без VPN) ──────────────
# Bing и Yahoo индексируют публичные посты Instagram: в сниппетах есть
#   1,892 likes, 43 comments - varlamov on September 23, 2026: "Подпись поста".
# Ссылки завёрнуты в редиректы (bing.com/ck/a?…&u=a1<base64url> / r.search.yahoo.com/…/RU=<url>/RK=…)
# — разворачиваем их в настоящие адреса постов. Движки опрашиваются по очереди:
# у разных провайдеров разные капчи/блокировки, поэтому запасной движок обязателен.
SEARCH_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SERP_DEBUG: dict[str, str] = {}   # что вернул каждый движок (для диагностики)


def _b64url(s: str) -> str:
    import base64
    try:
        s = s.replace("-", "+").replace("_", "/")
        s += "=" * (-len(s) % 4)
        return base64.b64decode(s.encode()).decode("utf-8", "ignore")
    except Exception:
        return ""


def _strip_html(t: str) -> str:
    import html as _html
    t = re.sub(r"<[^>]+>", " ", t or "")
    return re.sub(r"\s+", " ", _html.unescape(t)).strip()


def _clean_page(page: str) -> str:
    """Готовит HTML выдачи: чинит экранирование и убирает <b>/<strong> внутри сниппетов."""
    import html as _html
    t = (page or "").replace("\\/", "/").replace("\\u002F", "/")
    t = _html.unescape(t)
    t = re.sub(r"</?(?:b|strong|em|i|span|mark)[^>]*>", "", t, flags=re.I)
    return t


# подпись может обрываться (RSS режет description, в HTML — тег): принимаем
# закрытую кавычку, «<» (конец текста перед тегом) или конец строки
SNIPPET_RE = re.compile(
    r"([\d.,KkMm]+)\s+likes?,\s*([\d.,KkMm]+)\s+comments?\s*-\s*(?:<[^>]+>\s*)*@?(\S+?)\s+on\s+"
    r"([A-Za-z]+\s+\d{1,2},?\s+\d{4})(?:\s*:\s*(?:&quot;|\x22|\u00ab)(.{12,1500}?)(?:&quot;|\x22|\u00bb|<|$))?")


def _snippets_with_pos(page: str, username: str) -> list[tuple[int, int, dict]]:
    """Сниппеты постов этого аккаунта: (начало, конец, поля) в координатах page."""
    out: list[tuple[int, int, dict]] = []
    pat = SNIPPET_RE
    for m in pat.finditer(page):
        if m.group(3).lower() != username.lower():
            continue
        cap = re.sub(r"\s+", " ", (m.group(5) or "")).split("<", 1)[0].strip().strip('"«»').rstrip("…").strip()
        if not cap:
            continue
        out.append((m.start(), m.end(), {"caption": cap[:2000], "published": _iso_date(m.group(4)),
                                         "likes": m.group(1), "comments": m.group(2)}))
    return out


def _code_positions(page: str) -> list[tuple[int, str, str]]:
    """Все упоминания постов instagram (прямые ссылки, редиректы bing/yahoo) → (позиция, код, тип)."""
    from urllib.parse import unquote
    found: list[tuple[int, str, str]] = []
    code_re = re.compile(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(p|reel|tv|reels)/([A-Za-z0-9_-]{8,})")
    for m in code_re.finditer(page):
        found.append((m.start(), m.group(2), m.group(1)))
    for m in re.finditer(r"[?&]u=a1([^&\s\"']+)", page):
        mm = re.search(r"(p|reel|tv)/([A-Za-z0-9_-]{8,})", _b64url(m.group(1)))
        if mm:
            found.append((m.start(), mm.group(2), mm.group(1)))
    for m in re.finditer(r"RU=([^/]+)/RK=", page):
        mm = re.search(r"(p|reel|tv)/([A-Za-z0-9_-]{8,})", unquote(unquote(m.group(1))))
        if mm:
            found.append((m.start(), mm.group(2), mm.group(1)))
    # DuckDuckGo: //duckduckgo.com/l/?uddg=<urlencoded>
    for m in re.finditer(r"[?&]uddg=([^&\s\"']+)", page):
        mm = re.search(r"(p|reel|tv|reels)/([A-Za-z0-9_-]{8,})", unquote(unquote(m.group(1))))
        if mm:
            found.append((m.start(), mm.group(2), mm.group(1)))
    # Яндекс: /search/touch?…&rurl=<urlencoded>
    for m in re.finditer(r"[?&]rurl=([^&\s\"']+)", page):
        mm = re.search(r"(p|reel|tv|reels)/([A-Za-z0-9_-]{8,})", unquote(unquote(m.group(1))))
        if mm:
            found.append((m.start(), mm.group(2), mm.group(1)))
    # Google-легаси: /url?q=<urlencoded>
    for m in re.finditer(r"/url\?q=([^&\s\"']+)", page):
        mm = re.search(r"(p|reel|tv|reels)/([A-Za-z0-9_-]{8,})", unquote(unquote(m.group(1))))
        if mm:
            found.append((m.start(), mm.group(2), mm.group(1)))
    return sorted(found)


def _posts_from_page(page: str, username: str) -> list[dict]:
    """Посты из одной страницы выдачи: ссылка и её сниппет лежат в одном результате,
    поэтому связываем по близости в разметке (сниппет идёт сразу за ссылкой)."""
    page = _clean_page(page)
    snips = _snippets_with_pos(page, username)
    codes = _code_positions(page)
    if not snips or not codes:
        return []
    # один сниппет = один пост: жадно разбираем пары по возрастанию расстояния
    pairs: list[tuple[int, int, int]] = []
    for ci, (cpos, _code, _kind) in enumerate(codes):
        for si, (s0, s1, _d) in enumerate(snips):
            dist = 0 if s0 <= cpos <= s1 else min(abs(cpos - s0), abs(cpos - s1))
            if dist <= 3000:
                pairs.append((dist, ci, si))
    pairs.sort()
    used_c: set[int] = set()
    used_s: set[int] = set()
    link: dict[int, int] = {}
    for dist, ci, si in pairs:
        if ci in used_c or si in used_s:
            continue
        used_c.add(ci)
        used_s.add(si)
        link[ci] = si
    posts: list[dict] = []
    seen: set[str] = set()
    for ci, si in link.items():
        _pos, code, kind = codes[ci]
        if code in seen:
            continue
        seen.add(code)
        d = dict(snips[si][2])
        d["shortcode"] = code
        kind = "reel" if kind in ("reel", "reels") else "p"
        d["url"] = f"https://www.instagram.com/{kind}/{code}/"
        d["is_video"] = kind == "reel"
        posts.append(d)
    return posts


def _posts_from_rss(xml: str, username: str) -> tuple[list[dict], str]:
    """Посты из RSS-выдачи Bing: <item> содержит <link> и <description> —
    ссылка и сниппет уже связаны, позиции не нужны.
    Возвращает (посты, статистика) — статистика объясняет, почему постов 0."""
    import html as _html
    posts: list[dict] = []
    st = {"items": 0, "ig": 0, "код": 0, "ck": 0, "снип_всего": 0}
    for item in re.findall(r"<item>(.*?)</item>", xml, re.S):
        st["items"] += 1
        lm = re.search(r"<link>(.*?)</link>", item, re.S)
        dm = re.search(r"<description>(.*?)</description>", item, re.S)
        if not lm:
            continue
        link = _html.unescape(lm.group(1)).strip()
        # ссылка может быть завёрнута в bing ck/a?u=a1<base64>
        ck = re.search(r"[?&]u=a1([^&\s\"']+)", link)
        if ck:
            st["ck"] += 1
            dec = _b64url(ck.group(1))
            if dec:
                link = dec
        if "instagram.com" in link:
            st["ig"] += 1
        mm = re.search(r"instagram\.com/(?:[A-Za-z0-9_.]+/)?(p|reel|tv|reels)/([A-Za-z0-9_-]{8,})", link)
        if not mm:
            continue          # профиль / reels-листинг / не instagram — не пост
        st["код"] += 1
        if not dm:
            continue
        desc = _html.unescape(re.sub(r"<[^>]+>", " ", dm.group(1)))
        st["снип_всего"] += len(SNIPPET_RE.findall(desc))
        snips = _snippets_with_pos(desc, username)
        if not snips:
            continue
        d = dict(snips[0][2])
        code, kind = mm.group(2), mm.group(1)
        kind = "reel" if kind in ("reel", "reels") else "p"
        d["shortcode"] = code
        d["url"] = f"https://www.instagram.com/{kind}/{code}/"
        d["is_video"] = kind == "reel"
        posts.append(d)
    stats = (f"item={st['items']}, ig={st['ig']}, код={st['код']}, "
             f"ck={st['ck']}, снип={len(posts)}/{st['снип_всего']}")
    return posts, stats


def _dump_serp(engine: str, idx: int, page: str) -> None:
    """Сохраняет ответ движка в data/serp_dump/ — для разбора формата выдачи."""
    try:
        from pathlib import Path
        d = Path(__file__).resolve().parents[1] / "data" / "serp_dump"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{engine}_{idx}.html").write_text(page[:800000], encoding="utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        pass


# ── Обогащение: полные подписи/лайки из embed-страниц (работает из облака) ───
EMBED_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept-Language": "en-US,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


def _parse_embed(html: str) -> tuple[str, str]:
    """Подпись и лайки из контент-варианта embed/captioned → (подпись, лайки)."""
    import html as _html
    likes = ""
    m = re.search(r'data-log-event="likeCountClick"[^>]*>\s*([\d][\d\s,.K]*)\s*likes', html)
    if m:
        likes = m.group(1).strip()
    cap = ""
    m = re.search(r'CaptionUsername"[^>]*>[^<]*</a>(?:\s*<br\s*/?>\s*){2}(.*?)<div class="CaptionComments"',
                  html, re.S)
    if m:
        cap = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", m.group(1)))).strip()
    return cap, likes


def enrich_posts_via_embed(posts: list[dict]) -> tuple[int, str]:
    """Дотягивает полные подписи/лайки из instagram.com по кодам постов.

    Нужен доступ к instagram.com (облако/VPS вне РФ). С локальной российской
    сети первый же запрос падает ConnectionReset — функция тихо сдаётся,
    остаются подписи из сниппетов поисковиков.
    """
    if not posts:
        return 0, ""
    ok, err = 0, ""
    for p in posts:
        code = p.get("shortcode") or ""
        if not code:
            continue
        kind = "reel" if p.get("is_video") else "p"
        cap, likes = "", ""
        for _attempt in range(3):       # эмбед иногда отдаёт урезанный вариант — повторяем
            try:
                r = requests.get(f"https://www.instagram.com/{kind}/{code}/embed/captioned/",
                                 headers=EMBED_HEADERS, timeout=20)
            except requests.RequestException as e:
                err = type(e).__name__
                break                   # сеть до instagram.com закрыта — дальше незачем
            if not r.ok:
                err = f"HTTP {r.status_code}"
                time.sleep(1.5)
                continue
            cap, likes = _parse_embed(r.text)
            if cap or likes:
                break
            time.sleep(1.2)
        else:
            continue
        if not cap:
            # эмбед не дал подпись — пробуем oembed (title = полная подпись)
            try:
                ro = requests.get("https://www.instagram.com/api/v1/oembed/",
                                  params={"url": f"https://www.instagram.com/{kind}/{code}/"},
                                  headers={"User-Agent": EMBED_HEADERS["User-Agent"]},
                                  timeout=15)
                if ro.ok:
                    cap = (ro.json().get("title") or "").strip()
            except Exception:  # noqa: BLE001
                pass
        if cap and len(cap) > len(p.get("caption") or ""):
            p["caption"] = cap
            ok += 1
        if likes:
            p["likes"] = likes
        time.sleep(0.5)
    return ok, err


LAST_FETCH: dict[str, str] = {}   # «HTTP 200» / «ошибка: Timeout» — почему движок молчит


def _fetch_serp(engine: str, url: str, params: dict, timeout: int = 25,
                cookies: dict | None = None) -> str:
    try:
        r = requests.get(url, params=params, timeout=timeout, cookies=cookies,
                         headers={"User-Agent": SEARCH_UA,
                                  "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8"})
    except requests.RequestException as e:
        LAST_FETCH[engine] = f"ошибка: {type(e).__name__}"
        return ""
    LAST_FETCH[engine] = f"HTTP {r.status_code}"
    return r.text if r.ok else ""


def _bing_fetch(query: str, first: int = 1, mkt: str = "") -> str:
    params: dict = {"q": query, "count": 30, "first": first}
    cookies = None
    if mkt:   # en-US рынок: российский может не показывать домены Meta
        params.update({"setmkt": mkt, "cc": "US", "mkt": mkt})
        cookies = {"_EDGE_S": f"mkt={mkt.lower()}"}
    else:
        params["setlang"] = "ru"
    return _fetch_serp("bing", "https://www.bing.com/search", params, cookies=cookies)


def _yahoo_fetch(query: str, b: int = 1) -> str:
    return _fetch_serp("yahoo", "https://search.yahoo.com/search", {"p": query, "b": b}, timeout=12)


def _google_fetch(query: str) -> str:
    return _fetch_serp("google", "https://www.google.com/search",
                       {"q": query, "num": "30", "hl": "ru"},
                       cookies={"SOCS": "CAESHAgBEhIaAB",
                                "CONSENT": "YES+cb.20210328-17-p0.en+FX+669"})


def _bing_rss_fetch(query: str, mkt: str = "") -> str:
    params: dict = {"q": query, "format": "rss", "count": 30}
    cookies = None
    if mkt:
        params["mkt"] = mkt
        cookies = {"_EDGE_S": f"mkt={mkt.lower()}"}
    else:
        params["setlang"] = "ru"
    return _fetch_serp("bing_rss", "https://www.bing.com/search", params, cookies=cookies)


def _ddg_fetch(query: str) -> str:
    return _fetch_serp("ddg", "https://html.duckduckgo.com/html/", {"q": query})


def _yandex_fetch(query: str) -> str:
    return _fetch_serp("yandex", "https://yandex.ru/search/", {"text": query})


def _jina_ddg_fetch(query: str) -> str:
    """ddg-выдача через r.jina.ai: другой IP → капча DuckDuckGo не срабатывает."""
    from urllib.parse import urlencode
    page = _jina_fetch("https://html.duckduckgo.com/html/?" + urlencode({"q": query}))
    LAST_FETCH["jina_ddg"] = "через r.jina.ai" if page else "пусто/отказ"
    return page


# порядок: в облаке google/ddg/yandex упираются в капчу Azure-IP, bing не
# отдаёт результатов по site:instagram.com с датацентров, поэтому yahoo
# (живой с IP GitHub Actions) и jina_ddg (ddg через r.jina.ai — другой IP,
# капча обходится; проверено:4 кода с одного запроса) идут раньше них
ENGINES = ("bing", "bing_rss", "yahoo", "jina_ddg", "google", "ddg", "yandex")
ANTIBOT_RE = re.compile(r"captcha|unusual traffic|anomaly-detection"
                        r"|/sorry/|Enable JavaScript and cookies"
                        r"|bots use DuckDuckGo|complete the following challenge"
                        r"|переадресация не будет выполнена|if the redirection is not", re.I)


def _engine_queries(engine: str, username: str) -> list[dict]:
    site = f"site:instagram.com/{username}"
    # целевые пути: site: без пути отдаёт ПРОФИЛЬ (ig>0, кодов0 — беда14.12),
    # а /reel/ и /p/ под профилем — это сами посты с кодами в выдаче
    paths = [{"q": f"site:instagram.com/{username}/reel/"},
             {"q": f"site:instagram.com/{username}/p/"}]
    if engine in ("bing", "bing_rss"):
        return [{"q": site}, {"q": f"{site} reel"}, *paths,
                {"q": site, "mkt": "en-US"}, {"q": f"{username} instagram"}]
    if engine == "yahoo":
        # yahoo живёт с IP GitHub Actions, но site:-запросы подряд может резать
        # HTTP500 — ниже повтор с паузой; поэтому запросов побольше
        return [{"q": site}, {"q": f"{site} reel"}, *paths,
                {"q": site, "b": 11}, {"q": f"{username} instagram"}]
    if engine == "jina_ddg":
        # ddg напрямую с датацентра = капча202, через r.jina.ai — рабочая выдача
        return [{"q": site}, {"q": f"{site} reel"}, *paths,
                {"q": f"{username} instagram"}]
    # капченые движки (Azure-IP): не тратим на них много запросов
    return [{"q": site}, {"q": f"{site} reel"}, paths[0]]


def _engine_fetch(engine: str, p: dict) -> str:
    q = p["q"]
    if engine == "bing":
        return _bing_fetch(q, first=p.get("first", 1), mkt=p.get("mkt", ""))
    if engine == "bing_rss":
        return _bing_rss_fetch(q, mkt=p.get("mkt", ""))
    if engine == "yahoo":
        return _yahoo_fetch(q, b=p.get("b", 1))
    if engine == "google":
        return _google_fetch(q)
    if engine == "ddg":
        return _ddg_fetch(q)
    if engine == "yandex":
        return _yandex_fetch(q)
    if engine == "jina_ddg":
        return _jina_ddg_fetch(q)
    return ""


def _page_stats(page: str, username: str) -> str:
    """Короткая статистика страницы выдачи: понять, где именно пусто."""
    cl = _clean_page(page)
    codes = {c for _pos, c, _k in _code_positions(cl)}
    snip_all = len(SNIPPET_RE.findall(cl))
    snip_me = len(_snippets_with_pos(cl, username))
    tm = re.search(r"<title>(.*?)</title>", page, re.S | re.I)
    title = re.sub(r"\s+", " ", tm.group(1)).strip()[:50] if tm else "?"
    nores = " · «no results»" if re.search(
        r"no results|ничего не найдено|не найдено совпадений|did not match", cl, re.I) else ""
    return (f"len={len(page)}, ig={cl.count('instagram.com/')}, код={len(codes)}, "
            f"снип={snip_me}/{snip_all}, title=\x22{title}\x22{nores}")


def _engine_posts(engine: str, username: str) -> list[dict]:
    """Опрашивает движок по нескольким запросам и собирает посты этого аккаунта."""
    found: dict[str, dict] = {}
    dbg = []
    for idx, p in enumerate(_engine_queries(engine, username), 1):
        html_page = _engine_fetch(engine, p)
        if engine == "yahoo" and "500" in LAST_FETCH.get(engine, ""):
            # yahoo любит отдать500 подряд на site:-запросах — ждём и повторяем
            time.sleep(2.5)
            html_page = _engine_fetch(engine, p)
        if not html_page:
            dbg.append(LAST_FETCH.get(engine, "нет ответа"))
            continue
        _dump_serp(engine, idx, html_page)
        if engine == "bing_rss":
            posts, rss_stats = _posts_from_rss(html_page, username)
            dbg.append(f"{LAST_FETCH.get(engine, 'HTTP ?')}, {rss_stats}")
        else:
            posts = _posts_from_page(html_page, username)
            if posts:
                dbg.append(f"{LAST_FETCH.get(engine, 'HTTP ?')}, постов={len(posts)} · {_page_stats(html_page, username)}")
            elif ANTIBOT_RE.search(html_page[:300000]):
                dbg.append("капча/антибот")
            else:
                dbg.append(f"{LAST_FETCH.get(engine, 'HTTP ?')}, постов=0 · {_page_stats(html_page, username)}")
        for pp in posts:
            found.setdefault(pp["shortcode"], pp)
        time.sleep(0.6)
    SERP_DEBUG[engine] = "; ".join(dbg) or "пусто"
    return list(found.values())


def fetch_posts_via_search(username: str, cfg: dict) -> tuple[dict, list[dict], str]:
    """Сбор постов из выдачи поисковиков (без VPN, без прокси, без instagram.com).

    Движки опрашиваются по порядку ENGINES; после 10 собранных кодов остальные
    пропускаются (диагностика по ним помечается как «пропущен»).
    """
    if not username:
        return {}, [], ""
    for k in ENGINES:
        SERP_DEBUG.setdefault(k, "")
    posts: list[dict] = []
    used: list[str] = []
    for engine in ENGINES:
        if len({p["shortcode"] for p in posts}) >= 10:
            SERP_DEBUG[engine] = "пропущен (уже собрано 10+ постов)"
            continue
        try:
            got = _engine_posts(engine, username)
        except Exception as e:  # noqa: BLE001
            print(f"  ! поисковик {engine} упал на извлечении: {type(e).__name__}: {str(e)[:60]}")
            got = []
        if got:
            have = {p["shortcode"] for p in posts}
            posts.extend(p for p in got if p["shortcode"] not in have)
            used.append(engine)
        SERP_DEBUG[engine] = SERP_DEBUG[engine] or "пусто/блок"
    # один и тот же пост поисковики индексируют под старым и новым кодом —
    # оставляем по одному на подпись (приоритет — свежий/видео)
    uniq: dict[str, dict] = {}
    for p in sorted(posts, key=lambda x: (x.get("published") or "", x.get("is_video", False)), reverse=True):
        key = re.sub(r"[^\wа-яё]+", " ", (p.get("caption") or "").lower()).strip()[:55]
        uniq.setdefault(key or p["shortcode"], p)
    posts = list(uniq.values())
    if not posts:
        return {}, [], ""
    profile = {"username": username, "url": f"https://www.instagram.com/{username}/",
               "resolved_by": "+".join(used), "method": "сниппеты поисковиков: " + "+".join(used)}
    return profile, posts, "+".join(used)


# ── Сборка: выбираем путь и превращаем посты во фрагменты ────────────────────
def collect_instagram(person: str, username: str, cfg: dict) -> tuple[dict, list[WebItem], list[Fragment]]:
    icfg = cfg.get("collect", {}).get("instagram", {})
    method = icfg.get("method", "auto")        # auto | direct | jina | manual
    max_posts = int(icfg.get("max_posts", 60))

    profile, posts = ({}, [])
    used = ""
    if method in ("auto", "direct"):
        profile, posts = fetch_profile(username, cfg) if username else ({}, [])
        used = "direct" if posts else ""

    if not posts and method in ("auto", "bing", "search") and username:
        bprof, bposts, bm = fetch_posts_via_search(username, cfg)
        if bposts:
            profile, posts, used = bprof, bposts, bm
            print(f"  ✓ Instagram: {len(bposts)} постов из выдачи поисковиков ({bm}; сниппеты, без VPN)")
        else:
            print(f"  ! поисковики не дали постов (@{username}): "
                  + ", ".join(f"{e} {SERP_DEBUG.get(e) or '—'}" for e in ENGINES))

    if not posts and method in ("auto", "jina", "search") and username:
        print(f"  ↻ поисковики постов не дали — пробую r.jina.ai + DuckDuckGo Lite для @{username}")
        jprof, jposts, jm = fetch_posts_via_jina(username, cfg)
        if jposts:
            profile, posts, used = jprof, jposts, jm

    # полные подписи из instagram.com — если сеть до него не закрыта (облако/VPS)
    if posts and used != "direct":
        n_enr, _err = enrich_posts_via_embed(posts)
        if n_enr:
            print(f"  ↗ полные подписи из instagram.com: {n_enr}/{len(posts)}")

    # один и тот же пост приходит двумя кодами (repost/перезалив): подписи после
    # обогащения уже полные — склеиваем по тексту, иначе дубль в досье
    if len(posts) > 1:
        seen: set[str] = set()
        deduped: list[dict] = []
        for p_ in posts:
            key = re.sub(r"[^\wа-яё]+", " ", (p_.get("caption") or "").lower()).strip()[:55]
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            deduped.append(p_)
        if len(deduped) != len(posts):
            print(f"  ~ дубли подписей сняты: {len(posts)} → {len(deduped)}")
            posts = deduped

    items, fragments = [], []
    for p in posts[:max_posts]:
        url = p.get("url") or f"https://www.instagram.com/{username}/"
        items.append(WebItem(platform="instagram", url=url, title=(p.get("caption") or "")[:80],
                             author=username, published=p.get("published", ""),
                             text=p.get("caption", ""),
                             meta={k: v for k, v in p.items() if k != "caption"}))
        cap = (p.get("caption") or "").strip()
        if cap:
            fragments.append(Fragment(
                id=stable_id("ig", p.get("shortcode") or cap[:40]), source="instagram", person=person,
                platform="instagram", url=url, title="", author=username,
                published=p.get("published", ""), kind="caption",
                text=cap[:4000],
                meta={"shortcode": p.get("shortcode"), "is_video": p.get("is_video", False),
                      "method": used or "direct"},
            ))
    if profile:
        profile["method"] = used or "direct"
    return profile, items, fragments


# ── Путь 3: ручной импорт ────────────────────────────────────────────────────
def import_person_header(path: str) -> str:
    """Первая строка «# person: …» файла импорта ('' если нет/нет файла).
    Позволяет не подсовывать посты одного человека досье другого."""
    try:
        with open(path, encoding="utf-8") as f:
            for _ in range(10):
                line = f.readline()
                if not line:
                    break
                if line.lower().startswith("# person:"):
                    return line.split(":", 1)[1].strip()
                if line.strip() and not line.startswith("#"):
                    break           # данные пошли — заголовка нет
    except OSError:
        return ""
    return ""


def import_instagram_file(person: str, path: str, username: str = "") -> list[Fragment]:
    """Ручной импорт: строки «ссылка<TAB>текст» или «ссылка | текст» или просто текст."""
    fragments: list[Fragment] = []
    for i, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines()):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, text = "", line
        for sep in ("\t", " | "):
            if sep in line:
                head, tail = line.split(sep, 1)
                if "instagram.com" in head or head.startswith("http"):
                    url, text = head.strip(), tail.strip()
                    break
        fragments.append(Fragment(
            id=stable_id("igfile", str(i), text[:80]), source="instagram", person=person,
            platform="instagram", url=url or "manual-import", title="",
            author=username, kind="caption", text=text,
            meta={"manual": True, "line": i},
        ))
    return fragments
