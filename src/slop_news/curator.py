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

        candidates = raw_items[:20]
        if not self.settings.llm_configured and self._client is None:
            return self._fallback_curate(candidates)

        lang_label = "German" if self.settings.digest_language.lower().startswith("de") else "English"
        system_prompt = (
            "You are a calm, factual news editor for a desensationalized daily briefing called Slop News.\n"
            "Your job: select the most genuinely informative, non-duplicate stories, strip all clickbait, "
            "hyperbole, and rage-bait, and rewrite them in plain, neutral prose.\n"
            f"Write all output fields in {lang_label}.\n"
            "Return ONLY valid JSON matching this schema:\n"
            '{"stories": [{"index": 0, "clean_title": "...", "summary": "1-2 neutral sentences", '
            '"why_it_matters": "1 short practical sentence", "tags": ["tag1", "tag2"], '
            '"score": 8, "slop_score": 4}]}\n'
            "- index MUST match the integer id of the chosen input item.\n"
            "- score is 1..10 (10 = essential, high signal).\n"
            "- slop_score is 0..10 (how clickbaity/sensational the original headline was).\n"
            "- Deduplicate stories covering the same underlying event (keep the strongest single source)."
        )

        packed = [
            {
                "index": idx,
                "source": item["source_name"],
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

        lang_label = "German" if self.settings.digest_language.lower().startswith("de") else "English"
        system_prompt = (
            "You write a calm, concise 4-to-5 bullet executive TL;DR for a daily news briefing.\n"
            f"Write in {lang_label}. No hype, no emojis, just signal.\n"
            'Return ONLY valid JSON: {"title": "Short calm edition headline", "bullets": ["...", "..."]}'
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
