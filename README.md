# Slop News

A calm, desensationalized daily news briefing powered by RSS/Atom feeds, Hacker News APIs, SQLite, and any OpenAI-compatible LLM (such as Hetzner Inference API).

## Default Topics
- **AI & Software** (Hacker News, Lobste.rs, Simon Willison, Hugging Face, TechCrunch AI, Heise, Golem, Ars Technica)
- **Investment & Markets** (Handelsblatt Finanzen, FAZ Finanzen, Tagesschau Wirtschaft, Finanzen.net, MarketWatch)
- **Road & Gravel Bikes** (Rennrad-News.de, GRAN FONDO, Gravel Cyclist, Road.cc, Bikepacking, Cyclingnews — prompted to focus on new bike/gear releases rather than race spoilers)
- **Hetzner** (Hetzner Status Atom, HN Algolia `hetzner` search, Google News RSS, `hcloud` CLI & Go SDK releases)

All sources are configured in `sources.yaml` and can also be added, toggled, or deleted directly in the `/sources` web UI.

## Secrets Setup (`sops` + PQ `age`)

Code reads strictly from environment variables (see `.env.example`). Never commit plaintext `.env` files.

1. Create `.sops.yaml` in the repo root with your PQ `age` public keys (MacBook + `nbg1` `/etc/sops/age/public.txt`):
   ```yaml
   creation_rules:
     - path_regex: secrets\.enc\.env$
       age: >-
         age1pq1<your-macbook-public-key>,
         age1pq1<nbg1-public-key>
   ```
2. Create and encrypt `secrets.enc.env` from `.env.example`:
   ```bash
   cp .env.example secrets.enc.env
   # Edit secrets.enc.env with your LLM_BASE_URL, LLM_API_KEY, LLM_MODEL, etc.
   sops --encrypt --in-place secrets.enc.env
   ```
   Later edits:
   ```bash
   sops secrets.enc.env
   ```

## Running with Docker (on `nbg1`)

```bash
./scripts/deploy.sh
```

Or without SOPS for an unfiltered RSS preview:
```bash
docker compose up -d --build
```

Access privately from your MacBook via SSH port forwarding:
```bash
ssh -p 2222 -L 8001:127.0.0.1:8001 vanschott@nbg1
# Open http://localhost:8001
```

## Local Development (`uv`)

```bash
uv sync
uv run pytest
uv run uvicorn slop_news.main:app --reload --port 8001
```
