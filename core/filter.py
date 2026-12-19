"""Фильтр релевантности: LLM-режим (батчами) + откат на правила, если LLM недоступна.

Правила — не «глупый» режим, а страховка: они ловят очевидный быт/рекламу
и не дают конвейеру упасть, если Ollama не запущена.
"""
from __future__ import annotations

import re
import time
import json
import os


from .llm import BaseLLM, LLMError
from .models import Fragment, Score
from .rubric import (REPAIR_NOTE, SYSTEM_PROMPT, TOPIC_ASSIGN_SYSTEM, TOPICS,
                      build_user_prompt)
from .topics import assign_topics

# последняя ошибка LLM — попадает в строку движка досье, чтобы причина
# rules-fallback была видна БЕЗ чтения журнала прогона
_LAST_LLM_ERR = ""

# ── Эвристики для fallback-режима ────────────────────────────────────────────
NOISE_PATTERNS = [
    r"\b(классно|отлично|хорошо|супер|чудесно)\s+(отдохнул|провёл|провел|посидели|погуляли)",
    r"\b(доброе утро|доброй ночи|спокойной ночи|с пятницей|с выходными|с праздником)\b",
    r"#?(реклама|промокод|скидка\s*\d+|розыгрыш|подпишись|ссылка в шапке|link in bio)\b",
    r"\b(кафе|ресторан|завтрак|ужин|пицца|бургер|кофе|погода|пробки|метро)\b",
    r"\b(селфи|фоточка|фото дня|outfit|лук дня|вайб дня)\b",
    r"^\W*(ах+а+|хах+а+|лол|ок+|да|нет|ммм+|вау+)\W*$",
]
TOPIC_KEYWORDS = {
    "KINO": r"\b(кино|фильм|сериал|режисс[её]р|акт[её]р|монтаж|кадр|сюжет|премьер[аы]|оскар|канн|синема|картина|кинотеатр|прокат|дубляж)\w*",
    "MUZYKA": r"\b(музык|песн|альбом|трек|сингл|музыкант|певец|певиц|вокал|групп[аы]|концерт|звук|бит|текст песни|рэп|рок|джаз|поп|лейбл)\w*",
    "KULTURA": r"\b(книг|роман|повесть|театр|выставк|искусств|живопис|поэзи|стих|критик|эстетик)\w*",
    "OBSHCHESTVO": r"\b(обществ|политик|этик|город|образован|власт|закон|граждан|социум|войн|кремль|путин|депутат|дума|правительств|пропаган|цензур|эмиграц|меньшинств|дискриминац|насили|коррупц|протест|санкц|нрав|лицемер|элит|сканал|блогер|ютуб|шоу-биз|медиа)\w*",
    "PROFESSIYA": r"\b(професси|ремесл|карьер|работ|метод|наставник|обучени|стаж|практик|журналист|редактор|телевидени|СМИ|ведущ)\w*",
    "TSENNOSTI": r"\b(ценност|убежден|убеждён|принцип|мировоззрен|мораль|совесть|нравственн)\w*",
    "PERSONAL": r"\b(путешеств|отпуск|каникул|пляж|погода|завтрак|ужин|отел|готел|экскурси|достопримечательност|подъезд|быт|досуг|отдых|выходные|селфи)\w*",
}
OPINION_MARKERS = (r"\b(считаю|думаю|по-моему|мне кажется|на мой взгляд|убежд[её]н|важно|главн\w*|"
                   r"смысл|ошибк|урок|совет|принцип|позици|понима\w*|понял|для меня|научил\w*|"
                   r"критери|мысль|кажется|представлени)\w*")


def score_by_rules(f: Fragment) -> Score:
    text = (f.text or "").strip()
    low = text.lower()
    reasons = []
    penalty = 0
    for pat in NOISE_PATTERNS:
        if re.search(pat, low, flags=re.IGNORECASE):
            penalty += 4
            reasons.append("бытовая/рекламная лексика")
            break

    topic, topic_hits = "SHUM", 0
    for t, kw in TOPIC_KEYWORDS.items():
        hits = len(re.findall(kw, low, flags=re.IGNORECASE))
        if hits > topic_hits:
            topic, topic_hits = t, hits

    score = 0.0
    if topic_hits:
        score += min(4.0, 2.0 + topic_hits)
    if re.search(OPINION_MARKERS, low, flags=re.IGNORECASE):
        score += 2.0
        reasons.append("есть маркер личной позиции")
    if len(text) >= 180:
        score += 1.5
    if len(text) >= 400:
        score += 1.0
    if f.kind in ("transcript", "answer", "caption") and len(text) > 300:
        score += 1.0
        reasons.append("развёрнутый формат")
    score = max(0.0, min(10.0, score - penalty))

    return Score(
        id=f.id,
        relevant=False,  # решит порог в filter_fragments
        score=round(score, 1),
        topic=topic if score >= 3 else "SHUM",
        reason="; ".join(reasons) or "правила: ключевые слова",
        tags=[],
        summary=_short(text, 160),
        engine="rules",
    )


