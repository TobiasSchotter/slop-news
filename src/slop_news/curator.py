from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from openai import APIError, AsyncOpenAI
from pydantic import BaseModel, Field, ValidationError

from slop_news.config import CategoryConfig, Settings

logger = logging.getLogger(__name__)

JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
WORD_RE = re.compile(r"[a-z0-9]{4,}")
STOPWORDS = {
    "about", "after", "again", "against", "been", "before", "being", "between",
    "could", "first", "from", "have", "into", "just", "make", "more", "most",
    "news", "over", "said", "says", "some", "still", "than", "that", "their",
    "them", "then", "there", "these", "they", "this", "through", "today",
    "under", "update", "very", "week", "what", "when", "where", "which",
    "while", "will", "with", "would", "year", "years", "your",
}
TIER1_SOURCES = {
    "Techmeme",
    "Bloomberg Markets",
    "Bloomberg Tech",
    "WSJ Markets",
    "WSJ Tech",
    "Financial Times",
    "OpenAI News",
    "Hacker News Top",
    "The Block",
    "Rennrad-News.de",
    "GRAN FONDO Cycling",
    "Hetzner Status",
}


def _headline_tokens(title: str) -> set[str]:
    return {w for w in WORD_RE.findall((title or "").lower()) if w not in STOPWORDS}


def rank_candidates(
    raw_items: list[dict[str, Any]],
    *,
    max_candidates: int = 30,
    max_per_source: int = 5,
) -> list[dict[str, Any]]:
    """Prioritize multi-source breaking news and prevent any single noisy feed from hogging slots."""
    if not raw_items:
        return []

    tokens_list = [_headline_tokens(it.get("original_title", "")) for it in raw_items]
    scored: list[tuple[tuple[int, int, str], int, dict[str, Any]]] = []

    for idx, item in enumerate(raw_items):
        toks = tokens_list[idx]
        corroborating_sources = {item.get("source_name", "")}
        if len(toks) >= 2:
            for other_idx, other_toks in enumerate(tokens_list):
                if other_idx == idx:
                    continue
                other_src = raw_items[other_idx].get("source_name", "")
                if other_src in corroborating_sources:
                    continue
                if len(toks & other_toks) >= 2:
                    corroborating_sources.add(other_src)

        corrob = len(corroborating_sources)
        tier = 1 if item.get("source_name") in TIER1_SOURCES else 0
        pub = str(item.get("published_at") or "")
        enriched = dict(item)
        enriched["sources_covering"] = corrob
        scored.append(((corrob, tier, pub), idx, enriched))

    scored.sort(key=lambda x: x[0], reverse=True)

    selected: list[dict[str, Any]] = []
    per_source: dict[str, int] = {}
    for _, _, item in scored:
        src = item.get("source_name", "")
        if per_source.get(src, 0) >= max_per_source:
            continue
        per_source[src] = per_source.get(src, 0) + 1
        selected.append(item)
        if len(selected) >= max_candidates:
            break
    return selected


class CuratedStory(BaseModel):
    index: int
    clean_title: str
    summary: str
    why_it_matters: str = ""
    tags: list[str] = Field(default_factory=list)
    score: int = Field(default=6, ge=1, le=10)
    slop_score: int = Field(default=0, ge=0, le=10)


class CategoryCurationResponse(BaseModel):
    stories: list[CuratedStory] = Field(default_factory=list)


class TldrResponse(BaseModel):
    title: str = "Daily Briefing"
    bullets: list[str] = Field(default_factory=list)


def extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        return {}
    match = JSON_FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]
    return json.loads(text)


