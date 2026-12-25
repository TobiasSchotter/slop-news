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

TIMEFRAME_ORDER = ("1h", "1d", "1w", "1m", "3m", "1y", "5y")


@dataclass(frozen=True)
class MarketAsset:
    symbol: str
    label: str
    unit: str
    decimals: int = 2
    is_currency: bool = True
    category: str = ""


# Sorted in requested order: ETF/Index -> Stock -> Bitcoin -> Gold
DEFAULT_ASSETS: list[MarketAsset] = [
    MarketAsset(
        symbol="^GSPC",
        label="S&P 500",
        unit="pts",
        decimals=2,
        is_currency=False,
        category="ETF / Index",
    ),
    MarketAsset(
        symbol="GOOGL",
        label="Alphabet (GOOGL)",
        unit="USD",
        decimals=2,
        is_currency=True,
        category="Stock",
    ),
    MarketAsset(
        symbol="BTC-USD",
        label="Bitcoin",
        unit="USD",
        decimals=0,
        is_currency=True,
        category="Bitcoin",
    ),
    MarketAsset(
        symbol="GC=F",
        label="Gold",
        unit="USD/oz",
        decimals=2,
        is_currency=True,
        category="Gold",
    ),
]


@dataclass(frozen=True)
class SP500Constituent:
    symbol: str
    name: str
    sector: str
    weight: float  # Approximate market cap ($B) for proportional treemap sizing


