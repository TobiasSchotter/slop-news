from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from slop_news.config import CategoryConfig, Settings, SourceSeed, load_sources_manifest
from slop_news.curator import NewsCurator, extract_json_payload, rank_candidates
from slop_news.db import Database, SourceRecord
from slop_news.fetcher import canonicalize_url, deduplicate_items, fetch_rss_source
from slop_news.main import create_app
from slop_news.markets import (
    DEFAULT_ASSETS,
    MarketAsset,
    SP500Constituent,
    build_multi_timeframe_snapshot,
    parse_sp500_constituent_chart,
    parse_yahoo_chart,
)
from slop_news.pipeline import BriefingPipeline


def test_canonicalize_url_strips_tracking_and_www() -> None:
    u1 = canonicalize_url("https://www.Example.com/news/post/?utm_source=twitter&id=42&fbclid=abc")
    u2 = canonicalize_url("https://example.com/news/post?id=42")
    assert u1 == u2 == "https://example.com/news/post?id=42"


def test_deduplicate_items_removes_url_and_fuzzy_title_dupes() -> None:
    items = [
        {
            "category": "bikes",
            "canonical_url": "https://a.example/1",
            "original_title": "Canyon Launches New Grail CFR Gravel Bike for 2026",
        },
        {
            "category": "bikes",
            "canonical_url": "https://a.example/1",
            "original_title": "Duplicate URL different title",
        },
        {
            "category": "bikes",
            "canonical_url": "https://b.example/2",
            "original_title": "Canyon Launches New Grail CFR Gravel Bike for 2026!",
        },
        {
            "category": "bikes",
            "canonical_url": "https://c.example/3",
            "original_title": "Shimano GRX Di2 12-Speed First Ride Review",
        },
    ]
    deduped = deduplicate_items(items)
    assert len(deduped) == 2
    assert deduped[0]["canonical_url"] == "https://a.example/1"
    assert deduped[1]["canonical_url"] == "https://c.example/3"


def test_extract_json_payload_handles_fences() -> None:
    raw = 'Here is the JSON:\n```json\n{"stories": [{"index": 0}]}\n```'
    parsed = extract_json_payload(raw)
    assert parsed == {"stories": [{"index": 0}]}


@pytest.mark.asyncio
async def test_fetch_rss_source_parses_feed() -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
      <item>
        <title>New Gravel Bike Released</title>
        <link>https://bikes.example/new-gravel?utm_source=rss</link>
        <description>&lt;p&gt;Lighter frame and 50mm tire clearance.&lt;/p&gt;</description>
      </item>
    </channel></rss>"""

    transport = httpx.MockTransport(lambda req: httpx.Response(200, content=rss_xml))
    source = SourceRecord(
        id=1,
        name="Test Bikes",
        category="bikes",
        kind="rss",
        url="https://bikes.example/feed.xml",
        max_items=10,
        enabled=True,
        last_fetched_at=None,
        last_error=None,
    )
    async with httpx.AsyncClient(transport=transport) as client:
        items = await fetch_rss_source(client, source)

    assert len(items) == 1
    assert items[0]["original_title"] == "New Gravel Bike Released"
    assert items[0]["canonical_url"] == "https://bikes.example/new-gravel"
    assert "50mm tire clearance" in items[0]["raw_summary"]


@pytest.mark.asyncio
async def test_curator_with_mock_openai(tmp_path: Path) -> None:
    settings = Settings(
        LLM_BASE_URL="https://mock.local/v1",
        LLM_API_KEY="test-key",
        LLM_MODEL="glm-4-flash",
        DATABASE_PATH=tmp_path / "test.db",
    )

    curation_json = json.dumps(
        {
            "stories": [
                {
                    "index": 0,
                    "clean_title": "Hetzner launches new ARM cloud servers",
                    "summary": "Hetzner added updated Ampere instances in Nuremberg with lower pricing.",
                    "why_it_matters": "Cheaper compute option for personal VPS workloads.",
                    "tags": ["hetzner", "arm"],
                    "score": 9,
                    "slop_score": 7,
                }
            ]
        }
    )

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content=curation_json))]
                    )
                )
            )
        )
    )

    curator = NewsCurator(settings, client=fake_client)  # type: ignore[arg-type]
    cat = CategoryConfig(slug="hetzner", label="Hetzner")
    raw_items = [
        {
            "category": "hetzner",
            "source_name": "HN",
            "url": "https://hetzner.example/arm",
            "original_title": "INSANE!! Hetzner JUST DESTROYED AWS with THIS server!",
            "raw_summary": "New ARM instances.",
            "published_at": "2026-12-20T10:00:00+00:00",
        }
    ]
    curated = await curator.curate_category(cat, raw_items)
    assert len(curated) == 1
    assert curated[0]["clean_title"] == "Hetzner launches new ARM cloud servers"
    assert curated[0]["url"] == "https://hetzner.example/arm"
    assert curated[0]["slop_score"] == 7


@pytest.mark.asyncio
async def test_db_and_pipeline_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = Database(tmp_path / "slop.db")
    await db.init()
    await db.seed_sources(
        [
            SourceSeed(
                name="Test Feed",
                category="hetzner",
                kind="rss",
                url="https://example.com/rss",
            )
        ]
    )

    async def fake_fetch(sources, lookback_hours=36, category_lookback=None):
        return (
            [
                {
                    "source_id": sources[0].id,
                    "category": "hetzner",
                    "source_name": "Test Feed",
                    "canonical_url": "https://example.com/item1",
                    "url": "https://example.com/item1",
                    "original_title": "Hetzner Inference adds GLM flash model",
                    "raw_summary": "Fast OpenAI-compatible inference.",
                    "published_at": "2026-12-20T12:00:00+00:00",
                }
            ],
            {sources[0].id: None},
        )

    monkeypatch.setattr("slop_news.pipeline.fetch_all_sources", fake_fetch)
    monkeypatch.setattr("slop_news.pipeline.fetch_market_snapshots", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        "slop_news.pipeline.fetch_sp500_heatmap",
        AsyncMock(return_value={"fetched_at": "", "count": 0, "items": []}),
    )

    settings = Settings(DATABASE_PATH=tmp_path / "slop.db", SCHEDULE_ENABLED=False)
    pipeline = BriefingPipeline(
        settings=settings,
        db=db,
        categories={"hetzner": CategoryConfig(slug="hetzner", label="Hetzner")},
    )
    result = await pipeline.run(trigger="test")
    assert result["status"] == "ok"
    assert result["stats"]["selected"] == 1

    latest = await db.get_digest()
    assert latest is not None
    assert latest["total_selected"] == 1
    assert latest["items"][0]["clean_title"] == "Hetzner Inference adds GLM flash model"


def test_fastapi_routes_and_sources_crud(tmp_path: Path) -> None:
    sources_yaml = tmp_path / "sources.yaml"
    sources_yaml.write_text(
        """
