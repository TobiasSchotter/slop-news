# slop-news — Project Memory & Conventions

## Architecture
- **Stack:** Python 3.12, FastAPI, `uv`, SQLite (`aiosqlite`, WAL mode), APScheduler, Jinja2 + Tailwind UI.
- **Ingestion (`src/slop_news/fetcher.py`):** Zero-CAPTCHA, API/RSS-first ingestion (`rss`, `hn_top`, `hn_search`) with URL canonicalization and fuzzy title deduplication. Default feeds live in `sources.yaml` across `world`, `investment`, `ai_software`, `hetzner`, and `crypto` (in that order).
- **Markets (`src/slop_news/markets.py`):** Multi-timeframe Yahoo Finance snapshots (`1h`, `1d`, `1w`, `1m`, `3m`, `1y`, `5y`) ordered ETF/Index (`^GSPC`) → Stock (`GOOGL`) → Bitcoin (`BTC-USD`) → Gold (`GC=F`), plus a ~110-company S&P 500 sector treemap heatmap (`1d`, `1w`, `1m`) cached in SQLite (`sp500_heatmap`).
- **Curation (`src/slop_news/curator.py`):** OpenAI-compatible `AsyncOpenAI` client pointed at Hetzner Inference API (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`). Uses integer index grounding so URLs cannot be hallucinated, with automatic raw preview fallback when LLM credentials are unset.
- **Pipeline (`src/slop_news/pipeline.py`):** Serialized via `asyncio.Lock`, persists runs and digests in SQLite, optional Telegram Bot push.
- **Deployment:** Single Docker container bound to `127.0.0.1:8001:8000` (`docker-compose.yml`), non-root user, `mem_limit: 512m`, persistent Docker volume (`slop_news_data:/app/data`). Secrets injected at runtime via `scripts/deploy.sh` (`sops exec-env secrets.enc.env`).

## Security & Secrets
- Never read, edit, or commit `.env`, `secrets.enc.env`, or `.sops.yaml`. Keep `.env.example` up to date whenever new environment variables are introduced.
