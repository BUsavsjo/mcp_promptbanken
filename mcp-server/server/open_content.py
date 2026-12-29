"""Promptbankens redaktionella innehåll och publika skills (Promptbanken Open 1.4.0).

Webbplatsens bygge publicerar open-content.json från samma manifest som
/artiklar/ och /skills/. Servern hämtar filen, håller en kopia i minnet och
sätter ihop länkarna från den adress filen hämtades från: en DEV-server länkar
därför alltid till DEV och en PROD-server till PROD.

Artiklar lämnas som sammanfattning, rubriker och en kort inledning. Hela
texten finns bara på webbplatsen och följer inte med i filen.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from .search_ranking import _fold, _level, query_terms

logger = logging.getLogger("promptbanken_mcp")

CONTENT_KINDS = ("all", "news", "article", "guide", "review", "external", "skill")
DEFAULT_LIMIT = 8
MAX_LIMIT = 20
# En sökning är några allmänna ord. Taket stoppar både inklistrad text och dyra frågor.
MAX_QUERY = 200
MAX_BYTES = 2_000_000

_NEWS_CATEGORY = "AI-nyheter"
_ALLOWED_HOSTS = frozenset({"promptbanken.se", "www.promptbanken.se", "dev.promptbanken.se"})
_TTL_SECONDS = 300
_RETRY_SECONDS = 60
# En avpublicerad text får inte leva kvar hur länge som helst när webbplatsen inte svarar.
_MAX_STALE_SECONDS = 24 * 3600
_TIMEOUT_SECONDS = 3.0
# Träffar som bara nuddar frågan (ett vanligt ord långt ner i texten) hjälper ingen.
_MIN_SHARE_OF_BEST = 0.3
# Förstärkningsord säger inget om ämnet men är ovanliga nog att annars styra ordningen.
_FILLER = frozenset({"battre", "bast", "basta", "bra", "verkligen", "egentligen", "helt", "snabbt", "enkelt", "finns"})

_NEEDS_PACKAGE = (
    "Skillen behöver filerna i sitt paket, så instruktionerna räcker inte ensamma. "
    "Hänvisa till download_url eller hjälp till utifrån stegen."
)

_ARTICLE_KEYS = {
    "slug", "kind", "title", "summary", "category", "date", "url", "image",
    "reading_minutes", "headings", "lead", "search_words",
}
_SKILL_COPIED = (
    "slug", "name", "tagline", "summary", "status", "version", "sha256", "audience", "tasks",
    "steps", "not_for", "example_prompt", "mcp", "repository_url",
)
_SKILL_LINKS = ("url", "download_url", "image")
_SKILL_KEYS = {*_SKILL_COPIED, *_SKILL_LINKS, "search_terms", "instructions"}

_TRANSPORT: httpx.BaseTransport | None = None
_now = time.monotonic
_lock = threading.Lock()
_index: dict[str, Any] | None = None
_fetched_at = 0.0
_retry_at = 0.0


class ContentUnavailable(Exception):
    pass


def reset_cache() -> None:
    global _index, _fetched_at, _retry_at
    with _lock:
        _index, _fetched_at, _retry_at = None, 0.0, 0.0


def _content_url() -> str:
    url = os.getenv("PROMPTBANKEN_CONTENT_URL", "").strip()
    parts = urlsplit(url)
    return url if parts.scheme == "https" and parts.netloc in _ALLOWED_HOSTS else ""


def site_origin() -> str:
    """Webbplatsen innehållet kommer från, eller "" när inget innehåll är konfigurerat."""
    url = _content_url()
    return f"https://{urlsplit(url).netloc}" if url else ""


def _fetch(url: str) -> dict[str, Any]:
    body = bytearray()
    with httpx.Client(timeout=_TIMEOUT_SECONDS, transport=_TRANSPORT, follow_redirects=False) as client:
        with client.stream("GET", url) as response:
            if response.status_code != 200:
                raise ValueError(f"HTTP {response.status_code}")
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ValueError("svaret är för stort")
    index = json.loads(bytes(body))
    if not isinstance(index, dict) or index.get("schema_version") != 1 or not index.get("content_version"):
        raise ValueError("okänt schema")
    for key, required in (("articles", _ARTICLE_KEYS), ("skills", _SKILL_KEYS)):
        entries = index.get(key)
        if not isinstance(entries, list) or not all(isinstance(e, dict) and required <= set(e) for e in entries):
            raise ValueError(f"fel form på {key}")
    return index


def _load() -> dict[str, Any]:
    global _index, _fetched_at, _retry_at
    url = _content_url()
    if not url:
        raise ContentUnavailable("PROMPTBANKEN_CONTENT_URL saknas eller pekar fel")
    with _lock:
        now = _now()
        fresh = _index is not None and now - _fetched_at < _TTL_SECONDS
        if not fresh and now >= _retry_at:
            try:
                _index, _fetched_at = _fetch(url), now
            except Exception as exc:  # noqa: BLE001 - innehållet får aldrig fälla resten av katalogen
                logger.warning("open_content_fetch_failed error=%s", type(exc).__name__)
                _retry_at = now + _RETRY_SECONDS
        if _index is None or now - _fetched_at > _MAX_STALE_SECONDS:
            raise ContentUnavailable("innehållet kunde inte hämtas")
        return _index


def _failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"status": "error", "code": code, "message": message, **extra}


def _unavailable(**extra: Any) -> dict[str, Any]:
    return _failure(
        "content_unavailable",
        "Artiklar och skills går inte att hämta just nu. Prompter, paket och arbetsflöden fungerar som vanligt.",
        **extra,
    )


def _absolute(path: str | None) -> str | None:
    return f"{site_origin()}{path}" if isinstance(path, str) and path.startswith("/") else path


def _article_card(article: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": article["slug"],
        "kind": article["kind"],
        "title": article["title"],
        "summary": article["summary"],
        "category": article["category"],
        "date": article["date"],
        "reading_minutes": article["reading_minutes"],
        "version": None,
        "status": None,
        "url": _absolute(article["url"]),
        "image": _absolute(article["image"]),
    }


def _skill_card(skill: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": skill["slug"],
        "kind": "skill",
        "title": skill["name"],
        "summary": skill["tagline"],
        "category": "Skill",
        "date": None,
        "reading_minutes": None,
        "version": skill["version"],
        "status": skill["status"],
        "url": _absolute(skill["url"]),
        "image": _absolute(skill["image"]),
    }


def _article_fields(article: dict[str, Any]) -> tuple[str, str, str]:
    return (
        # Adressen är skriven för ämnet och bär ord som titeln ibland saknar.
        _fold([article["title"], article["category"], (article["slug"] or "").split("-")]),
        _fold([article["summary"], article["headings"], article["lead"]]),
        _fold(article["search_words"]),
    )


def _skill_fields(skill: dict[str, Any]) -> tuple[str, str, str]:
    return (
        _fold([skill["name"], skill["search_terms"], skill["tasks"]]),
        _fold([skill["tagline"], skill["summary"], skill["audience"]]),
        _fold([[step.get("title"), step.get("text")] for step in skill["steps"]]),
    )


def _title(card: dict[str, Any]) -> str:
    return " ".join(re.findall(r"\w+", _fold(card["title"])))


def _rank(
    query: str, entries: list[tuple[dict[str, Any], tuple[str, str, str]]], only_skills: bool = False
) -> list[dict[str, Any]]:
    """Samma ordvikter som search_templates: ett ovanligt ord väger mer än ett vanligt."""
    had_words, terms = query_terms(query)
    if not terms:
        return [] if had_words else [card for card, _ in entries]
    terms = ["skill" if term == "skills" else term for term in terms]
    topic = [term for term in terms if term not in _FILLER]
    if only_skills and "skill" in topic:
        # Bland enbart skills säger ordet "skill" inget om vilken som söks.
        topic = [term for term in topic if term != "skill"]
        if not topic:
            return [card for card, _ in entries]
    terms = topic or terms
    phrase = " ".join(re.findall(r"\w+", _fold(query)))
    levels = [[_level(term, fields) for term in terms] for _, fields in entries]
    found = [sum(1 for row in levels if row[i] > 0) for i in range(len(terms))]
    weights = [math.log((len(entries) + 1) / (count + 0.5)) for count in found]
    # Är de flesta orden okända räcker inte en enda slumpträff, se search_ranking.
    min_matched = 2 if len(terms) >= 3 and sum(1 for count in found if count) * 2 < len(terms) else 1
    scored = [
        # Står hela frågan i titeln är det den texten användaren letar efter.
        (sum(level * weight for level, weight in zip(row, weights)) * (2 if phrase in _title(card) else 1), card)
        for row, (card, _) in zip(levels, entries)
        if sum(1 for level in row if level > 0) >= min_matched
    ]
    best = max((score for score, _ in scored), default=0.0)
    return [
        card
        for score, card in sorted(scored, key=lambda row: (-row[0], len(_title(row[1]).split())))
        if score > 0 and score >= best * _MIN_SHARE_OF_BEST
    ]


def search_content(query: str = "", kind: str = "all", limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    try:
        index = _load()
    except ContentUnavailable:
        return _unavailable(total_matches=0, returned=0, results=[])
    entries = [
        (_article_card(a), _article_fields(a))
        for a in index["articles"]
        if kind in ("all", a["kind"]) or (kind == "news" and a["category"] == _NEWS_CATEGORY)
    ]
    entries.sort(key=lambda entry: entry[0]["date"], reverse=True)
    if kind in ("all", "skill"):
        entries += [(_skill_card(s), _skill_fields(s)) for s in index["skills"]]
    matches = _rank(query, entries, only_skills=kind == "skill")
    results = matches[:limit]
    return {
        "status": "ok",
        "content_version": index["content_version"],
        "total_matches": len(matches),
        "returned": len(results),
        "results": results,
        "hint": None if results else "Inga träffar. Prova ett annat allmänt ord, eller search_templates för en färdig prompt.",
    }


def _slug(value: str) -> str:
    return re.split(r"[?#]", value.strip(), maxsplit=1)[0].strip("/").rsplit("/", 1)[-1]


def get_article(slug: str) -> dict[str, Any]:
    try:
        index = _load()
    except ContentUnavailable:
        return _unavailable()
    wanted = _slug(slug)
    article = next((a for a in index["articles"] if a["slug"] and a["slug"] == wanted), None)
    if article is None:
        return _failure("article_not_found", "Texten finns inte eller är inte längre publicerad.")
    card = _article_card(article)
    shown = ("kind", "title", "summary", "category", "date", "reading_minutes", "url", "image")
    return {
        "status": "ok",
        "content_version": index["content_version"],
        "article": {
            "slug": article["slug"],
            **{key: card[key] for key in shown},
            "lead": article["lead"],
            "headings": article["headings"],
            "full_text_available": False,
        },
    }


def get_agent_skill(slug: str, include_instructions: bool = False) -> dict[str, Any]:
    try:
        index = _load()
    except ContentUnavailable:
        return _unavailable()
    wanted = _slug(slug)
    skill = next((s for s in index["skills"] if s["slug"] == wanted), None)
    if skill is None:
        return _failure("skill_not_found", "Skillen finns inte eller är inte längre publicerad.")
    return {
        "status": "ok",
        "content_version": index["content_version"],
        "skill": {
            **{key: skill[key] for key in _SKILL_COPIED},
            **{key: _absolute(skill[key]) for key in _SKILL_LINKS},
            "instructions_available": skill["instructions"] is not None,
            "instructions": skill["instructions"] if include_instructions else None,
            "instructions_note": None if skill["instructions"] is not None else _NEEDS_PACKAGE,
        },
    }