# Top ~110 S&P 500 companies across all 11 GICS sectors (~80% of total index cap)
SP500_CONSTITUENTS: list[SP500Constituent] = [
    # Technology
    SP500Constituent("AAPL", "Apple", "Technology", 3500),
    SP500Constituent("MSFT", "Microsoft", "Technology", 3150),
    SP500Constituent("NVDA", "NVIDIA", "Technology", 3300),
    SP500Constituent("AVGO", "Broadcom", "Technology", 900),
    SP500Constituent("ORCL", "Oracle", "Technology", 460),
    SP500Constituent("CRM", "Salesforce", "Technology", 300),
    SP500Constituent("AMD", "AMD", "Technology", 220),
    SP500Constituent("CSCO", "Cisco", "Technology", 235),
    SP500Constituent("ACN", "Accenture", "Technology", 220),
    SP500Constituent("IBM", "IBM", "Technology", 215),
    SP500Constituent("ADBE", "Adobe", "Technology", 200),
    SP500Constituent("NOW", "ServiceNow", "Technology", 210),
    SP500Constituent("INTU", "Intuit", "Technology", 185),
    SP500Constituent("TXN", "Texas Instruments", "Technology", 175),
    SP500Constituent("QCOM", "Qualcomm", "Technology", 175),
    SP500Constituent("AMAT", "Applied Materials", "Technology", 145),
    SP500Constituent("PLTR", "Palantir", "Technology", 180),
    SP500Constituent("INTC", "Intel", "Technology", 100),
    # Communication Services
    SP500Constituent("GOOGL", "Alphabet", "Communication Services", 2300),
    SP500Constituent("META", "Meta Platforms", "Communication Services", 1550),
    SP500Constituent("NFLX", "Netflix", "Communication Services", 380),
    SP500Constituent("TMUS", "T-Mobile US", "Communication Services", 260),
    SP500Constituent("DIS", "Walt Disney", "Communication Services", 200),
    SP500Constituent("VZ", "Verizon", "Communication Services", 175),
    SP500Constituent("T", "AT&T", "Communication Services", 165),
    SP500Constituent("CMCSA", "Comcast", "Communication Services", 150),
    # Consumer Cyclical
    SP500Constituent("AMZN", "Amazon", "Consumer Cyclical", 2350),
    SP500Constituent("TSLA", "Tesla", "Consumer Cyclical", 1150),
    SP500Constituent("HD", "Home Depot", "Consumer Cyclical", 400),
    SP500Constituent("MCD", "McDonald's", "Consumer Cyclical", 215),
    SP500Constituent("BKNG", "Booking Holdings", "Consumer Cyclical", 165),
    SP500Constituent("LOW", "Lowe's", "Consumer Cyclical", 150),
    SP500Constituent("TJX", "TJX Companies", "Consumer Cyclical", 140),
    SP500Constituent("NKE", "Nike", "Consumer Cyclical", 115),
    SP500Constituent("SBUX", "Starbucks", "Consumer Cyclical", 105),
    SP500Constituent("GM", "General Motors", "Consumer Cyclical", 60),
    # Consumer Defensive
    SP500Constituent("WMT", "Walmart", "Consumer Defensive", 740),
    SP500Constituent("COST", "Costco", "Consumer Defensive", 420),
    SP500Constituent("PG", "Procter & Gamble", "Consumer Defensive", 395),
    SP500Constituent("KO", "Coca-Cola", "Consumer Defensive", 270),
    SP500Constituent("PEP", "PepsiCo", "Consumer Defensive", 210),
    SP500Constituent("PM", "Philip Morris", "Consumer Defensive", 200),
    SP500Constituent("MO", "Altria", "Consumer Defensive", 90),
    SP500Constituent("MDLZ", "Mondelez", "Consumer Defensive", 85),
    SP500Constituent("CL", "Colgate-Palmolive", "Consumer Defensive", 75),
    # Financial
    SP500Constituent("BRK-B", "Berkshire Hathaway", "Financial", 1000),
    SP500Constituent("JPM", "JPMorgan Chase", "Financial", 690),
    SP500Constituent("V", "Visa", "Financial", 620),
    SP500Constituent("MA", "Mastercard", "Financial", 480),
    SP500Constituent("BAC", "Bank of America", "Financial", 350),
    SP500Constituent("WFC", "Wells Fargo", "Financial", 240),
    SP500Constituent("GS", "Goldman Sachs", "Financial", 190),
    SP500Constituent("MS", "Morgan Stanley", "Financial", 205),
    SP500Constituent("AXP", "American Express", "Financial", 210),
    SP500Constituent("SPGI", "S&P Global", "Financial", 160),
    SP500Constituent("BLK", "BlackRock", "Financial", 155),
    SP500Constituent("C", "Citigroup", "Financial", 135),
    SP500Constituent("SCHW", "Charles Schwab", "Financial", 140),
    SP500Constituent("CB", "Chubb", "Financial", 115),
    # Healthcare
    SP500Constituent("LLY", "Eli Lilly", "Healthcare", 760),
    SP500Constituent("UNH", "UnitedHealth", "Healthcare", 480),
    SP500Constituent("JNJ", "Johnson & Johnson", "Healthcare", 360),
    SP500Constituent("ABBV", "AbbVie", "Healthcare", 320),
    SP500Constituent("MRK", "Merck", "Healthcare", 255),
    SP500Constituent("ABT", "Abbott Labs", "Healthcare", 205),
    SP500Constituent("TMO", "Thermo Fisher", "Healthcare", 205),
    SP500Constituent("ISRG", "Intuitive Surgical", "Healthcare", 190),
    SP500Constituent("DHR", "Danaher", "Healthcare", 170),
    SP500Constituent("AMGN", "Amgen", "Healthcare", 155),
    SP500Constituent("PFE", "Pfizer", "Healthcare", 150),
    SP500Constituent("SYK", "Stryker", "Healthcare", 145),
    SP500Constituent("BSX", "Boston Scientific", "Healthcare", 140),
    SP500Constituent("GILD", "Gilead Sciences", "Healthcare", 120),
    SP500Constituent("BMY", "Bristol-Myers Squibb", "Healthcare", 115),
    SP500Constituent("CVS", "CVS Health", "Healthcare", 75),
    # Industrials
    SP500Constituent("GE", "GE Aerospace", "Industrials", 200),
    SP500Constituent("CAT", "Caterpillar", "Industrials", 185),
    SP500Constituent("RTX", "RTX Corp", "Industrials", 160),
    SP500Constituent("UNP", "Union Pacific", "Industrials", 145),
    SP500Constituent("HON", "Honeywell", "Industrials", 145),
    SP500Constituent("ETN", "Eaton", "Industrials", 135),
    SP500Constituent("BA", "Boeing", "Industrials", 130),
    SP500Constituent("DE", "Deere & Co", "Industrials", 125),
    SP500Constituent("LMT", "Lockheed Martin", "Industrials", 120),
    SP500Constituent("ADP", "ADP", "Industrials", 120),
    SP500Constituent("UPS", "UPS", "Industrials", 110),
    SP500Constituent("WM", "Waste Management", "Industrials", 88),
    # Energy
    SP500Constituent("XOM", "Exxon Mobil", "Energy", 500),
    SP500Constituent("CVX", "Chevron", "Energy", 280),
    SP500Constituent("COP", "ConocoPhillips", "Energy", 135),
    SP500Constituent("EOG", "EOG Resources", "Energy", 72),
    SP500Constituent("SLB", "Schlumberger", "Energy", 60),
    SP500Constituent("MPC", "Marathon Petroleum", "Energy", 52),
    SP500Constituent("PSX", "Phillips 66", "Energy", 52),
    # Utilities
    SP500Constituent("NEE", "NextEra Energy", "Utilities", 150),
    SP500Constituent("SO", "Southern Co", "Utilities", 95),
    SP500Constituent("DUK", "Duke Energy", "Utilities", 88),
    SP500Constituent("CEG", "Constellation Energy", "Utilities", 80),
    SP500Constituent("SRE", "Sempra", "Utilities", 55),
    SP500Constituent("AEP", "American Electric", "Utilities", 52),
    # Real Estate
    SP500Constituent("PLD", "Prologis", "Real Estate", 105),
    SP500Constituent("AMT", "American Tower", "Real Estate", 95),
    SP500Constituent("EQIX", "Equinix", "Real Estate", 90),
    SP500Constituent("WELL", "Welltower", "Real Estate", 85),
    SP500Constituent("SPG", "Simon Property", "Real Estate", 60),
    SP500Constituent("DLR", "Digital Realty", "Real Estate", 58),
    # Basic Materials
    SP500Constituent("LIN", "Linde", "Basic Materials", 215),
    SP500Constituent("SHW", "Sherwin-Williams", "Basic Materials", 90),
    SP500Constituent("ECL", "Ecolab", "Basic Materials", 70),
    SP500Constituent("APD", "Air Products", "Basic Materials", 68),
    SP500Constituent("FCX", "Freeport-McMoRan", "Basic Materials", 62),
    SP500Constituent("NEM", "Newmont", "Basic Materials", 52),
]


