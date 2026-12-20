"""YouTube-коллектор: поиск видео, загрузка субтитров (ручных/авто), разбиение на фрагменты.

Работает через yt-dlp (CLI). Ключи API не нужны, из РФ работает без VPN.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import requests

from ..core.models import Fragment, WebItem
from ..core.utils import chunk_text, stable_id
from .transcribe import transcribe_local

YTDLP = shutil.which("yt-dlp") or shutil.which("yt_dlp") or "yt-dlp"


def _run(args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def _cookies_args(cfg: dict) -> list[str]:
    """cookies + опциональные доп. аргументы yt-dlp (напр. выбор player_client).

    Если YouTube отвечает «Sign in to confirm you're not a bot» (частая история
    для серверных/VPN-IP), нужен cookies.txt из браузера (YT_COOKIES или
    collect.youtube.cookies_file в config.yaml).
    """
    ycfg = cfg.get("collect", {}).get("youtube", {})
    c = ycfg.get("cookies_file") or os.environ.get("YT_COOKIES", "")
    args = ["--cookies", c] if c else []
    if ycfg.get("player_client"):
        args += ["--extractor-args", f"youtube:player_client={ycfg['player_client']}"]
    return args


def search_videos(query: str, cfg: dict) -> list[dict]:
    ycfg = cfg.get("collect", {}).get("youtube", {})
    n = int(ycfg.get("max_videos", 25))
    args = [YTDLP, f"ytsearch{n}:{query}", "--dump-json", "--flat-playlist",
            "--no-warnings", "--skip-download", "--ignore-errors", *_cookies_args(cfg)]
    res = _run(args, timeout=300)
    out = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("_type") == "playlist" and d.get("entries"):
            out.extend(e for e in d["entries"] if e)
        else:
            out.append(d)
    return out


def _ytdlp_url(kind: str, vid: str) -> str:
    if kind == "channel":
        return f"https://www.youtube.com/channel/{vid}/videos"
    if kind == "handle":
        return f"https://www.youtube.com/{vid}/videos"
    return vid  # уже готовая ссылка


# ── Константы фильтра «спикер vs интервьюер» и чистки транскрипта ────────────
QUESTION_STARTERS = r"^(?:а\s+|ну\s+|и\s+|так\s+)?(?:как|почему|зачем|что|кто|где|когда|куда|сколько|какой|какая|какое|какие|чем|кому|отчего)"
SPEAKER_MARKERS = (r"^(?:то есть|например|потому что|я думаю|на самом деле|смотри|мне кажется|ну смотри|"
                   r"я не|когда ты|в общем|в итоге|у меня|мы |я бы|да нет|не, ну|ну, ну|вот и|да, но|"
                   r"кстати|во-первых|первое|слушай, ну|скорее|веря|просто|значит)")
STOP_QUESTIONS = (r"^(?:что\?|да\?|нет\?|правда\?|как\?|что произошло\?|и что\?|а что\?|"
                  r"что это\?|как так\?|почему\?|зачем\?|кто\?|где\?|когда\?)")
ADDRESS_RE = r"\b(?:ты|тебя|тебе|тобой|вы|вам|вас|твой|твоя|твоё|твое|твои|ваш|ваша|ваше|ваши)\b"
FIRST_PERSON_RE = r"\b(?:я|меня|мне|мой|моя|моё|мое|мои)\b"
QWORD_RE = r"\b(?:почему|зачем|как|кто|куда|сколько|какой|какая|какое|какие|в чём|в чем|кому|где|отчего)\b"

# штампы авто-субтитров и «говорилки», которых нет в нормальном тексте
SUB_NOISE_RE = re.compile(r"\[\s*(?:музыка|аплодисменты|смех|фыркает|пауза|целование|неразборчиво|аплодирует)[^\]]*\]", re.I)
REPEAT_WORDS_RE = re.compile(r"\b(\w{1,12})\s+\1\b", re.I)


def _vtt_to_text(vtt: str) -> str:
    lines, out, seen = vtt.splitlines(), [], []
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith(("WEBVTT", "NOTE", "Kind:", "Language:", "STYLE")):
            continue
        if "-->" in s or s.startswith("align:") or s.startswith("position:"):
            continue
        s = re.sub(r"<[^>]+>", "", s)          # <c>, <00:00:01.000>
        s = re.sub(r"\s+", " ", s).strip()
        if not s:
            continue
        # авто-субтитры дублируют строки — убираем подряд идущие повторы
        if out and (s == out[-1] or s in seen[-2:]):
            continue
        out.append(s)
        seen.append(s)
    text = " ".join(out)
    return clean_transcript(re.sub(r"\s+", " ", text).strip())


LAST_ERROR = ""   # "botcheck" | "" — чтобы вызывающий код мог подсказать про cookies

# Публичные Invidious-инстансы: отдают captions API без ботчека плеера.
# Проверено живым12.2026: yt.chocolatemoo53.com (VTT отдаёт); остальные —
# запас (инстансы часто падают, порядок имеет значение)
_INVIDIOUS_HOSTS = ("yt.chocolatemoo53.com", "yewtu.be", "invidious.tiekoetter.com")
_UA = {"User-Agent": "Mozilla/5.0 (compatible; dossier-agent/1.0)"}


def _invidious_transcript(video_url: str) -> tuple[str, str]:
    """Субтитры через публичные Invidious-инстансы — обход «вы не бот».

    YouTube режет плеер с IP датацентра даже с валидными cookies; инстансы
    отдают тот же captions API со своей стороны. Возвращает (текст, язык).
    """
    m = re.search(r"(?:v=|/shorts/|/embed/|youtu\.be/)([\w-]{11})", video_url)
    vid = m.group(1) if m else (video_url[-11:] if len(video_url) >= 11 else "")
    if not vid:
        return "", ""
    for host in _INVIDIOUS_HOSTS:
        base = f"https://{host}/api/v1/captions/{vid}"
        try:
            r = requests.get(base, timeout=20, headers=_UA)
            if r.status_code != 200 or not r.text.lstrip().startswith("{"):
                continue
            caps = (r.json() or {}).get("captions") or []
            if not caps:
                continue

            def _rank(c: dict) -> int:
                lc = (c.get("languageCode") or "").lower()
                lbl = (c.get("label") or "").lower()
                if lc == "ru" or "русск" in lbl or "russian" in lbl:
                    return 0
                if lc == "en" or "english" in lbl:
                    return 1
                return 2

            caps.sort(key=_rank)
            for c in caps[:3]:
                url = c.get("url") or ""
                if url.startswith("/"):
                    url = f"https://{host}{url}"
                rr = requests.get(url, timeout=30, headers=_UA)
                if rr.status_code == 200 and ("-->" in rr.text or len(rr.text) > 300):
                    text = _vtt_to_text(rr.text)
                    if text:
                        lang = (c.get("languageCode") or "?")
                        print(f"  ~ субтитры через Invidious ({host}, {lang}): {len(text)} симв.")
                        return text, lang
        except Exception:  # noqa: BLE001 — инстанс умер/закрылся — пробуем следующий
            continue
    return "", ""


def fetch_transcript(video_url: str, cfg: dict) -> tuple[str, str]:
    """Возвращает (текст субтитров, язык). Пустые строки — если субтитров нет.

    Если YouTube требует «Sign in to confirm you're not a bot» — один раз пробуем
    другой player_client (tv / web_safari), а затем сообщаем через LAST_ERROR.
    """
    global LAST_ERROR
    LAST_ERROR = ""
    ycfg = cfg.get("collect", {}).get("youtube", {})
    langs = ",".join(ycfg.get("languages", ["ru", "en"]))
    base = [YTDLP, video_url, "--skip-download", "--write-subs", "--write-auto-subs",
            "--sub-langs", langs, "--sub-format", "vtt/best",
            "--no-warnings", "--ignore-errors", *_cookies_args(cfg)]

    attempts = [base]
    if not ycfg.get("player_client"):
        attempts.append(base + ["--extractor-args", "youtube:player_client=tv,web_safari"])

    last_err = ""
    for args in attempts:
        tmp = tempfile.mkdtemp(prefix="yt_subs_")
        try:
            res = _run(args + ["-o", os.path.join(tmp, "%(id)s.%(ext)s")], timeout=300)
            out = (res.stderr or "") + "\n" + (res.stdout or "")
            vtts = sorted(Path(tmp).glob("*.vtt"))
            if vtts:
                vtts.sort(key=lambda p: (0 if ".ru" in p.name else 1, -p.stat().st_size))
                chosen = vtts[0]
                text = _vtt_to_text(chosen.read_text(encoding="utf-8", errors="ignore"))
                lang = "ru" if ".ru" in chosen.name else ("en" if ".en" in chosen.name else "?")
                return text, lang
            if "Sign in to confirm" in out:
                LAST_ERROR = "botcheck"
            if not vtts:
                lines = [l.strip() for l in out.splitlines() if l.strip()]
                last_err = next((l for l in lines if "ERROR" in l),
                                lines[-1] if lines else "yt-dlp молча не предложил субтитров")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    # yt-dlp упёрся (ботчек/нет подписей) — пробуем Invidious-инстансы
    text, lang = _invidious_transcript(video_url)
    if text:
        LAST_ERROR = ""  # субтитры получены — напоминание про cookies не нужно
        return text, lang
    if LAST_ERROR != "botcheck":
        print(f"  ~ субтитры не скачались ({video_url[-11:]}): {last_err[:160]}")
    return "", ""


def clean_transcript(text: str) -> str:
    """Убирает служебные пометки субтитров и схлопывает речевые повторы («э э», «>>»)."""
    t = SUB_NOISE_RE.sub(" ", text or "")
    t = re.sub(r">>+", " ", t)
    t = re.sub(r"\bэ{1,2}\b(?:\s+э{1,2}\b)*|\bэм+\b", " ", t)
    t = re.sub(r"\s+", " ", t)
    for _ in range(2):
        t = REPEAT_WORDS_RE.sub(r"\1", t)
    return t.strip()


def _strip_address(s: str) -> str:
    """Убираем обращение «Слушай,» / «Скажи,» в начале вопроса."""
    return re.sub(r"^(?:слушай|скажи|расскажи|ну|а|и|смотри|вот),?\s+", "", s.strip(), flags=re.I)


def is_interviewer_question(s: str) -> bool:
    """Похоже ли предложение на вопрос ведущего гостю (а не на реплику спикера / риторический хвост)."""
    low = s.lower().strip()
    words = re.findall(r"[\w\u0400-\u04FF]+", low)
    if len(words) < 4 or len(low) < 18:
        return False
    if re.match(STOP_QUESTIONS, low):
        return False
    if re.match(SPEAKER_MARKERS, low):
        return False
    # «, да?» / «, правильно?» — риторические хвостики спикера
    if re.search(r",\s*(?:да|правда|нет|правильно|не так ли)\?$", low):
        return False
    # говорит о себе от первого лица, а не спрашивает гостя
    if re.search(FIRST_PERSON_RE, low) and not re.search(r"\b(?:скажи мне|расскажи мне|объясни мне)\b", low):
        return False
    has_address = bool(re.search(ADDRESS_RE, low))
    has_q_word = bool(re.search(QWORD_RE, low))
    if not (has_address or has_q_word):
        return False
    return ("?" in s) or bool(re.match(QUESTION_STARTERS, low))


def split_qa(transcript: str, max_chars: int = 900) -> list[tuple[str, str]]:
    """Разбиение транскрипта интервью на пары (вопрос интервьюера, ответ гостя).

    Вопрос = предложение с «?», прошедшее фильтр is_interviewer_question
    (отсеиваются риторические хвостики и реплики спикера от первого лица).
    Ответ = предложения после вопроса до следующего вопроса.
    Если валидных пар меньше двух — возвращаем [] и работаем обычными чанками.
    """
    sentences = re.split(r"(?<=[.!?…])\s+", re.sub(r"\s+", " ", transcript).strip())
    pairs, cur_q, cur_a = [], "", []
    for s in sentences:
        if is_interviewer_question(s):
            if cur_q and cur_a:
                # новый вопрос закрывает предыдущую пару
                pairs.append((cur_q, " ".join(cur_a).strip()))
            # если до этого был вопрос без ответа — он перекрывается новым вопросом
            cur_q, cur_a = _strip_address(s), []
        else:
            cur_a.append(s)
    if cur_q and cur_a:
        pairs.append((cur_q, " ".join(cur_a).strip()))
    # отбрасываем пары без вопроса или с ответом-огрызком
    pairs = [(q, a) for q, a in pairs if q and len(a) > 40]
    if len(pairs) < 2:
        return []
    out = []
    for q, a in pairs:
        for piece in chunk_text(a, max_chars) or ([a] if a else []):
            out.append((q, piece))
    return out


def _is_question(s: str) -> bool:  # обратная совместимость
    return is_interviewer_question(s)


# ── Отбор видео: интервью С человеком, а не обзоры/реакции О нём ─────────────
REVIEW_MARKERS = (
    r"\bобзор\b", r"\bразбор\b", r"\bреакци[яию]\b", r"\bмнение о\b", r"\bотзыв\b",
    r"\bкритик[аиуе]?\b", r"\bпочему\b.*\bплох", r"\bза что\b.*\bкритик", r"\bпсихологическ\w+ портрет\b",
    r"\bкто такой\b", r"\bкто такая\b", r"\bбиография\b", r"\bистория жизни\b", r"\bфакты о\b",
    r"\bчто случилось с\b", r"\bразоблачени\w+", r"\bслив\b", r"\bскандал\b",
    r"\bреклама скама\b", r"\bскам\b",
)
INTERVIEW_MARKERS = (
    r"\bинтервью\b", r"\bразговор\b", r"\bбеседа\b", r"\bдиалог\b", r"\bподкаст\b",
    r"\bв гостях\b", r"\bгость\b", r"\bотвечает\b", r"\bрассказал\b", r"\bрассказывает\b",
    r"\bо жизни\b", r"\bо работе\b", r"\bо себе\b", r"\bбольшое интервью\b", r"\bлекция\b",
)


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower())


def _translit(text: str) -> str:
    table = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
             "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
             "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
             "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
             "я": "ya"}
    return "".join(table.get(ch, ch) for ch in (text or "").lower())


def _name_regex(person: str) -> str:
    """«Илья Варламов» -> «варламов», «илья<пробел>варламов», «varlamov»: кириллица + латиница."""
    parts = [t for t in re.split(r"\W+", person or "") if len(t) >= 3]
    if not parts:
        return ""
    variants: set[str] = set()
    for i, tok in enumerate(parts):
        tok = tok.lower()
        variants.add(re.escape(tok))
        lat = _translit(tok)
        if lat and lat != tok and re.fullmatch(r"[a-z]+", lat):
            variants.add(re.escape(lat))
    if len(parts) >= 2:
        name, surname = parts[0].lower(), parts[-1].lower()
        variants.add(re.escape(name) + r"\W+" + re.escape(surname))
        variants.add(re.escape(_translit(name)) + r"\W+" + re.escape(_translit(surname)))
    return "(?:" + "|".join(sorted(variants, key=len)) + ")"


def _channel_is_person(channel: str, person: str) -> bool:
    """Канал принадлежит самому человеку (сравнение с транслитерацией: «varlamov»)."""
    ch = _norm(channel)
    if not ch:
        return False
    toks = [t for t in re.split(r"\W+", _translit(person)) if len(t) >= 4]
    return any(t in ch for t in toks)


def interview_verdict(v: dict, person: str) -> tuple[str, str]:
    """'ok' — это интервью/разговор С человеком; 'review' — обзор/реакция О нём; 'unclear'.

    Возвращает (вердикт, причина).
    """
    title = _norm(v.get("title") or "")
    channel = _norm(v.get("channel") or v.get("uploader") or "")
    name = _name_regex(person)
    if not name:
        return "ok", ""

    # 0) нарезка/клип — это не интервью целиком, даже если это его канал
    if re.search(r"\(\s*(?:clip|нарезка|момент\w*|фрагмент)\s*\)|\bнарезк\w+|\bлучшие момент\w+|\bклип\w*\b|#shorts\b", title):
        return "review", "нарезка/клип из интервью, а не интервью целиком"

    # 1) канал самого человека — это его контент
    if _channel_is_person(channel, person):
        if re.search(name, title):
            return "ok", "канал этого человека"
        # выпуск с другим гостем: «Шульман: …», «Кац — о …» → человек здесь ведущий, говорит не он
        m = re.match(r"^\s*([\w\u0400-\u04FF]+)[\s:]", title)
        if m and len(m.group(1)) >= 4 and m.group(1) not in ("интервью", "разговор", "почему", "как", "что", "самые", "самое"):
            if re.search(r"(?:интервью|разговор|беседа|подкаст|\?|—|:)", title) and not re.search(r"(?:влог|истории|обзор|итоги|новости|стрим)", title):
                return "review", f"канал этого человека, но гость — другой («{m.group(1)}»): он тут ведущий"
        return "ok", "канал этого человека"

    # 2) «интервью с X», «разговор с X», «поговорили с X», «у X спросили» — всегда интервью с ним
    if re.search(r"(?:интервью|разговор|беседа|подкаст|поговори\w*|пообщал\w*|спросил\w*|встретил\w*)\s+(?:с|со|у|об)\s+(?:\S+\s+){0,2}" + name, title):
        return "ok", "интервью с этим человеком"

    has_interview = any(re.search(pat, title) for pat in INTERVIEW_MARKERS)
    has_review = any(re.search(pat, title) for pat in REVIEW_MARKERS)

    # 3) заголовок-обзор: «реакция на…», «обзор…», «психологический портрет», «реклама скама» и т.п.
    if has_review:
        # исключение: «X и Y — интервью» / «Разговор с X» — это интервью, даже если в названии есть «скандал»
        if has_interview and re.search(r"(?:интервью|разговор|беседа|подкаст)", title) and not re.search(
                r"(?:реакци|обзор|разбор|мнение о|отзыв|критик|портрет|биографи|кто такой|факты о|разоблач|слив|реклама скама)", title):
            return "ok", "интервью с этим человеком"
        return "review", "заголовок сформулирован как обзор/мнение о нём"

    # 4) заголовок-интервью с участием человека: «X и Y — о…», «X. Большой разговор…», «X — о работе…»
    np = re.search(name, title)
    if np:
        before, after = title[:np.start()], title[np.end():]
        if re.search(r"(?:обзор|разбор|реакция|мнение|отзыв|критика|почему|за что|кто такой|биография|факты)\s*$", before):
            return "review", "перед именем — формулировка обзора/реакции"
        if has_interview:
            return "ok", "человек — участник интервью/разговора"
        # «X — о чём-то», «X: про жизнь» — рассказывает сам
        if re.match(r"^\s*(?:[:\-—–.,|/]|\bin\b)?\s*(?:о|об|про)\b", after) or re.search(
                r"(?:рассказ\w*|отвеча\w*|говорит|о жизни|о работе|о себе|о деньгах|о политике|о музыке|о кино|о войне)", title):
            return "ok", "человек — рассказчик в этом видео"
        return "ok", "имя в заголовке"

    # 5) имени нет в заголовке вообще, а в канале — не он: это стороннее видео, не берём
    return "unclear", "имя не названо в заголовке — вероятно, материал третьих лиц"


def filter_interview_videos(videos: list[dict], person: str) -> tuple[list[dict], list[tuple[str, str, str]]]:
    """Оставляет только видео-интервью с человеком. Возвращает (оставленные, [(ссылка, заголовок, причина)])."""
    kept, dropped = [], []
    for v in videos:
        verdict, why = interview_verdict(v, person)
        url = v.get("url") or (f"https://www.youtube.com/watch?v={v.get('id')}" if v.get("id") else "")
        if verdict == "ok":
            kept.append(v)
        else:
            dropped.append((url, v.get("title") or "", why or verdict))
    return kept, dropped


def collect_youtube(person: str, query: str, cfg: dict, url: str | None = None,
                    manual_transcript: str | None = None) -> tuple[list[WebItem], list[Fragment]]:
    """Собирает видео по запросу. Возвращает (видео-метаданные, фрагменты)."""
    ycfg = cfg.get("collect", {}).get("youtube", {})
    max_dur = int(ycfg.get("max_duration_sec", 14400))
    min_dur = int(ycfg.get("min_duration_sec", 120))
    max_videos = int(ycfg.get("max_videos", 25))

    videos: list[dict] = []
    if url:
        res = _run([YTDLP, url, "--dump-json", "--no-warnings", "--skip-download",
                    "--ignore-errors", *_cookies_args(cfg)], timeout=300)
        for line in res.stdout.splitlines():
            if line.strip().startswith("{"):
                try:
                    videos.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    else:
        videos = search_videos(query, cfg)

    items: list[WebItem] = []
    fragments: list[Fragment] = []
    processed = 0
    skipped_irrelevant = 0
    name_tokens = []
    for t in re.split(r"\W+", person or ""):
        if len(t) >= 4:
            name_tokens.append(t.lower())
            lat = _translit(t)
            if lat and lat != t.lower():
                name_tokens.append(lat)
    name_tokens = list(dict.fromkeys(name_tokens))

    def is_relevant(v: dict) -> bool:
        """Видео про этого человека: он в названии, в канале или в описании (кириллица или латиница)."""
        hay = " ".join([v.get("title") or "", v.get("channel") or v.get("uploader") or "",
                        (v.get("description") or "")[:500]]).lower()
        return any(t in hay for t in name_tokens) or not name_tokens

    if not url and not ycfg.get("include_reviews", False):
        # оставляем только интервью С человеком; обзоры/реакции о нём — выбрасываем
        videos, dropped_videos = filter_interview_videos(videos, person)
        for durl, dtitle, why in dropped_videos[:6]:
            print(f"  – пропущено: {dtitle[:64]} — {why}")
        if len(dropped_videos) > 6:
            print(f"  – ... и ещё {len(dropped_videos) - 6} похожих видео пропущено")

    for v in videos:
        if processed >= max_videos:
            break
        vid = v.get("id") or ""
        vurl = v.get("url") or (f"https://www.youtube.com/watch?v={vid}" if vid else "")
        if vurl and not vurl.startswith("http"):
            vurl = "https://www.youtube.com" + vurl
        if not vurl:
            continue
        dur = v.get("duration") or 0
        if dur and (dur < min_dur or dur > max_dur):
            continue
        if not url and not is_relevant(v):
            skipped_irrelevant += 1
            continue
        processed += 1
        title = v.get("title") or ""
        author = v.get("channel") or v.get("uploader") or ""
        published = str(v.get("upload_date") or "")
        items.append(WebItem(platform="youtube", url=vurl, title=title, author=author,
                             published=published, text=(v.get("description") or "")[:4000],
                             meta={"id": vid, "duration": dur}))

        transcript, lang = manual_transcript if (manual_transcript and url) else ("", "")
        if not transcript:
            time.sleep(1.5)  # YouTube режет частые запросы плеера с одного IP
            transcript, lang = fetch_transcript(vurl, cfg)
            if LAST_ERROR == "botcheck" and not transcript:
                print("  ! YouTube требует подтверждения «вы не бот» (частое на серверных/VPN-IP). "
                      "Нужны cookies из браузера: сохраните cookies.txt (Netscape) и укажите "
                      "YT_COOKIES=data/cookies_yt.txt — либо запустите с домашней сети.")
                break
        if not transcript.strip():
            # субтитров нет — пробуем локальную транскрибацию (если включена в config)
            transcript, lang = transcribe_local(vurl, cfg)
        desc = v.get("description") or ""
        vid_key = vid or stable_id(person, vurl)

        vfr: list[Fragment] = []
        if desc.strip():
            vfr.append(Fragment(
                id=stable_id(vid_key, "description"), source="youtube", person=person,
                platform="youtube", url=vurl, title=title, author=author,
                published=published, kind="description", text=desc[:6000],
                meta={"video_id": vid, "lang": lang},
            ))
        if not transcript.strip():
            print(f"  ~ нет субтитров: {title[:60]} ({vurl})")
            fragments.extend(vfr)
            continue
        transcript = clean_transcript(transcript)

        qa = split_qa(transcript)
        if qa:
            for i, (q, a) in enumerate(qa):
                vfr.append(Fragment(
                    id=stable_id(vid_key, "qa", str(i)), source="youtube", person=person,
                    platform="youtube", url=vurl, title=title, author=author,
                    published=published, kind="answer",
                    text=(f"Вопрос: {q} Ответ: {a}" if q else a),
                    meta={"video_id": vid, "question": q, "lang": lang, "part": i},
                ))
        else:
            for i, ch in enumerate(chunk_text(transcript, 900)):
                vfr.append(Fragment(
                    id=stable_id(vid_key, "tr", str(i)), source="youtube", person=person,
                    platform="youtube", url=vurl, title=title, author=author,
                    published=published, kind="transcript", text=ch,
                    meta={"video_id": vid, "lang": lang, "part": i},
                ))
        # кап: одно интервью не должно давать145+ кусков — прогон с ними
        # не укладывается ни в лимит времени, ни в лимиты LLM
        cap = int(ycfg.get("max_fragments_per_video", 45) or 0)
        n0 = len(vfr)
        if cap and n0 > cap:
            keep_desc = [f for f in vfr if f.kind == "description"]
            rest = [f for f in vfr if f.kind != "description"]
            need = max(0, cap - len(keep_desc))
            if not need:
                rest = []
            elif len(rest) > need:
                step = len(rest) / need
                rest = [rest[int(k * step)] for k in range(need)]  # равномерно по всему видео
            vfr = keep_desc + rest
            print(f"  ~ кап фрагментов: {title[:56]} — {n0} → {len(vfr)}")
        fragments.extend(vfr)
        print(f"  + {title[:70]} — фрагментов: {len(vfr)}")
    if skipped_irrelevant:
        print(f"  ~ пропущено {skipped_irrelevant} видео, не относящихся к «{person}» (нет имени в названии/канале/описании)")
    return items, fragments