def _short(text: str, n: int) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= n:
        return text
    cut = text[:n].rsplit(" ", 1)[0]
    return cut + "…"


def _norm_id(x) -> str:
    return str(x or "").strip().strip('"\'').lower()


def _unwrap(data) -> list:
    """Модель может вернуть список, один объект или {"results"/"items"/"fragments": [...]}."""
    if isinstance(data, dict):
        for k in ("results", "items", "fragments", "data"):
            if isinstance(data.get(k), list):
                return data[k]
        return [data]
    if isinstance(data, str):
        try:
            from .llm import extract_json
            return _unwrap(extract_json(data))
        except Exception:
            return []
    return data if isinstance(data, list) else []


def _match(batch: list[Fragment], data) -> dict[str, dict]:
    """Сопоставляем ответ модели с фрагментами: по id, а если id «поехали» — по порядку."""
    items = [x for x in _unwrap(data) if isinstance(x, dict)]
    got: dict[str, dict] = {}
    by_norm = {_norm_id(f.id): f.id for f in batch}
    for x in items:
        real = by_norm.get(_norm_id(x.get("id")))
        if real and real not in got:
            got[real] = x
    if len(got) < len(batch) and len(items) == len(batch):
        # позиционное сопоставление — только для тех, кого не нашли по id
        for f, x in zip(batch, items):
            if f.id not in got and "score" in x:
                got[f.id] = x
    return got


NOISE_TOPICS = ("SHUM", "PERSONAL")


def _inconsistent(topic: str, score: float, threshold: float) -> str:
    """Описание противоречия «балл vs тема» или пустая строка, если всё согласовано."""
    if topic in NOISE_TOPICS and score >= threshold:
        return f"тема {topic} (шум), но балл {score:g}"
    if topic not in NOISE_TOPICS and score <= 3:
        return f"содержательная тема {topic}, но балл всего {score:g}"
    return ""


def _parse_item(f: Fragment, item: dict, engine: str) -> "Score":
    topic = str(item.get("topic", "SHUM")).strip().upper()
    if topic not in TOPICS:
        topic = "SHUM"
    try:
        sc = float(item.get("score", 0))
    except (TypeError, ValueError):
        sc = 0.0
    raw_tags = item.get("tags")
    if isinstance(raw_tags, str):
        raw_tags = [raw_tags]
    if not isinstance(raw_tags, (list, tuple)):
        raw_tags = []
    return Score(
        id=f.id, relevant=False, score=max(0.0, min(10.0, sc)), topic=topic,
        reason=str(item.get("reason") or "")[:160],
        tags=[str(t)[:32] for t in raw_tags][:3],
        summary=str(item.get("summary") or "")[:200],
        engine=engine,
    )


def _repair(llm: BaseLLM, f: Fragment, sc: "Score", conflict: str,
            raise_on_fail: bool) -> "Score":
    """Переспрашиваем модель про противоречивый фрагмент один раз."""
    payload = [{"id": f.id, "platform": f.platform, "kind": f.kind,
                "title": f.title[:120], "text": f.text[:1200]}]
    try:
        data = llm.chat_json(
            [{"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": build_user_prompt(payload) + "\n\n" +
              REPAIR_NOTE.format(prev=conflict, fid=f.id)}],
            temperature=0.0, max_tokens=320,
        )
        got = _match([f], data)
        item = got.get(f.id)
        if item and "score" in item:
            return _parse_item(f, item, sc.engine)
    except (KeyboardInterrupt,):
        raise
    except Exception as e:  # noqa: BLE001
        if raise_on_fail:
            raise LLMError(str(e)) from e
        print(f"  ! переспрос {f.id} не удался: {str(e)[:80]}")
    return sc


def _is_dead(e: Exception) -> bool:
    """Модель не отвечает (сеть/429/5xx) — дробить батч бессмысленно: каждый
    дочерний запрос упёрся бы в ту же ошибку и только умножил время ожидания."""
    t = str(e)
    return any(k in t for k in (
        "Connection", "refused", "недоступна", "timed out", "Timeout",
        "Не удалось достучаться", "429", "1305", "overloaded",
        "LLM ответила5", "LLM ответила4", "пустой ответ"))


