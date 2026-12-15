"""Семантическое уточнение тем: косинусное сходство текста с профилями тем.

LLM назначает тему в том же батче, что и балл, и на списках торопится
(Япония про демографию уезжает в «Культуру», реклама тура — в «Общество»).
Здесь каждый фрагмент сравнивается с фразами ВСЕХ тем по косинусу (тема =
максимум по своим формулировкам), и при явном перевесе тема исправляется. Шум (SHUM/PERSONAL) из LLM не трогаем:
рекламу она видит целиком по тексту, косинус различает только слова.

Эмбеддинги (два бэкенда, автоматический выбор):
 1. sentence-transformers, модель paraphrase-multilingual-MiniLM-L12-v2 —
    если пакет установлен. В облаке ставится автоматически; локально опционально:
    pip install sentence-transformers
 2. TF-IDF на чистом Python — всегда доступен, зависимостей нет.

Настройки в config.yaml:
  filter.assign_topics: true   # выключить — темы остаются как у LLM
  filter.topic_margin: 0.06    # порог перевеса (дефолт бэкенда: ST 0.04, TF-IDF 0.05)
Переменные окружения: TOPIC_EMBEDDINGS=tfidf|st, TOPIC_MODEL=<имя модели>.
"""
from __future__ import annotations

import math
import os
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # только для типов, циклического импорта нет
    from .models import Score

# Профили тем: несколько формулировок на тему — центроид устойчивее одного описания.
TOPIC_PHRASES: dict[str, list[str]] = {
    "KINO": [
        "кино, фильмы, сериалы, режиссёр, актёр, киноиндустрия, кинематограф",
        "обзор фильма, сценарий, прокат, кинофестиваль, кинокритика, премия",
        "смотреть сериал, любимый фильм, кинотеатр, прокат, блокбастер, дубляж",
    ],
    "MUZYKA": [
        "музыка, песни, альбомы, музыканты, певцы, музыкальная сцена, треки",
        "концерт, клип, рэп, жанры музыки, новые песни, слушать",
        "пластинки, музыкальные альбомы, концертные туры, группы, вокал",
    ],
    "KULTURA": [
        "книги, литература, роман, поэзия, писатели, авторы книг",
        "театр, искусство, живопись, выставки, музей, галерея",
        "культурная критика, эстетика, прочитал книгу, живопись, скульптура, галерея",
        "шоу-бизнес, индустрия развлечений, зрелища, афиши, фестивали, театральные премии",
    ],
    "OBSHCHESTVO": [
        "общество, политика, выборы, правительство, депутаты, законы, государство",
        "социальные проблемы, права человека, дискриминация, насилие, преступность",
        "война, цензура, демократия, город, образование, справедливость, протесты",
        "демография, вымирание, страна вымирает, старение населения, одиночество, неравенство, коррупция",
        "власть, репрессии, санкции, миграция, бедность, реформы, суд",
        "блогеры, ютуберы, шоу-бизнес, медиа, публичные персоны, знаменитости, скандалы, сплетни",
        "youtube-канал, видео, ролик, подписчики, стрим, интервьюер, ведущий шоу",
        "пропаганда, цензура, эмиграция, война, агрессия, права меньшинств, ЛГБТ, дискриминация, бойкот, отмена",
        "нравы, лицемерие, элиты, двойные стандарты, большинство против меньшинства, нравственный выбор общества",
    ],
    "PROFESSIYA": [
        "профессия, работа, карьера, бизнес, журналистика, индустрия",
        "навыки, обучение, специалист, ремесло, методы работы, опыт",
        "интервью о работе, как устроена профессия, деньги за работу, проект",
    ],
    "TSENNOSTI": [
        "убеждения, принципы, мировоззрение, ценности, взгляды на жизнь",
        "смысл жизни, мораль, нравственный выбор, личные уроки, выводы о жизни",
        "как я живу, во что верю, совесть, честность, личные принципы",
    ],
    "PERSONAL": [
        "быт, отдых, досуг, повседневность, впечатления, настроение",
        "путешествие, отпуск, погода, еда, ресторан, селфи, фото",
        "классно отдохнул, красиво, выходные, поездка, достопримечательности, маршрут",
    ],
    "SHUM": [
        "реклама, промокод, скидка, покупка, подписка, купить, заказать, услуга",
        "переходите по ссылке, телеграм-канал, подпишитесь, осталось мест, оплачивайте",
        "карта, банк, скидка, промокод, самопиар, репост, мем, приветствие, конкурс, спам",
    ],

}

