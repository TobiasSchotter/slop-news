from __future__ import annotations

import asyncio
import html
import re
from calendar import timegm
from datetime import UTC, datetime, timedelta
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import feedparser
import httpx

from slop_news.db import SourceRecord

USER_AGENT = "slop-news/0.1 (+https://slopgranate.de)"
TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "fbclid",
    "gclid",
    "ref",
    "source",
    "mc_cid",
    "mc_eid",
}
HTML_TAG_RE = re.compile(r"<[^>]+>")
WHITESPACE_RE = re.compile(r"\s+")


def clean_text(text: str, max_len: int = 600) -> str:
    if not text:
        return ""
    stripped = HTML_TAG_RE.sub(" ", html.unescape(text))
    normalized = WHITESPACE_RE.sub(" ", stripped).strip()
    if len(normalized) > max_len:
        return normalized[: max_len - 1].rstrip() + "…"
    return normalized


def canonicalize_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    parsed = urlparse(raw_url.strip())
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower().removeprefix("www.")
    clean_query = [
        (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in TRACKING_PARAMS
    ]
    path = parsed.path.rstrip("/") or "/"
    return urlunparse((scheme, netloc, path, "", urlencode(clean_query), ""))


def deduplicate_items(items: list[dict[str, Any]], similarity_threshold: float = 0.84) -> list[dict[str, Any]]:
    seen_urls: set[str] = set()
    kept: list[dict[str, Any]] = []
    kept_titles_by_cat: dict[str, list[str]] = {}

    for item in items:
        curl = item["canonical_url"]
        if not curl or curl in seen_urls:
            continue
        title_norm = re.sub(r"[^a-z0-9]+", " ", item["original_title"].lower()).strip()
        if not title_norm:
            continue
        cat_titles = kept_titles_by_cat.setdefault(item["category"], [])
        if any(SequenceMatcher(None, title_norm, prev).ratio() >= similarity_threshold for prev in cat_titles):
            continue
        seen_urls.add(curl)
        cat_titles.append(title_norm)
        kept.append(item)
    return kept


def _parse_rss_datetime(entry: Any) -> str | None:
    parsed_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed_struct:
        return None
    try:
        ts = timegm(parsed_struct)
        return datetime.fromtimestamp(ts, tz=UTC).isoformat()
    except (OverflowError, TypeError, ValueError):
        return None


async def fetch_rss_source(client: httpx.AsyncClient, source: SourceRecord) -> list[dict[str, Any]]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    items: list[dict[str, Any]] = []
    for entry in parsed.entries[: source.max_items]:
        link = entry.get("link") or ""
        title = clean_text(entry.get("title") or "", max_len=240)
        if not link or not title:
            continue
        summary_raw = entry.get("summary") or entry.get("description") or ""
        if not summary_raw and entry.get("content"):
            summary_raw = entry["content"][0].get("value", "")
        items.append(
            {
                "source_id": source.id,
                "category": source.category,
                "source_name": source.name,
                "canonical_url": canonicalize_url(link),
                "url": link.strip(),
                "original_title": title,
                "raw_summary": clean_text(summary_raw, max_len=600),
                "published_at": _parse_rss_datetime(entry),
            }
        )
    return items


async def fetch_hn_top_source(client: httpx.AsyncClient, source: SourceRecord) -> list[dict[str, Any]]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    story_ids = (resp.json() or [])[: source.max_items]

    sem = asyncio.Semaphore(8)

    async def _get_item(story_id: int) -> dict[str, Any] | None:
        async with sem:
            r = await client.get(f"https://hacker-news.firebaseio.com/v0/item/{story_id}.json")
            if r.status_code != 200:
                return None
            data = r.json() or {}
            title = clean_text(data.get("title") or "", max_len=240)
            if not title:
                return None
            url = data.get("url") or f"https://news.ycombinator.com/item?id={story_id}"
            score = data.get("score", 0)
            descendants = data.get("descendants", 0)
            pub_ts = data.get("time")
            published_at = datetime.fromtimestamp(pub_ts, tz=UTC).isoformat() if pub_ts else None
            return {
                "source_id": source.id,
                "category": source.category,
                "source_name": source.name,
                "canonical_url": canonicalize_url(url),
                "url": url,
                "original_title": title,
                "raw_summary": f"Hacker News story ({score} points, {descendants} comments).",
                "published_at": published_at,
            }

    results = await asyncio.gather(*(_get_item(sid) for sid in story_ids), return_exceptions=True)
    return [r for r in results if isinstance(r, dict)]


async def fetch_hn_search_source(client: httpx.AsyncClient, source: SourceRecord) -> list[dict[str, Any]]:
    resp = await client.get(source.url)
    resp.raise_for_status()
    hits = (resp.json() or {}).get("hits", [])[: source.max_items]
    items: list[dict[str, Any]] = []
    for hit in hits:
        title = clean_text(hit.get("title") or "", max_len=240)
        if not title:
            continue
        object_id = hit.get("objectID", "")
        url = hit.get("url") or f"https://news.ycombinator.com/item?id={object_id}"
        points = hit.get("points") or 0
        comments = hit.get("num_comments") or 0
        published_at = hit.get("created_at")
        items.append(
            {
                "source_id": source.id,
                "category": source.category,
                "source_name": source.name,
                "canonical_url": canonicalize_url(url),
                "url": url,
                "original_title": title,
                "raw_summary": f"HN discussion ({points} points, {comments} comments).",
                "published_at": published_at,
            }
        )
    return items


async def fetch_all_sources(
    sources: list[SourceRecord],
    *,
    lookback_hours: int = 36,
    category_lookback: dict[str, int] | None = None,
    timeout_seconds: float = 12.0,
) -> tuple[list[dict[str, Any]], dict[int, str | None]]:
    now_utc = datetime.now(UTC)
    lookback_map = category_lookback or {}
    sem = asyncio.Semaphore(8)
    status_by_source: dict[int, str | None] = {}
    collected: list[dict[str, Any]] = []

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:

        async def _fetch_one(src: SourceRecord) -> list[dict[str, Any]]:
            async with sem:
                try:
                    if src.kind == "hn_top":
                        items = await fetch_hn_top_source(client, src)
                    elif src.kind == "hn_search":
                        items = await fetch_hn_search_source(client, src)
                    else:
                        items = await fetch_rss_source(client, src)
                    status_by_source[src.id] = None
                    return items
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    status_by_source[src.id] = f"{type(exc).__name__}: {exc}"[:240]
                    return []

        results = await asyncio.gather(*(_fetch_one(s) for s in sources))

    for batch in results:
        for item in batch:
            pub = item.get("published_at")
            if pub:
                try:
                    dt = datetime.fromisoformat(pub)
                    hours = lookback_map.get(item["category"], lookback_hours)
                    if dt < (now_utc - timedelta(hours=hours)):
                        continue
                except ValueError:
                    pass
            collected.append(item)

    return deduplicate_items(collected), status_by_source