categories:
  hetzner:
    label: "Hetzner"
sources:
  - name: "Hetzner Status"
    category: "hetzner"
    kind: "rss"
    url: "https://status.hetzner.com/en.atom"
""",
        encoding="utf-8",
    )
    settings = Settings(
        DATABASE_PATH=tmp_path / "app.db",
        SOURCES_FILE=sources_yaml,
        SCHEDULE_ENABLED=False,
    )
    app = create_app(settings=settings, enable_scheduler=False)

    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["enabled_sources"] == 1

        home = client.get("/")
        assert home.status_code == 200
        assert "Slop News" in home.text
        assert "Generate Now" not in home.text

        # Verify template renders cleanly when S&P 500 heatmap is populated
        import asyncio
        asyncio.run(
            app.state.db.save_sp500_heatmap(
                {
                    "fetched_at": "2026-12-22T20:00:00+00:00",
                    "count": 1,
                    "items": [
                        {
                            "symbol": "AAPL",
                            "name": "Apple",
                            "sector": "Technology",
                            "weight": 3500,
                            "price": 225.0,
                            "change_1d": 1.2,
                            "change_1w": 2.4,
                            "change_1m": 5.1,
                        }
                    ],
                }
            )
        )
        home_with_heatmap = client.get("/")
        assert home_with_heatmap.status_code == 200
        assert "1 companies" in home_with_heatmap.text
        assert "sp500-treemap" in home_with_heatmap.text

        admin = client.get("/admin")
        assert admin.status_code == 200
        assert "Generate Now" in admin.text

        sources_page = client.get("/sources")
        assert sources_page.status_code == 200
        assert "Hetzner Status" in sources_page.text

        add_resp = client.post(
            "/sources/add",
            data={
                "name": "Extra Feed",
                "category": "hetzner",
                "kind": "rss",
                "url": "https://example.com/extra.xml",
                "max_items": "10",
            },
            follow_redirects=False,
        )
        assert add_resp.status_code == 303

        api_sources = client.get("/api/sources").json()
        assert len(api_sources) == 2


def test_parse_yahoo_chart_computes_changes() -> None:
    asset = MarketAsset(symbol="GOOGL", label="Alphabet (GOOGL)", unit="USD", decimals=2)
    payload = {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketPrice": 220.0},
                    "timestamp": [1734000000, 1734086400, 1734172800],
                    "indicators": {"quote": [{"close": [200.0, 210.0, 220.0]}]},
                }
            ]
        }
    }
    snap = parse_yahoo_chart(asset, payload)
    assert snap["price"] == 220.0
    assert snap["change_30d_pct"] == 10.0
    assert snap["change_1d_pct"] == 4.76
    assert len(snap["dates"]) == 3
    assert snap["closes"] == [200.0, 210.0, 220.0]


def test_rank_candidates_boosts_multi_source_breaking_news() -> None:
    items = [
        {
            "source_name": "NoisyBlog",
            "original_title": f"Routine minor update number {i}",
            "published_at": f"2026-12-21T18:0{i}:00+00:00",
        }
        for i in range(6)
    ] + [
        {
            "source_name": "Bloomberg Markets",
            "original_title": "Anthropic joins S&P 500 and Nasdaq after surge",
            "published_at": "2026-12-21T14:00:00+00:00",
        },
        {
            "source_name": "WSJ Markets",
            "original_title": "Anthropic added to Nasdaq and S&P 500 index",
            "published_at": "2026-12-21T13:00:00+00:00",
        },
    ]
    ranked = rank_candidates(items, max_candidates=5, max_per_source=2)
    assert ranked[0]["sources_covering"] >= 2
    assert "Anthropic" in ranked[0]["original_title"]
    noisy_count = sum(1 for r in ranked if r["source_name"] == "NoisyBlog")
    assert noisy_count <= 2


def test_passcode_gate_protects_reader_and_unlocks_with_cookie(tmp_path: Path) -> None:
    sources_yaml = tmp_path / "sources.yaml"
    sources_yaml.write_text("categories: {}\nsources: []\n", encoding="utf-8")
    settings = Settings(
        DATABASE_PATH=tmp_path / "gate.db",
        SOURCES_FILE=sources_yaml,
        SCHEDULE_ENABLED=False,
        SITE_PASSCODE="1243",
    )
    app = create_app(settings=settings, enable_scheduler=False)

    with TestClient(app) as client:
        # Unauthenticated reader is redirected to /unlock
        r = client.get("/", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"].startswith("/unlock")

        # Healthcheck & /admin bypass reader passcode (protected by Caddy Basic Auth instead)
        assert client.get("/api/health").status_code == 200
        assert client.get("/admin").status_code == 200

        # Wrong passcode stays locked
        bad = client.post("/unlock", data={"passcode": "0000", "next": "/"}, follow_redirects=False)
        assert bad.status_code == 303
        assert "error=1" in bad.headers["location"]

        # Correct passcode sets HttpOnly cookie and unlocks /
        good = client.post("/unlock", data={"passcode": "1243", "next": "/"}, follow_redirects=False)
        assert good.status_code == 303
        assert good.headers["location"] == "/"
        assert "slop_gate" in client.cookies

        unlocked = client.get("/")
        assert unlocked.status_code == 200
        assert "Slop News" in unlocked.text


def test_default_assets_sorted_etf_stock_btc_gold() -> None:
    assert [a.symbol for a in DEFAULT_ASSETS] == ["^GSPC", "GOOGL", "BTC-USD", "GC=F"]


def test_build_multi_timeframe_snapshot_and_sp500_parser() -> None:
    asset = DEFAULT_ASSETS[1]  # GOOGL
    base_ts = 1734000000
    payload_1d = {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketPrice": 205.0, "chartPreviousClose": 200.0},
                    "timestamp": [base_ts + i * 300 for i in range(20)],
                    "indicators": {"quote": [{"close": [200.0 + i * 0.25 for i in range(20)]}]},
                }
            ]
        }
    }
    payload_1y = {
        "chart": {
            "result": [
                {
                    "meta": {"regularMarketPrice": 205.0},
                    "timestamp": [base_ts + i * 86400 for i in range(120)],
                    "indicators": {"quote": [{"close": [150.0 + i * 0.45 for i in range(120)]}]},
                }
            ]
        }
    }
    snap = build_multi_timeframe_snapshot(
        asset,
        payload_1d=payload_1d,
        payload_5d=payload_1d,
        payload_1y=payload_1y,
        payload_5y=payload_1y,
    )
    for tf in ("1h", "1d", "1w", "1m", "3m", "1y", "5y"):
        assert tf in snap["series"]
        assert len(snap["series"][tf]["closes"]) >= 2
    assert snap["change_1d_pct"] == 2.5

    sp_item = parse_sp500_constituent_chart(
        SP500Constituent("AAPL", "Apple", "Technology", 3500),
        {
            "chart": {
                "result": [
                    {
                        "meta": {"regularMarketPrice": 220.0},
                        "timestamp": [base_ts + i * 86400 for i in range(10)],
                        "indicators": {"quote": [{"close": [200.0, 202.0, 204.0, 206.0, 210.0, 212.0, 214.0, 216.0, 218.0, 220.0]}]},
                    }
                ]
            }
        },
    )
    assert sp_item is not None
    assert sp_item["symbol"] == "AAPL"
    assert sp_item["change_1m"] == 10.0
    assert sp_item["change_1d"] == round(((220.0 - 218.0) / 218.0) * 100.0, 2)


def test_sources_manifest_categories_and_ordering() -> None:
    manifest = load_sources_manifest(Path("sources.yaml"))
    slugs = list(manifest.categories.keys())
    assert "world" in slugs
    assert "bikes" not in slugs
    assert slugs.index("hetzner") < slugs.index("crypto")
    assert slugs[-1] == "crypto"
