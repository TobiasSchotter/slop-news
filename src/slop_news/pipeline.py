from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from slop_news.config import CategoryConfig, Settings
from slop_news.curator import NewsCurator
from slop_news.db import Database
from slop_news.fetcher import fetch_all_sources
from slop_news.markets import fetch_market_snapshots

logger = logging.getLogger(__name__)


class BriefingPipeline:
    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        categories: dict[str, CategoryConfig],
        curator: NewsCurator | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.categories = categories
        self.curator = curator or NewsCurator(settings)
        self._lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._lock.locked()

    async def run(self, trigger: str = "manual", language: str | None = None) -> dict[str, Any]:
        if self._lock.locked():
            return {"status": "already_running"}

        lang = (language or self.settings.digest_language).lower()
        if lang not in {"en", "de"}:
            lang = self.settings.digest_language

        async with self._lock:
            run_id = await self.db.start_run(trigger)
            try:
                self.curator.reset_usage()
                orig_lang = self.settings.digest_language
                self.settings.digest_language = lang
                try:
                    sources = await self.db.list_sources(enabled_only=True)
                    category_lookback = {
                        slug: cfg.lookback_hours
                        for slug, cfg in self.categories.items()
                        if cfg.lookback_hours is not None
                    }
                    (fetched_items, status_by_source), market_snaps = await asyncio.gather(
                        fetch_all_sources(
                            sources,
                            lookback_hours=self.settings.lookback_hours,
                            category_lookback=category_lookback,
                        ),
                        fetch_market_snapshots(),
                    )
                    await self.db.save_market_snapshots(market_snaps)
                    for src_id, err in status_by_source.items():
                        await self.db.update_source_fetch_status(src_id, err)

                    inserted_raw = await self.db.upsert_raw_items(fetched_items)

                    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
                    for item in fetched_items:
                        grouped[item["category"]].append(item)

                    curated_items = await self.curator.curate_all(self.categories, grouped)

                    tz = ZoneInfo(self.settings.timezone)
                    edition_date = datetime.now(tz).strftime("%Y-%m-%d")
                    title, tldr = await self.curator.generate_tldr(edition_date, curated_items)
                finally:
                    self.settings.digest_language = orig_lang

                model_used = (
                    self.settings.llm_model
                    if (self.settings.llm_configured or self.curator._client is not None)
                    else "fallback-no-llm"
                )

                digest_id = await self.db.create_digest(
                    edition_date=edition_date,
                    title=title,
                    tldr=tldr,
                    model_used=model_used,
                    language=lang,
                    total_raw_fetched=len(fetched_items),
                    items=curated_items,
                )

                failed_sources = sum(1 for err in status_by_source.values() if err)
                stats = {
                    "sources_checked": len(sources),
                    "sources_failed": failed_sources,
                    "raw_fetched": len(fetched_items),
                    "raw_new": inserted_raw,
                    "selected": len(curated_items),
                    "markets_updated": len(market_snaps),
                    "model_used": model_used,
                    "prompt_tokens": self.curator.usage["prompt_tokens"],
                    "completion_tokens": self.curator.usage["completion_tokens"],
                    "total_tokens": self.curator.usage["total_tokens"],
                }

                await self.db.finish_run(run_id, status="ok", digest_id=digest_id, stats=stats)

                if self.settings.telegram_configured and curated_items:
                    await self._send_telegram_summary(title, tldr, edition_date, len(curated_items))

                return {"status": "ok", "run_id": run_id, "digest_id": digest_id, "stats": stats}
            except Exception as exc:
                logger.exception("Briefing pipeline run %s failed", run_id)
                await self.db.finish_run(run_id, status="error", error=f"{type(exc).__name__}: {exc}")
                raise

    async def _send_telegram_summary(
        self,
        title: str,
        tldr: list[str],
        edition_date: str,
        story_count: int,
    ) -> None:
        lines = [f"Slop News — {edition_date}", title, ""]
        for bullet in tldr[:5]:
            lines.append(f"• {bullet}")
        lines.append(f"\n({story_count} curated stories)")
        text = "\n".join(lines)
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    url,
                    json={
                        "chat_id": self.settings.telegram_chat_id,
                        "text": text,
                        "disable_web_page_preview": True,
                    },
                )
        except httpx.HTTPError as exc:
            logger.warning("Telegram notification failed: %s", exc)
