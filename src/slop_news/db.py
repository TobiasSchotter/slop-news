from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import aiosqlite

from slop_news.config import SourceSeed

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    category TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'rss',
    url TEXT NOT NULL UNIQUE,
    max_items INTEGER NOT NULL DEFAULT 15,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_fetched_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    source_name TEXT NOT NULL,
    canonical_url TEXT NOT NULL UNIQUE,
    url TEXT NOT NULL,
    original_title TEXT NOT NULL,
    raw_summary TEXT NOT NULL DEFAULT '',
    published_at TEXT,
    fetched_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_items_category_fetched
    ON raw_items(category, fetched_at DESC);

CREATE TABLE IF NOT EXISTS digests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    edition_date TEXT NOT NULL,
    title TEXT NOT NULL,
    tldr_json TEXT NOT NULL DEFAULT '[]',
    model_used TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT 'en',
    total_raw_fetched INTEGER NOT NULL DEFAULT 0,
    total_selected INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS digest_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    digest_id INTEGER NOT NULL REFERENCES digests(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    source_name TEXT NOT NULL,
    url TEXT NOT NULL,
    clean_title TEXT NOT NULL,
    original_title TEXT NOT NULL,
    summary TEXT NOT NULL,
    why_it_matters TEXT NOT NULL DEFAULT '',
    tags_json TEXT NOT NULL DEFAULT '[]',
    score INTEGER NOT NULL DEFAULT 5,
    slop_score INTEGER NOT NULL DEFAULT 0,
    published_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_digest_items_digest
    ON digest_items(digest_id, category, score DESC);

CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    digest_id INTEGER REFERENCES digests(id) ON DELETE SET NULL,
    stats_json TEXT NOT NULL DEFAULT '{}',
    error TEXT
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    symbol TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '',
    unit TEXT NOT NULL,
    decimals INTEGER NOT NULL DEFAULT 2,
    is_currency INTEGER NOT NULL DEFAULT 1,
    usd_to_eur REAL NOT NULL DEFAULT 0.92,
    price REAL NOT NULL,
    change_1d_pct REAL NOT NULL DEFAULT 0.0,
    change_30d_pct REAL NOT NULL DEFAULT 0.0,
    dates_json TEXT NOT NULL DEFAULT '[]',
    closes_json TEXT NOT NULL DEFAULT '[]',
    series_json TEXT NOT NULL DEFAULT '{}',
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sp500_heatmap (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload_json TEXT NOT NULL DEFAULT '{}',
    fetched_at TEXT NOT NULL
);
"""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


@dataclass
class SourceRecord:
    id: int
    name: str
    category: str
    kind: str
    url: str
    max_items: int
    enabled: bool
    last_fetched_at: str | None
    last_error: str | None


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as db:
            await db.executescript(SCHEMA_SQL)
            # Lightweight idempotent column migrations for existing DBs
            cols = {
                r[1]
                for r in await db.execute_fetchall("PRAGMA table_info(market_snapshots)")
            }
            if "is_currency" not in cols:
                await db.execute(
                    "ALTER TABLE market_snapshots ADD COLUMN is_currency INTEGER NOT NULL DEFAULT 1"
                )
            if "usd_to_eur" not in cols:
                await db.execute(
                    "ALTER TABLE market_snapshots ADD COLUMN usd_to_eur REAL NOT NULL DEFAULT 0.92"
                )
            if "category" not in cols:
                await db.execute(
                    "ALTER TABLE market_snapshots ADD COLUMN category TEXT NOT NULL DEFAULT ''"
                )
            if "series_json" not in cols:
                await db.execute(
                    "ALTER TABLE market_snapshots ADD COLUMN series_json TEXT NOT NULL DEFAULT '{}'"
                )
            await db.commit()

    async def seed_sources(
        self,
        seeds: list[SourceSeed],
        *,
        valid_categories: set[str] | None = None,
        prune_urls: set[str] | None = None,
    ) -> int:
        inserted = 0
        now = utc_now_iso()
        async with aiosqlite.connect(self.path) as db:
            if valid_categories:
                placeholders = ",".join("?" for _ in valid_categories)
                await db.execute(
                    f"DELETE FROM sources WHERE category NOT IN ({placeholders})",
                    tuple(valid_categories),
                )
            if prune_urls:
                placeholders = ",".join("?" for _ in prune_urls)
                await db.execute(
                    f"DELETE FROM sources WHERE url IN ({placeholders})",
                    tuple(prune_urls),
                )
            for s in seeds:
                cur = await db.execute(
                    """
                    INSERT OR IGNORE INTO sources
                        (name, category, kind, url, max_items, enabled, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (s.name, s.category, s.kind, s.url, s.max_items, int(s.enabled), now),
                )
                if cur.rowcount:
                    inserted += 1
            await db.commit()
        return inserted

    async def list_sources(self, enabled_only: bool = False) -> list[SourceRecord]:
        query = """
            SELECT id, name, category, kind, url, max_items, enabled, last_fetched_at, last_error
            FROM sources
        """
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY category, name"
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(query)
        return [
            SourceRecord(
                id=r["id"],
                name=r["name"],
                category=r["category"],
                kind=r["kind"],
                url=r["url"],
                max_items=r["max_items"],
                enabled=bool(r["enabled"]),
                last_fetched_at=r["last_fetched_at"],
                last_error=r["last_error"],
            )
            for r in rows
        ]

    async def add_source(
        self,
        *,
        name: str,
        category: str,
        kind: str,
        url: str,
        max_items: int = 15,
    ) -> int:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """
                INSERT INTO sources (name, category, kind, url, max_items, enabled, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (name.strip(), category.strip(), kind.strip(), url.strip(), max_items, utc_now_iso()),
            )
            await db.commit()
            assert cur.lastrowid is not None
            return cur.lastrowid

    async def toggle_source(self, source_id: int) -> bool | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            row = await (await db.execute("SELECT enabled FROM sources WHERE id = ?", (source_id,))).fetchone()
            if not row:
                return None
            new_state = 0 if row["enabled"] else 1
            await db.execute("UPDATE sources SET enabled = ? WHERE id = ?", (new_state, source_id))
            await db.commit()
            return bool(new_state)

    async def delete_source(self, source_id: int) -> bool:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute("DELETE FROM sources WHERE id = ?", (source_id,))
            await db.commit()
            return cur.rowcount > 0

    async def update_source_fetch_status(self, source_id: int, error: str | None) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                "UPDATE sources SET last_fetched_at = ?, last_error = ? WHERE id = ?",
                (utc_now_iso(), error, source_id),
            )
            await db.commit()

    async def upsert_raw_items(self, items: list[dict[str, Any]]) -> int:
        if not items:
            return 0
        now = utc_now_iso()
        inserted = 0
        async with aiosqlite.connect(self.path) as db:
            for item in items:
                cur = await db.execute(
                    """
                    INSERT OR IGNORE INTO raw_items
                        (source_id, category, source_name, canonical_url, url, original_title,
                         raw_summary, published_at, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item["source_id"],
                        item["category"],
                        item["source_name"],
                        item["canonical_url"],
                        item["url"],
                        item["original_title"],
                        item.get("raw_summary", ""),
                        item.get("published_at"),
                        now,
                    ),
                )
                if cur.rowcount:
                    inserted += 1
            await db.commit()
        return inserted

    async def get_recent_raw_items(self, since_iso: str) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(
                """
                SELECT id, source_id, category, source_name, canonical_url, url,
                       original_title, raw_summary, published_at, fetched_at
                FROM raw_items
                WHERE fetched_at >= ?
                ORDER BY COALESCE(published_at, fetched_at) DESC
                """,
                (since_iso,),
            )
        return [dict(r) for r in rows]

    async def create_digest(
        self,
        *,
        edition_date: str,
        title: str,
        tldr: list[str],
        model_used: str,
        language: str,
        total_raw_fetched: int,
        items: list[dict[str, Any]],
    ) -> int:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                """
                INSERT INTO digests
                    (edition_date, title, tldr_json, model_used, language,
                     total_raw_fetched, total_selected, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    edition_date,
                    title,
                    json.dumps(tldr, ensure_ascii=False),
                    model_used,
                    language,
                    total_raw_fetched,
                    len(items),
                    utc_now_iso(),
                ),
            )
            assert cur.lastrowid is not None
            digest_id = cur.lastrowid
            for it in items:
                await db.execute(
                    """
                    INSERT INTO digest_items
                        (digest_id, category, source_name, url, clean_title, original_title,
                         summary, why_it_matters, tags_json, score, slop_score, published_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        digest_id,
                        it["category"],
                        it["source_name"],
                        it["url"],
                        it["clean_title"],
                        it["original_title"],
                        it["summary"],
                        it.get("why_it_matters", ""),
                        json.dumps(it.get("tags", []), ensure_ascii=False),
                        int(it.get("score", 5)),
                        int(it.get("slop_score", 0)),
                        it.get("published_at"),
                    ),
                )
            await db.commit()
            return digest_id

    async def list_digests(self, limit: int = 30) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(
                """
                SELECT id, edition_date, title, model_used, language,
                       total_raw_fetched, total_selected, created_at
                FROM digests
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            )
        return [dict(r) for r in rows]

    async def get_digest(self, digest_id: int | None = None) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            if digest_id is None:
                row = await (await db.execute("SELECT * FROM digests ORDER BY id DESC LIMIT 1")).fetchone()
            else:
                row = await (await db.execute("SELECT * FROM digests WHERE id = ?", (digest_id,))).fetchone()
            if not row:
                return None
            digest = dict(row)
            digest["tldr"] = json.loads(digest.pop("tldr_json") or "[]")
            item_rows = await db.execute_fetchall(
                """
                SELECT * FROM digest_items
                WHERE digest_id = ?
                ORDER BY score DESC, id ASC
                """,
                (digest["id"],),
            )
            items: list[dict[str, Any]] = []
            for r in item_rows:
                d = dict(r)
                d["tags"] = json.loads(d.pop("tags_json") or "[]")
                items.append(d)
            digest["items"] = items
            return digest

    async def start_run(self, trigger: str) -> int:
        async with aiosqlite.connect(self.path) as db:
            cur = await db.execute(
                "INSERT INTO runs (status, trigger, started_at) VALUES ('running', ?, ?)",
                (trigger, utc_now_iso()),
            )
            await db.commit()
            assert cur.lastrowid is not None
            return cur.lastrowid

    async def finish_run(
        self,
        run_id: int,
        *,
        status: str,
        digest_id: int | None = None,
        stats: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                UPDATE runs
                SET status = ?, finished_at = ?, digest_id = ?, stats_json = ?, error = ?
                WHERE id = ?
                """,
                (
                    status,
                    utc_now_iso(),
                    digest_id,
                    json.dumps(stats or {}, ensure_ascii=False),
                    error,
                    run_id,
                ),
            )
            await db.commit()

    async def list_runs(self, limit: int = 15) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall(
                "SELECT * FROM runs ORDER BY id DESC LIMIT ?",
                (limit,),
            )
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["stats"] = json.loads(d.pop("stats_json") or "{}")
            out.append(d)
        return out

    async def save_market_snapshots(self, snapshots: list[dict[str, Any]]) -> int:
        if not snapshots:
            return 0
        async with aiosqlite.connect(self.path) as db:
            for snap in snapshots:
                await db.execute(
                    """
                    INSERT INTO market_snapshots
                        (symbol, label, category, unit, decimals, is_currency, usd_to_eur,
                         price, change_1d_pct, change_30d_pct, dates_json, closes_json,
                         series_json, fetched_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol) DO UPDATE SET
                        label = excluded.label,
                        category = excluded.category,
                        unit = excluded.unit,
                        decimals = excluded.decimals,
                        is_currency = excluded.is_currency,
                        usd_to_eur = excluded.usd_to_eur,
                        price = excluded.price,
                        change_1d_pct = excluded.change_1d_pct,
                        change_30d_pct = excluded.change_30d_pct,
                        dates_json = excluded.dates_json,
                        closes_json = excluded.closes_json,
                        series_json = excluded.series_json,
                        fetched_at = excluded.fetched_at
                    """,
                    (
                        snap["symbol"],
                        snap["label"],
                        snap.get("category", ""),
                        snap["unit"],
                        int(snap.get("decimals", 2)),
                        int(bool(snap.get("is_currency", True))),
                        float(snap.get("usd_to_eur", 0.92)),
                        float(snap["price"]),
                        float(snap.get("change_1d_pct", 0.0)),
                        float(snap.get("change_30d_pct", 0.0)),
                        json.dumps(snap.get("dates", [])),
                        json.dumps(snap.get("closes", [])),
                        json.dumps(snap.get("series", {})),
                        snap.get("fetched_at") or utc_now_iso(),
                    ),
                )
            await db.commit()
        return len(snapshots)

    async def list_market_snapshots(self, symbol_order: list[str] | None = None) -> list[dict[str, Any]]:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            rows = await db.execute_fetchall("SELECT * FROM market_snapshots")
        items: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["is_currency"] = bool(d.get("is_currency", 1))
            d["dates"] = json.loads(d.pop("dates_json") or "[]")
            d["closes"] = json.loads(d.pop("closes_json") or "[]")
            series = json.loads(d.pop("series_json") or "{}")
            if not series and d["closes"]:
                series = {
                    "1m": {
                        "labels": d["dates"],
                        "closes": d["closes"],
                        "change_pct": d.get("change_30d_pct", 0.0),
                    }
                }
            d["series"] = series
            items.append(d)
        if symbol_order:
            order_map = {sym: idx for idx, sym in enumerate(symbol_order)}
            items.sort(key=lambda x: order_map.get(x["symbol"], 999))
        return items

    async def save_sp500_heatmap(self, payload: dict[str, Any]) -> None:
        if not payload or not payload.get("items"):
            return
        fetched_at = payload.get("fetched_at") or utc_now_iso()
        async with aiosqlite.connect(self.path) as db:
            await db.execute(
                """
                INSERT INTO sp500_heatmap (id, payload_json, fetched_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    fetched_at = excluded.fetched_at
                """,
                (json.dumps(payload, ensure_ascii=False), fetched_at),
            )
            await db.commit()

    async def get_sp500_heatmap(self) -> dict[str, Any] | None:
        async with aiosqlite.connect(self.path) as db:
            db.row_factory = aiosqlite.Row
            row = await (
                await db.execute("SELECT payload_json, fetched_at FROM sp500_heatmap WHERE id = 1")
            ).fetchone()
        if not row:
            return None
        data = json.loads(row["payload_json"] or "{}")
        if not data.get("items"):
            return None
        data.setdefault("fetched_at", row["fetched_at"])
        return data