NOISE_TOPICS = ("SHUM", "PERSONAL")

_WORD_RE = re.compile(r"[а-яёa-z0-9]{3,}")
# слова-вязалки не несут темы и отравляют TF-IDF («что», «это», «для»…)
_STOP = frozenset({
    "что", "это", "как", "для", "все", "она", "они", "был", "быть", "этот", "эта",
    "эти", "мне", "тебе", "моя", "мои", "твои", "наш", "ваш", "них", "нем", "нет",
    "же", "бы", "ли", "ни", "по", "из", "за", "без", "под", "над", "при", "про",
    "the", "and", "for", "that", "this", "with", "from", "have", "was", "were",
})
# грубое русское стемминг-сокращение: фильмы/фильмов → фильм, чтобы TF-IDF
# не считал формы одним разными словами
_SUFFIXES = (
    "иями", "ями", "ами", "ого", "его", "ему", "ыми", "ой", "ей", "ах", "ях",
    "ов", "ев", "ы", "и", "а", "я", "у", "ю", "ем", "ом", "ам", "ям", "ь", "е", "о",
)


def _stem(token: str) -> str:
    t = token.replace("ё", "е")
    for s in _SUFFIXES:
        if len(t) - len(s) >= 4 and t.endswith(s):
            return t[: -len(s)]
    return t


def _tokenize(text: str) -> list[str]:
    out = []
    for m in _WORD_RE.finditer((text or "").lower()):
        w = m.group(0).replace("ё", "е")
        if w in _STOP:
            continue
        out.append(_stem(w))
    return out


