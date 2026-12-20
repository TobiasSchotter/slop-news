from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

USER_AGENT = "Mozilla/5.0 (compatible; slop-news/0.1; +https://slopgranate.de)"


@dataclass(frozen=True)
class MarketAsset:
    symbol: str
    label: str
    unit: str
    decimals: int = 2


DEFAULT_ASSETS: list[MarketAsset] = [
    MarketAsset(symbol="GC=F", label="Gold", unit="USD/oz", decimals=2),
    MarketAsset(symbol="BTC-USD", label="Bitcoin", unit="USD", decimals=0),
    MarketAsset(symbol="^GSPC", label="S&P 500", unit="pts", decimals=2),
    MarketAsset(symbol="GOOGL", label="Alphabet (GOOGL)", unit="USD", decimals=2),
]


def parse_yahoo_chart(asset: MarketAsset, payload: dict[str, Any]) -> dict[str, Any]:
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        raise ValueError(f"Empty chart payload for {asset.symbol}")
    item = result[0]
    meta = item.get("meta") or {}
    timestamps = item.get("timestamp") or []
    quote_list = (item.get("indicators") or {}).get("quote") or [{}]
    raw_closes = quote_list[0].get("close") or []

    dates: list[str] = []
    closes: list[float] = []
    for ts, close in zip(timestamps, raw_closes, strict=False):
        if close is None:
            continue
        dt_str = datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
        dates.append(dt_str)
        closes.append(round(float(close), asset.decimals))

    price = meta.get("regularMarketPrice")
    if price is None:
        if not closes:
            raise ValueError(f"No price data for {asset.symbol}")
        price = closes[-1]
    price = round(float(price), asset.decimals)

    change_1d_pct = 0.0
    if len(closes) >= 2 and closes[-2]:
        change_1d_pct = round(((price - closes[-2]) / closes[-2]) * 100.0, 2)

    change_30d_pct = 0.0
    if len(closes) >= 2 and closes[0]:
        change_30d_pct = round(((price - closes[0]) / closes[0]) * 100.0, 2)

    return {
        "symbol": asset.symbol,
        "label": asset.label,
        "unit": asset.unit,
        "decimals": asset.decimals,
        "price": price,
        "change_1d_pct": change_1d_pct,
        "change_30d_pct": change_30d_pct,
        "dates": dates,
        "closes": closes,
        "fetched_at": datetime.now(UTC).isoformat(),
    }


async def fetch_market_snapshots(
    assets: list[MarketAsset] | None = None,
    *,
    timeout_seconds: float = 10.0,
) -> list[dict[str, Any]]:
    targets = assets or DEFAULT_ASSETS

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:

        async def _fetch_one(asset: MarketAsset) -> dict[str, Any] | None:
            encoded = quote(asset.symbol, safe="")
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=1mo&interval=1d"
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                return parse_yahoo_chart(asset, resp.json())
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                logger.warning("Market fetch failed for %s: %s", asset.symbol, exc)
                return None

        results = await asyncio.gather(*(_fetch_one(a) for a in targets))

    return [r for r in results if r is not None]