def _extract_points(
    payload: dict[str, Any],
    *,
    decimals: int = 2,
) -> tuple[dict[str, Any], list[tuple[int, float]]]:
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        return {}, []
    item = result[0]
    meta = item.get("meta") or {}
    timestamps = item.get("timestamp") or []
    quote_list = (item.get("indicators") or {}).get("quote") or [{}]
    raw_closes = quote_list[0].get("close") or []

    points: list[tuple[int, float]] = []
    for ts, close in zip(timestamps, raw_closes, strict=False):
        if close is None:
            continue
        points.append((int(ts), round(float(close), decimals)))
    return meta, points


def _pct_change(start: float | None, end: float | None) -> float:
    if not start or end is None:
        return 0.0
    return round(((end - start) / start) * 100.0, 2)


def _build_series_entry(
    points: list[tuple[int, float]],
    *,
    fmt: str,
    end_price: float | None = None,
    base_price: float | None = None,
) -> dict[str, Any]:
    if not points:
        return {"labels": [], "closes": [], "change_pct": 0.0}
    labels = [datetime.fromtimestamp(ts, tz=UTC).strftime(fmt) for ts, _ in points]
    closes = [val for _, val in points]
    start = base_price if (base_price is not None and base_price > 0) else closes[0]
    end = end_price if end_price is not None else closes[-1]
    return {
        "labels": labels,
        "closes": closes,
        "change_pct": _pct_change(start, end),
    }


