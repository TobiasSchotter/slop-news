from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=None, extra="ignore")

    llm_base_url: str = Field(default="", alias="LLM_BASE_URL")
    llm_api_key: str = Field(default="", alias="LLM_API_KEY")
    llm_model: str = Field(default="glm-4-flash", alias="LLM_MODEL")

    digest_language: str = Field(default="en", alias="DIGEST_LANGUAGE")
    max_items_per_category: int = Field(default=8, alias="MAX_ITEMS_PER_CATEGORY")
    lookback_hours: int = Field(default=36, alias="LOOKBACK_HOURS")

    schedule_enabled: bool = Field(default=True, alias="SCHEDULE_ENABLED")
    schedule_time: str = Field(default="07:00", alias="SCHEDULE_TIME")
    timezone: str = Field(default="Europe/Berlin", alias="TIMEZONE")

    database_path: Path = Field(default=Path("data/slop_news.db"), alias="DATABASE_PATH")
    sources_file: Path = Field(default=Path("sources.yaml"), alias="SOURCES_FILE")
    app_host: str = Field(default="0.0.0.0", alias="APP_HOST")
    app_port: int = Field(default=8000, alias="APP_PORT")

    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")
    site_passcode: str = Field(default="", alias="SITE_PASSCODE")

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_base_url.strip() and self.llm_api_key.strip())

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token.strip() and self.telegram_chat_id.strip())


class CategoryConfig(BaseModel):
    slug: str
    label: str
    description: str = ""
    focus_prompt: str = ""
    lookback_hours: int | None = None


class SourceSeed(BaseModel):
    name: str
    category: str
    kind: Literal["rss", "hn_top", "hn_search"] = "rss"
    url: str
    max_items: int = 15
    enabled: bool = True


class SourcesManifest(BaseModel):
    categories: dict[str, CategoryConfig] = Field(default_factory=dict)
    sources: list[SourceSeed] = Field(default_factory=list)


def load_sources_manifest(path: Path) -> SourcesManifest:
    if not path.exists():
        return SourcesManifest()
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    categories: dict[str, CategoryConfig] = {}
    for slug, cfg in (raw.get("categories") or {}).items():
        categories[slug] = CategoryConfig(slug=slug, **(cfg or {}))
    sources = [SourceSeed(**item) for item in (raw.get("sources") or [])]
    return SourcesManifest(categories=categories, sources=sources)