def _ask_llm(llm: BaseLLM, batch: list[Fragment], split_retry: bool,
             tag: str = "", raise_on_fail: bool = False) -> dict[str, dict]:
    """Спрашиваем модель про батч.

    Сбой → если split_retry и модель жива (ответила ошибкой, а не молчит) —
    пробуем половинками: чаще всего батч просто не влез в контекст.
    Если raise_on_fail — пробрасываем исключение (фолбэк на правила запрещён).
    """
    payload = [{"id": f.id, "platform": f.platform, "kind": f.kind,
                "title": f.title[:120], "text": f.text[:1200]} for f in batch]
    try:
        data = llm.chat_json(
            [{"role": "system", "content": SYSTEM_PROMPT},
             {"role": "user", "content": build_user_prompt(payload)}],
            temperature=0.1, max_tokens=max(3000, 250 * len(batch)),
        )
        return _match(batch, data)
    except (LLMError, Exception) as e:  # noqa: BLE001
        global _LAST_LLM_ERR
        _LAST_LLM_ERR = str(e)[:140]
        if _is_dead(e):
            if raise_on_fail:
                raise LLMError(str(e)) from e
            print(f"  ! LLM не отвечает ({tag.strip()}): {str(e)[:90]}")
            return {}
        if split_retry and len(batch) > 2:
            mid = len(batch) // 2
            got = _ask_llm(llm, batch[:mid], split_retry, tag + ".1", raise_on_fail)
            got.update(_ask_llm(llm, batch[mid:], split_retry, tag + ".2", raise_on_fail))
            print(f"  ↻ {tag.strip()} ({len(batch)} фрагм.): ответ модели обрезан/битый — "
                  f"спасено {len(got)}, остальные переспрошены")
            return got
        if raise_on_fail:
            raise LLMError(str(e)) from e
        print(f"  ! LLM не ответила ({tag.strip()}): {str(e)[:80]}")
        return {}


def _assign_topics_llm(llm: BaseLLM, scores: dict, by_id: dict, cfg: dict) -> set[str]:
    """Назначает темы отдельным проходом: LLM видит полный текст, причину оценки
    и рубрикатор с границами — точнее, чем тема «на бегу» в том же батче скоринга.

    Возвращает id, подтверждённые LLM (их семантика больше не трогает).
    Шумовые/невалидные ответы не применяются — их доделает семантика.
    """
    fcfg = cfg.get("filter", {})
    threshold = float(fcfg.get("threshold", 6.0))
    # reassign_topics (конфиг): темы из кэша тоже перепроверяются свежим
    # рубрикатором — иначе улучшения промпта не доходят до старых оценок.
    # Дёшево:1 вызов LLM на30 фрагментов (~5 вызовов на прогон).
    targets = [s for s in scores.values()
               if getattr(s, "engine", "") != "skip"
               and (fcfg.get("reassign_topics", True)
                    or not str(getattr(s, "engine", "")).startswith("cache"))
               and s.id in by_id and s.score >= threshold]
    if not targets:
        return set()
    covered: set[str] = set()
    changed = 0
    chunk = 30
    for i in range(0, len(targets), chunk):
        part = targets[i:i + chunk]
        lines = []
        for s in part:
            f = by_id[s.id]
            lines.append(f"---\nid: {s.id}\nтекст: {(f.text or '')[:500]}\n"
                         f"причина оценки: {(s.reason or '')[:120]}")
        try:
            data = llm.chat_json(
                [{"role": "system", "content": TOPIC_ASSIGN_SYSTEM},
                 {"role": "user",
                  "content": "Определи тему фрагментов:\n\n" + "\n".join(lines)}],
                temperature=0.0, max_tokens=max(600, 30 * len(part)))
        except Exception as e:  # noqa: BLE001
            print(f"  ~ LLM-проход тем не удался ({str(e)[:80]}) — доделает семантика")
            break
        mapping: dict = {}
        if isinstance(data, dict):
            mapping = {str(k): str(v) for k, v in data.items()}
        elif isinstance(data, list):
            for it in data:
                if isinstance(it, dict) and "id" in it and "topic" in it:
                    mapping[str(it["id"])] = str(it["topic"])
        for s in part:
            t = (mapping.get(s.id) or "").strip().upper()
            if t in TOPICS and t not in ("SHUM", "PERSONAL"):
                if s.topic != t:
                    changed += 1
                s.topic = t
                covered.add(s.id)
    if covered:
        extra = f", исправлено: {changed}" if changed else ""
        print(f"  ~ темы назначены LLM-проходом: {len(covered)}{extra}")
    return covered