def parse_yahoo_chart(
    asset: MarketAsset,
    payload: dict[str, Any],
    *,
    usd_to_eur: float = 0.92,
) -> dict[str, Any]:
    """Parse a single Yahoo Finance 1mo/1d chart payload (kept for compatibility & tests)."""
    meta, points = _extract_points(payload, decimals=asset.decimals)
    if not meta and not points:
        raise ValueError(f"Empty chart payload for {asset.symbol}")

    dates = [datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d") for ts, _ in points]
    closes = [val for _, val in points]

    price = meta.get("regularMarketPrice")
    if price is None:
        if not closes:
            raise ValueError(f"No price data for {asset.symbol}")
        price = closes[-1]
    price = round(float(price), asset.decimals)

    change_1d_pct = _pct_change(closes[-2], price) if len(closes) >= 2 else 0.0
    change_30d_pct = _pct_change(closes[0], price) if len(closes) >= 2 else 0.0

    return {
        "symbol": asset.symbol,
        "label": asset.label,
        "category": asset.category,
        "unit": asset.unit,
        "decimals": asset.decimals,
        "is_currency": asset.is_currency,
        "usd_to_eur": round(float(usd_to_eur), 6),
        "price": price,
        "change_1d_pct": change_1d_pct,
        "change_30d_pct": change_30d_pct,
        "dates": dates,
        "closes": closes,
        "series": {
            "1m": {"labels": dates, "closes": closes, "change_pct": change_30d_pct},
        },
        "fetched_at": datetime.now(UTC).isoformat(),
    }


def build_multi_timeframe_snapshot(
    asset: MarketAsset,
    *,
    payload_1d: dict[str, Any] | None = None,
    payload_5d: dict[str, Any] | None = None,
    payload_1y: dict[str, Any] | None = None,
    payload_5y: dict[str, Any] | None = None,
    usd_to_eur: float = 0.92,
) -> dict[str, Any]:
    """Combine intraday, weekly, 1-year, and 5-year Yahoo chart payloads into one snapshot."""
    meta_1d, pts_1d = _extract_points(payload_1d or {}, decimals=asset.decimals)
    meta_5d, pts_5d = _extract_points(payload_5d or {}, decimals=asset.decimals)
    meta_1y, pts_1y = _extract_points(payload_1y or {}, decimals=asset.decimals)
    meta_5y, pts_5y = _extract_points(payload_5y or {}, decimals=asset.decimals)

    meta = meta_1d or meta_1y or meta_5d or meta_5y
    price = meta.get("regularMarketPrice")
    if price is None:
        for pts in (pts_1d, pts_5d, pts_1y, pts_5y):
            if pts:
                price = pts[-1][1]
                break
    if price is None:
        raise ValueError(f"No price data for {asset.symbol}")
    price = round(float(price), asset.decimals)

    prev_close = meta_1d.get("chartPreviousClose") or meta_1d.get("previousClose")
    if prev_close is None and len(pts_1y) >= 2:
        prev_close = pts_1y[-2][1]

    series: dict[str, dict[str, Any]] = {}

    # 1H: last 60 minutes from the latest intraday point (fallback: last 13 points)
    if pts_1d:
        cutoff_1h = pts_1d[-1][0] - 3600
        pts_1h = [p for p in pts_1d if p[0] >= cutoff_1h]
        if len(pts_1h) < 2:
            pts_1h = pts_1d[-13:]
        series["1h"] = _build_series_entry(pts_1h, fmt="%H:%M", end_price=price)
        series["1d"] = _build_series_entry(
            pts_1d,
            fmt="%H:%M",
            end_price=price,
            base_price=float(prev_close) if prev_close else None,
        )

    # 1W: 5-day 30m intraday series
    if pts_5d:
        series["1w"] = _build_series_entry(pts_5d, fmt="%b %d %H:%M", end_price=price)

    # 1M, 3M, 1Y from 1y daily series
    if pts_1y:
        last_ts = pts_1y[-1][0]
        pts_1m = [p for p in pts_1y if p[0] >= last_ts - 31 * 86400]
        if len(pts_1m) < 2:
            pts_1m = pts_1y[-22:]
        pts_3m = [p for p in pts_1y if p[0] >= last_ts - 92 * 86400]
        if len(pts_3m) < 2:
            pts_3m = pts_1y[-65:]

        series["1m"] = _build_series_entry(pts_1m, fmt="%Y-%m-%d", end_price=price)
        series["3m"] = _build_series_entry(pts_3m, fmt="%Y-%m-%d", end_price=price)
        series["1y"] = _build_series_entry(pts_1y, fmt="%Y-%m-%d", end_price=price)

    # 5Y from 5y weekly series
    if pts_5y:
        series["5y"] = _build_series_entry(pts_5y, fmt="%Y-%m-%d", end_price=price)

    one_d = series.get("1d") or {}
    one_m = series.get("1m") or {}
    change_1d_pct = (
        one_d["change_pct"]
        if "change_pct" in one_d
        else (_pct_change(pts_1y[-2][1], price) if len(pts_1y) >= 2 else 0.0)
    )
    change_30d_pct = one_m.get("change_pct", 0.0)

    return {
        "symbol": asset.symbol,
        "label": asset.label,
        "category": asset.category,
        "unit": asset.unit,
        "decimals": asset.decimals,
        "is_currency": asset.is_currency,
        "usd_to_eur": round(float(usd_to_eur), 6),
        "price": price,
        "change_1d_pct": change_1d_pct,
        "change_30d_pct": change_30d_pct,
        "dates": one_m.get("labels", []),
        "closes": one_m.get("closes", []),
        "series": series,
        "fetched_at": datetime.now(UTC).isoformat(),
    }


async def _fetch_usd_to_eur(client: httpx.AsyncClient) -> float:
    try:
        resp = await client.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/EUR=X?range=5d&interval=1d"
        )
        resp.raise_for_status()
        meta = ((resp.json().get("chart") or {}).get("result") or [{}])[0].get("meta") or {}
        rate = meta.get("regularMarketPrice")
        if rate and float(rate) > 0:
            return float(rate)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        logger.warning("FX rate fetch failed (EUR=X): %s", exc)
    return 0.92