class NewsCurator:
    def __init__(self, settings: Settings, client: AsyncOpenAI | None = None) -> None:
        self.settings = settings
        self._client = client
        self.usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def reset_usage(self) -> None:
        self.usage = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

    def _get_client(self) -> AsyncOpenAI:
        if self._client is None:
            self._client = AsyncOpenAI(
                base_url=self.settings.llm_base_url,
                api_key=self.settings.llm_api_key,
                timeout=60.0,
            )
        return self._client

    async def _chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
    ) -> dict[str, Any]:
        client = self._get_client()
        kwargs: dict[str, Any] = {
            "model": self.settings.llm_model,
            "temperature": 0.2,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = await client.chat.completions.create(
                **kwargs,
                response_format={"type": "json_object"},
            )
        except APIError:
            # Some OpenAI-compatible endpoints reject response_format; retry cleanly without it.
            resp = await client.chat.completions.create(**kwargs)

        usage = getattr(resp, "usage", None)
        if usage is not None:
            self.usage["prompt_tokens"] += int(getattr(usage, "prompt_tokens", 0) or 0)
            self.usage["completion_tokens"] += int(getattr(usage, "completion_tokens", 0) or 0)
            self.usage["total_tokens"] += int(getattr(usage, "total_tokens", 0) or 0)

        content = (resp.choices[0].message.content or "").strip()
        if not content:
            raise ValueError(f"Empty LLM content (finish_reason={resp.choices[0].finish_reason})")
        return extract_json_payload(content)

    async def curate_category(
        self,
        category: CategoryConfig,
        raw_items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        if not raw_items:
            return []

        candidates = rank_candidates(raw_items, max_candidates=30, max_per_source=5)
        if not self.settings.llm_configured and self._client is None:
            return self._fallback_curate(candidates)

        system_prompt = (
            "You are a sharp, ruthless senior editor for Slop News — a high-signal, zero-filler English daily briefing.\n"
            "Your job: pick ONLY genuinely important, interesting, high-impact stories; strip clickbait and hyperbole; "
            "and write crisp, factual English summaries (translate non-English source items into clean English).\n"
            "CRITICAL EDITORIAL RULES:\n"
            "- Strongly prioritize major breaking events: index additions (S&P 500, Nasdaq), major AI launches "
            "(OpenAI, Anthropic, Google, Meta, Nvidia), major stock/macro shocks, IPOs, M&A, and stories with sources_covering >= 2.\n"
            "- Ruthlessly REJECT boring filler, routine minor PR, generic advice, opinion fluff, and low-impact chatter.\n"
            "- Quality over quota: if only 3 or 4 candidates are truly worth reading, return only those — NEVER pad with boring stories.\n"
            "- Deduplicate stories covering the same event (keep the single best source).\n"
            "Return ONLY valid JSON matching this schema:\n"
            '{"stories": [{"index": 0, "clean_title": "...", "summary": "1-2 sharp factual sentences", '
            '"why_it_matters": "1 concise practical takeaway", "tags": ["tag1", "tag2"], '
            '"score": 9, "slop_score": 4}]}\n'
            "- index MUST match the integer id of the chosen input item.\n"
            "- score is 1..10 (only include stories >= 6).\n"
            "- slop_score is 0..10 (how clickbaity/sensational the original headline was)."
        )

        packed = [
            {
                "index": idx,
                "source": item["source_name"],
                "sources_covering": item.get("sources_covering", 1),
                "title": item["original_title"],
                "snippet": item.get("raw_summary", "")[:180],
            }
            for idx, item in enumerate(candidates)
        ]

        user_prompt = (
            f"Category: {category.label}\n"
            f"Editorial focus: {category.focus_prompt or category.description}\n"
            f"Select up to {self.settings.max_items_per_category} best stories from the candidates below.\n"
            f"Candidates JSON:\n{json.dumps(packed, ensure_ascii=False)}"
        )

        try:
            payload = await self._chat_json(system_prompt, user_prompt)
            parsed = CategoryCurationResponse.model_validate(payload)
        except (APIError, ValidationError, ValueError, KeyError) as exc:
            logger.warning("LLM curation failed for %s (%s); falling back to raw top items", category.slug, exc)
            return self._fallback_curate(candidates)

        selected: list[dict[str, Any]] = []
        used_indices: set[int] = set()
        for story in parsed.stories:
            if story.index < 0 or story.index >= len(candidates) or story.index in used_indices:
                continue
            used_indices.add(story.index)
            src_item = candidates[story.index]
            selected.append(
                {
                    "category": category.slug,
                    "source_name": src_item["source_name"],
                    "url": src_item["url"],
                    "clean_title": story.clean_title.strip() or src_item["original_title"],
                    "original_title": src_item["original_title"],
                    "summary": story.summary.strip() or src_item.get("raw_summary", ""),
                    "why_it_matters": story.why_it_matters.strip(),
                    "tags": [t.strip().lower() for t in story.tags[:4] if t.strip()],
                    "score": story.score,
                    "slop_score": story.slop_score,
                    "published_at": src_item.get("published_at"),
                }
            )
            if len(selected) >= self.settings.max_items_per_category:
                break

        selected.sort(key=lambda x: x["score"], reverse=True)
        return selected

    async def generate_tldr(
        self,
        edition_date: str,
        curated_items: list[dict[str, Any]],
    ) -> tuple[str, list[str]]:
        if not curated_items:
            return f"Briefing — {edition_date}", ["No new items met the briefing threshold today."]

        if not self.settings.llm_configured and self._client is None:
            bullets = [f"[{it['category']}] {it['clean_title']}" for it in curated_items[:5]]
            return f"Briefing — {edition_date} (Unfiltered Preview)", bullets

        system_prompt = (
            "You write a sharp, high-signal 4-to-5 bullet executive TL;DR in English for a daily briefing.\n"
            "Lead with the biggest market-moving and tech-breaking events first. No hype, no emojis, zero filler.\n"
            'Return ONLY valid JSON: {"title": "Short punchy factual edition headline", "bullets": ["...", "..."]}'
        )
        compact = [
            {
                "category": it["category"],
                "title": it["clean_title"],
                "summary": it["summary"],
                "score": it["score"],
            }
            for it in sorted(curated_items, key=lambda x: x["score"], reverse=True)[:16]
        ]
        user_prompt = (
            f"Edition date: {edition_date}\n"
            f"Selected stories:\n{json.dumps(compact, ensure_ascii=False)}"
        )

        try:
            payload = await self._chat_json(system_prompt, user_prompt)
            parsed = TldrResponse.model_validate(payload)
            title = parsed.title.strip() or f"Briefing — {edition_date}"
            bullets = [b.strip() for b in parsed.bullets[:5] if b.strip()]
            if bullets:
                return title, bullets
        except (APIError, ValidationError, ValueError, KeyError) as exc:
            logger.warning("LLM TL;DR generation failed: %s", exc)

        fallback_bullets = [it["clean_title"] for it in curated_items[:5]]
        return f"Briefing — {edition_date}", fallback_bullets

    async def curate_all(
        self,
        categories: dict[str, CategoryConfig],
        grouped_raw: dict[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        sem = asyncio.Semaphore(3)

        async def _run_cat(slug: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
            async with sem:
                cfg = categories.get(slug) or CategoryConfig(slug=slug, label=slug.replace("_", " ").title())
                return await self.curate_category(cfg, items)

        batches = await asyncio.gather(*(_run_cat(slug, items) for slug, items in grouped_raw.items()))
        out: list[dict[str, Any]] = []
        for batch in batches:
            out.extend(batch)
        return out

    def _fallback_curate(self, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in candidates[: self.settings.max_items_per_category]:
            out.append(
                {
                    "category": item["category"],
                    "source_name": item["source_name"],
                    "url": item["url"],
                    "clean_title": item["original_title"],
                    "original_title": item["original_title"],
                    "summary": item.get("raw_summary") or "LLM not configured; showing raw RSS preview.",
                    "why_it_matters": "",
                    "tags": ["preview"],
                    "score": 5,
                    "slop_score": 0,
                    "published_at": item.get("published_at"),
                }
            )
        return out