def filter_fragments(fragments: list[Fragment], cfg: dict, llm: BaseLLM | None,
                     allow_rules_fallback: bool = True) -> tuple[list[Score], str]:
    """Возвращает (список Score в исходном порядке, имя движка).

    Основной путь — LLM: она оценивает каждый фрагмент по рубрике.
    Эвристики (score_by_rules) — только аварийный фолбэк, если модель недоступна.
    """
    fcfg = cfg.get("filter", {})
    threshold = float(fcfg.get("threshold", 6.0))
    min_chars = int(fcfg.get("min_chars", 12))
    batch_size = int(fcfg.get("batch_size", 8))
    split_retry = bool(fcfg.get("split_retry", True))

    by_id = {f.id: f for f in fragments}
    scores: dict[str, Score] = {}
    engine = "rules"

    candidates = [f for f in fragments if len((f.text or "").strip()) >= min_chars]
    skipped = [f for f in fragments if len((f.text or "").strip()) < min_chars]
    for f in skipped:
        scores[f.id] = Score(id=f.id, relevant=False, score=0.0, topic="SHUM",
                             reason=f"короче {min_chars} символов", summary="", engine="skip")

    # кэш оценок: уже оценённый фрагмент не уходит в LLM повторно (токены
    # экономятся на каждом повторном прогоне); записи живут cache_days, затем
    # переоцениваются — новая рубрика догоняет старый контент
    cache_path = cfg.get("_cache_path", "data/cache/scores.json")
    cache_days = float(fcfg.get("cache_days", 30))
    cache: dict = {}
    now = time.time()
    if cache_path and cache_days > 0:
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cache = json.load(fh) or {}
        except (OSError, ValueError):
            cache = {}
    fresh: list[Fragment] = []
    n_cached = 0
    for f in candidates:
        rec = cache.get(f.id)
        if (isinstance(rec, dict) and "score" in rec
                # правила-заменитель — не приговор: при следующем прогоне
                # отдаём фрагмент LLM, если лимиты позволят — он переоценит
                and rec.get("engine") != "rules-fallback"
                and now - float(rec.get("ts", 0) or 0) <= cache_days * 86400):
            topic = str(rec.get("topic") or "SHUM").strip().upper()
            if topic not in TOPICS:
                topic = "SHUM"
            ts0 = float(rec.get("ts", now) or now)
            scores[f.id] = Score(
                id=f.id, relevant=False, score=float(rec["score"]), topic=topic,
                reason=str(rec.get("reason") or "")[:160],
                summary=str(rec.get("summary") or "")[:160],
                engine=f"cache ({time.strftime('%Y-%m-%d', time.localtime(ts0))})")
            n_cached += 1
        else:
            fresh.append(f)
    if n_cached:
        print(f"  ~ кэш оценок: {n_cached} переиспользовано, к LLM: {len(fresh)}")

    def _save_cache() -> None:
        """Пишет кэш на диск. Вызывается после каждых ~20 фрагментов и в конце:
        обрыв (таймаут/сеть) не съедает уже оцененное — следующий прогон продолжит."""
        if not (cache_path and cache_days > 0):
            return
        try:
            for s in scores.values():
                if s.engine == "skip":
                    continue
                prev = cache.get(s.id)
                if isinstance(prev, dict) and str(s.engine).startswith("cache"):
                    ts = float(prev.get("ts", now) or now)
                else:
                    ts = now
                prev_eng = str(prev.get("engine", "")) if isinstance(prev, dict) else ""
                cache[s.id] = {"score": s.score, "topic": s.topic,
                               "reason": (s.reason or "")[:160],
                               "summary": (s.summary or "")[:160], "ts": ts,
                               "engine": (prev_eng if str(s.engine).startswith("cache")
                                          else s.engine)}
            os.makedirs(os.path.dirname(cache_path) or ".", exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as fh:
                json.dump(cache, fh, ensure_ascii=False)
        except Exception as e:  # noqa: BLE001
            print(f"  ~ кэш не сохранён: {type(e).__name__}: {e}")

    if llm is not None and candidates:
        llm_name = f"llm:{getattr(llm, 'name', '?')}"
        llm_ok = 0
        n_fallback = 0
        n_repaired = 0
        total = len(fresh)
        pause = float(fcfg.get("pause_between_batches", 0))
        for i in range(0, total, batch_size):
            if i and pause > 0:
                time.sleep(pause)
            if i and i % (batch_size * 5) == 0:
                print(f"  … оценено {i} из {total} фрагментов")
                _save_cache()  # инкрементально: обрыв не теряет сделанное
            batch = fresh[i:i + batch_size]
            got = _ask_llm(llm, batch, split_retry, f"батч {i // batch_size + 1}",
                           raise_on_fail=not allow_rules_fallback)
            for f in batch:
                item = got.get(f.id)
                # got пуст = батч целиком упал: переспрашивать по одному бессмысленно
                if item is None and split_retry and len(batch) > 1 and got:
                    # модель ответила, но про этот фрагмент — ничего: переспрашиваем по одному
                    item = _ask_llm(llm, [f], False, f"фрагмент {f.id}",
                                    raise_on_fail=not allow_rules_fallback).get(f.id)
                if item is None or "score" not in item:
                    s_ = score_by_rules(f)
                    s_.engine = "rules-fallback"
                    scores[f.id] = s_
                    n_fallback += 1
                    continue
                try:
                    sc = _parse_item(f, item, llm_name)
                    conflict = _inconsistent(sc.topic, sc.score, threshold)
                    if conflict:
                        fixed = _repair(llm, f, sc, conflict, raise_on_fail=not allow_rules_fallback)
                        c2 = _inconsistent(fixed.topic, fixed.score, threshold)
                        if not c2:
                            sc = fixed
                            n_repaired += 1
                        else:
                            # не смогли согласовать — доверяем теме (шум остаётся шумом),
                            # но фиксируем это в причине, чтобы было видно в аудите
                            sc.reason = (sc.reason + f" [противоречие: {c2}]")[:160]
                    scores[f.id] = sc
                    llm_ok += 1
                except (LLMError, KeyboardInterrupt):
                    raise
                except Exception as e:  # noqa: BLE001
                    # один битый фрагмент не должен ронять весь прогон на 1000+ блоков
                    s_ = score_by_rules(f)
                    s_.engine = "rules-fallback"
                    s_.reason = (s_.reason + f" [сбой разбора: {type(e).__name__}]")[:160]
                    scores[f.id] = s_
                    n_fallback += 1
        if n_repaired:
            print(f"  ↻ переспрошено и исправлено противоречивых оценок: {n_repaired}")
        if n_fallback:
            print(f"  ! внимание: {n_fallback} из {len(fresh)} фрагментов оценены правилами "
                  f"(LLM не дала по ним ответа) — в scores.csv это engine=rules-fallback")
        if not fresh and n_cached:
            engine = f"{llm_name} (все оценки из кэша)"
        elif llm_ok == 0:
            cause = f": {_LAST_LLM_ERR}" if _LAST_LLM_ERR else ""
            engine = f"rules-fallback (LLM не дала пригодного ответа{cause})"
        elif n_fallback:
            engine = f"{llm_name} (правилами: {n_fallback})"
        else:
            engine = llm_name
    else:
        if not allow_rules_fallback:
            raise LLMError("LLM не подключена, а фолбэк на правила запрещён")
        err = str(cfg.get("_llm_error", "")).strip()
        if err:
            # причина из build_llm/пинга — видна в шапке досье без журнала
            engine = f"rules (LLM недоступна: {err[:110]})"
        for f in fresh:
            scores[f.id] = score_by_rules(f)
        if not fresh and n_cached:
            engine = "cache (все оценки из кэша)"

    # темы: отдельный LLM-проход (полный текст + рубрикатор с границами) →
    # страховка семантикой на непокрытых (в rules-режиме семантика делает всё)
    if fcfg.get("assign_topics", True):
        covered: set = set()
        if llm is not None and not engine.startswith("rules"):
            try:
                covered = _assign_topics_llm(llm, scores, by_id, cfg)
            except Exception as e:  # noqa: BLE001
                print(f"  ~ LLM-проход тем пропущен: {type(e).__name__}: {e}")
        try:
            assign_topics(scores, by_id, cfg, only_ids=set(scores) - covered)
        except Exception as e:  # noqa: BLE001 — классификация тем не должна ронять прогон
            print(f"  ~ уточнение тем пропущено: {type(e).__name__}: {e}")

    # финальное сохранение (темы после assign_topics уже выставлены)
    _save_cache()

    ordered: list[Score] = []
    for f in fragments:
        s = scores.get(f.id) or score_by_rules(f)
        s.relevant = s.score >= threshold and s.topic not in ("SHUM", "PERSONAL")
        ordered.append(s)
    return ordered, engine