async def _get_chart_json(
    client: httpx.AsyncClient,
    symbol: str,
    rng: str,
    interval: str,
) -> dict[str, Any] | None:
    encoded = quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range={rng}&interval={interval}"
    try:
        resp = await client.get(url)
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Chart fetch failed for %s (%s/%s): %s", symbol, rng, interval, exc)
        return None


async def fetch_market_snapshots(
    assets: list[MarketAsset] | None = None,
    *,
    timeout_seconds: float = 12.0,
) -> list[dict[str, Any]]:
    targets = assets or DEFAULT_ASSETS

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:
        usd_to_eur = await _fetch_usd_to_eur(client)

        async def _fetch_one(asset: MarketAsset) -> dict[str, Any] | None:
            p1d, p5d, p1y, p5y = await asyncio.gather(
                _get_chart_json(client, asset.symbol, "1d", "5m"),
                _get_chart_json(client, asset.symbol, "5d", "30m"),
                _get_chart_json(client, asset.symbol, "1y", "1d"),
                _get_chart_json(client, asset.symbol, "5y", "1wk"),
            )
            try:
                return build_multi_timeframe_snapshot(
                    asset,
                    payload_1d=p1d,
                    payload_5d=p5d,
                    payload_1y=p1y,
                    payload_5y=p5y,
                    usd_to_eur=usd_to_eur,
                )
            except ValueError as exc:
                logger.warning("Market snapshot build failed for %s: %s", asset.symbol, exc)
                return None

        results = await asyncio.gather(*(_fetch_one(a) for a in targets))

    return [r for r in results if r is not None]


def parse_sp500_constituent_chart(
    constituent: SP500Constituent,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    meta, points = _extract_points(payload, decimals=2)
    if not points:
        return None
    closes = [val for _, val in points]
    price = meta.get("regularMarketPrice")
    price = round(float(price), 2) if price is not None else closes[-1]

    # 1D change: prefer previous close from chart points (avoid double-counting today's close)
    prev_1d = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
    # 1W change: ~5 trading days back
    prev_1w = closes[-6] if len(closes) >= 6 else closes[0]
    # 1M change: first close in the 1mo range
    prev_1m = closes[0]

    return {
        "symbol": constituent.symbol,
        "name": constituent.name,
        "sector": constituent.sector,
        "weight": constituent.weight,
        "price": price,
        "change_1d": _pct_change(prev_1d, price),
        "change_1w": _pct_change(prev_1w, price),
        "change_1m": _pct_change(prev_1m, price),
    }


async def fetch_sp500_heatmap(
    constituents: list[SP500Constituent] | None = None,
    *,
    timeout_seconds: float = 12.0,
    concurrency: int = 15,
) -> dict[str, Any]:
    targets = constituents or SP500_CONSTITUENTS
    sem = asyncio.Semaphore(concurrency)

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout_seconds),
        follow_redirects=True,
        headers={"User-Agent": USER_AGENT},
    ) as client:

        async def _fetch_one(c: SP500Constituent) -> dict[str, Any] | None:
            async with sem:
                payload = await _get_chart_json(client, c.symbol, "1mo", "1d")
                if not payload:
                    return None
                return parse_sp500_constituent_chart(c, payload)

        results = await asyncio.gather(*(_fetch_one(c) for c in targets))

    items = [r for r in results if r is not None]
    return {
        "fetched_at": datetime.now(UTC).isoformat(),
        "count": len(items),
        "items": items,
    }