class _Tfidf:
    """Векторы TF-IDF (чистый Python): словарь — из профилей тем + самих текстов."""

    def __init__(self, docs: list[list[str]]):
        n = len(docs) or 1
        df: dict[str, int] = {}
        for toks in docs:
            for w in set(toks):
                df[w] = df.get(w, 0) + 1
        self.idf = {w: math.log((n + 1) / (c + 1)) + 1.0 for w, c in df.items()}

    def vec(self, toks: list[str]) -> dict[str, float]:
        tf: dict[str, int] = {}
        for w in toks:
            if w in self.idf:
                tf[w] = tf.get(w, 0) + 1
        if not tf:
            return {}
        v = {w: c * self.idf[w] for w, c in tf.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        return {w: x / norm for w, x in v.items()}


def _dot(a, b) -> float:
    """Косинус (векторы уже нормализованы): dict/dict, list/list (np массив тоже).

    Осторожно с numpy: `if not np.array(...)` бросает ValueError («truth value
    is ambiguous») — проверяем длину, а не истинность.
    """
    if a is None or b is None:
        return 0.0
    try:
        if len(a) == 0 or len(b) == 0:
            return 0.0
    except TypeError:
        return 0.0
    if isinstance(a, dict) and isinstance(b, dict):
        small, big = (a, b) if len(a) <= len(b) else (b, a)
        return float(sum(v * big.get(k, 0.0) for k, v in small.items()))
    if isinstance(a, dict) or isinstance(b, dict):
        return 0.0
    return float(sum(float(x) * float(y) for x, y in zip(a, b)))


# --- бэкенд1: sentence-transformers (ленивая загрузка модели один раз) ---
_ST: dict = {"model": None, "tried": False}


def _st_model():
    if _ST["tried"]:
        return _ST["model"]
    _ST["tried"] = True
    try:
        from sentence_transformers import SentenceTransformer
        name = os.environ.get("TOPIC_MODEL", "paraphrase-multilingual-MiniLM-L12-v2")
        _ST["model"] = SentenceTransformer(name)
    except Exception:  # noqa: BLE001 — пакет не установлен или модель не скачалась
        _ST["model"] = None
    return _ST["model"]


def _embed_st(profiles: dict[str, list[str]], texts: list[str]):
    model = _st_model()
    if model is None:
        return None
    try:
        import numpy as np
        pv: dict[str, object] = {}
        for topic, phrases in profiles.items():
            # каждая фраза отдельным вектором: тема оценивается по ЛУЧШЕЙ
            # формулировке (центроид на длинных текстах размывался)
            pv[topic] = list(model.encode(phrases, normalize_embeddings=True))
        tv = list(model.encode(texts, normalize_embeddings=True))
        return pv, tv
    except Exception:  # noqa: BLE001
        return None


def _embed(profiles: dict[str, list[str]], texts: list[str], fcfg: dict):
    """Возвращает (векторы_профилей, векторы_текстов, порог_перевеса)."""
    want = (os.environ.get("TOPIC_EMBEDDINGS") or str(fcfg.get("embeddings", "auto"))).lower()
    if want != "tfidf":
        st = _embed_st(profiles, texts)
        if st is not None:
            margin = float(fcfg.get("topic_margin", 0.04))
            return st[0], st[1], margin
        if want == "st":
            raise RuntimeError("sentence-transformers недоступен (TOPIC_EMBEDDINGS=st)")
    # TF-IDF: словарь из профилей + текстов, чтобы совпадали термины
    docs = [_tokenize(" ".join(p)) for p in profiles.values()] + [_tokenize(t) for t in texts]
    tfidf = _Tfidf(docs)
    pv = {t: [tfidf.vec(_tokenize(ph)) for ph in p] for t, p in profiles.items()}
    tv = [tfidf.vec(_tokenize(t)) for t in texts]
    return pv, tv, float(fcfg.get("topic_margin", 0.05))


def assign_topics(scores: dict, by_id: dict, cfg: dict,
                  only_ids: set | None = None) -> int:
    """Уточняет topic у оценок косинусным сходством с профилями тем.

    Правила применения:
      - SHUM/PERSONAL у LLM не трогаем (рекламу и быт она видит по тексту целиком);
      - содержательная → содержательная: при перевесе >= порога;
      - содержательная → шум: только если балл ниже порога (пограничный) —
        уверенно содержательный фрагмент (балл >= порога) в шум не отправляем.
    Возвращает число изменённых тем.
    """
    fcfg = cfg.get("filter", {})
    if not fcfg.get("assign_topics", True):
        return 0
    threshold = float(fcfg.get("threshold", 6.0))
    items = [s for s in scores.values()
             if getattr(s, "engine", "") != "skip"
             and not str(getattr(s, "engine", "")).startswith("cache")
             and s.id in by_id
             and (only_ids is None or s.id in only_ids)]
    if not items:
        return 0
    texts = [(by_id[s.id].text or "") for s in items]
    try:
        prof_vecs, text_vecs, margin = _embed(TOPIC_PHRASES, texts, fcfg)
    except Exception as e:  # noqa: BLE001
        print(f"  ~ семантика тем недоступна ({type(e).__name__}) — темы оставил как есть")
        return 0

    changed = 0
    for s, v in zip(items, text_vecs):
        if v is None or len(v) == 0:  # не `not v`: numpy бросает ValueError
            continue
        cur = s.topic
        if cur in NOISE_TOPICS:
            continue  # шум из LLM сохраняем
        sims = {t: max((_dot(v, ph) for ph in pvs), default=0.0)
                for t, pvs in prof_vecs.items()}
        best = max(sims, key=sims.get)
        if best == cur:
            continue
        if best in NOISE_TOPICS:
            # в шум: сравниваем с ВТОРЫМ местом (уверенно ли шум впереди)
            others = [t for t in sims if t != best]
            second = max(others, key=lambda t: sims[t]) if others else cur
            gain = sims[best] - sims[second]
            if s.score < threshold and gain >= margin:
                s.topic = best
                changed += 1
        else:
            # контент → контент: уходим с текущей темы, если лучшая заметно
            # впереди, сама не пустая и текущая текстом не подтверждена.
            # Гонка со вторым местом вредила: на длинных текстах «Ценности»
            # цепляли «смысл» и блокировали верное исправление (Япония
            # оставалась «Музыкой»)
            lead = sims[best] - sims.get(cur, 0.0)
            # трогаем только если ТЕКУЩАЯ тема заметно хуже лучшей:
            # cur <75% от best (относительный гейт — абсолютный margin не
            # годится для ST-косинусов, где и «непохожий» текст даёт≈0.25:
            # Япония оставалась «Музыкой», потому что её ST-счёт был «выше
            # нуля»). Подтверждённую тему не перетаскиваем на соседнюю.
            if (sims.get(cur, 0.0) < sims[best] * 0.75 and sims[best] >= margin
                    and lead >= margin):
                s.topic = best
                changed += 1
    if changed:
        print(f"  ~ темы уточнены семантикой (косинус к описаниям тем): {changed}")
    return changed
