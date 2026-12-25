from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import uvicorn
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from fastapi import BackgroundTasks, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from slop_news.config import CategoryConfig, Settings, load_sources_manifest
from slop_news.db import Database
from slop_news.markets import DEFAULT_ASSETS, fetch_market_snapshots, fetch_sp500_heatmap
from slop_news.pipeline import BriefingPipeline

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).parent / "templates"


RETIRED_DEFAULT_URLS = {
    "https://www.tagesschau.de/wirtschaft/index~rss2.xml",
    "https://www.faz.net/rss/aktuell/finanzen/",
    "https://www.finanzen.net/rss/news",
    "https://www.heise.de/rss/heise-atom.xml",
    "https://rss.golem.de/rss.php?feed=RSS2.0",
    "https://techcrunch.com/category/artificial-intelligence/feed/",
    "https://www.btc-echo.de/feed/",
    "https://news.google.com/rss/search?q=Hetzner&hl=en&gl=US&ceid=US:en",
}


def create_app(
    settings: Settings | None = None,
    *,
    enable_scheduler: bool | None = None,
) -> FastAPI:
    cfg = settings or Settings()
    manifest = load_sources_manifest(cfg.sources_file)
    db = Database(cfg.database_path)
    pipeline = BriefingPipeline(settings=cfg, db=db, categories=manifest.categories)
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    should_schedule = cfg.schedule_enabled if enable_scheduler is None else enable_scheduler
    scheduler: AsyncIOScheduler | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        nonlocal scheduler
        await db.init()
        seeded = await db.seed_sources(
            manifest.sources,
            valid_categories=set(manifest.categories.keys()),
            prune_urls=RETIRED_DEFAULT_URLS,
        )
        logger.info("Database ready at %s (seeded %d new sources)", cfg.database_path, seeded)

        if should_schedule:
            try:
                hour_str, minute_str = cfg.schedule_time.split(":", 1)
                scheduler = AsyncIOScheduler(timezone=ZoneInfo(cfg.timezone))
                scheduler.add_job(
                    pipeline.run,
                    CronTrigger(hour=int(hour_str), minute=int(minute_str)),
                    kwargs={"trigger": "schedule"},
                    id="daily_briefing",
                    replace_existing=True,
                )
                scheduler.start()
                logger.info("Scheduled daily briefing at %s (%s)", cfg.schedule_time, cfg.timezone)
            except (ValueError, KeyError) as exc:
                logger.warning("Failed to configure scheduler (%s); manual runs still work", exc)

        yield

        if scheduler and scheduler.running:
            scheduler.shutdown(wait=False)

    app = FastAPI(title="Slop News", version="0.1.0", lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.pipeline = pipeline
    app.state.categories = manifest.categories

    gate_cookie_name = "slop_gate"
    gate_bypass_prefixes = (
        "/api/health",
        "/unlock",
        "/admin",
        "/sources",
        "/runs",
        "/run",
        "/markets/refresh",
        "/api/run",
        "/api/runs",
        "/api/sources",
        "/api/markets/refresh",
    )

    def _expected_gate_token() -> str:
        return hmac.new(
            cfg.site_passcode.encode("utf-8"),
            b"slop-news-reader-gate-v1",
            hashlib.sha256,
        ).hexdigest()

    @app.middleware("http")
    async def passcode_gate_middleware(request: Request, call_next):
        if not cfg.site_passcode.strip():
            return await call_next(request)
        path = request.url.path
        if any(path == p or path.startswith(p + "/") for p in gate_bypass_prefixes):
            return await call_next(request)
        cookie_val = request.cookies.get(gate_cookie_name, "")
        if hmac.compare_digest(cookie_val, _expected_gate_token()):
            return await call_next(request)
        if path.startswith("/api/"):
            return JSONResponse({"detail": "Passcode required"}, status_code=401)
        next_target = path + (f"?{request.url.query}" if request.url.query else "")
        return RedirectResponse(url=f"/unlock?next={next_target}", status_code=303)

    @app.get("/unlock", response_class=HTMLResponse)
    async def unlock_page(
        request: Request,
        next: str = Query(default="/"),
        error: int = Query(default=0),
    ) -> HTMLResponse:
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        return templates.TemplateResponse(
            request=request,
            name="unlock.html",
            context={"next_url": safe_next, "error": bool(error)},
        )

    @app.post("/unlock")
    async def unlock_submit(
        request: Request,
        passcode: str = Form(...),
        next: str = Form("/"),
    ) -> RedirectResponse:
        safe_next = next if next.startswith("/") and not next.startswith("//") else "/"
        if not cfg.site_passcode.strip() or hmac.compare_digest(passcode.strip(), cfg.site_passcode.strip()):
            resp = RedirectResponse(url=safe_next, status_code=303)
            is_https = (
                request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto", "").lower() == "https"
            )
            resp.set_cookie(
                key=gate_cookie_name,
                value=_expected_gate_token(),
                max_age=60 * 60 * 24 * 30,
                httponly=True,
                samesite="lax",
                secure=is_https,
            )
            return resp
        return RedirectResponse(url=f"/unlock?error=1&next={safe_next}", status_code=303)

    def _category_order() -> list[CategoryConfig]:
        return list(manifest.categories.values())

    # ---------------- Web UI ----------------

    async def _render_briefing(
        request: Request,
        *,
        digest_id: int | None,
        category: str,
        is_admin: bool,
    ) -> HTMLResponse:
        digests = await db.list_digests(limit=30)
        digest = await db.get_digest(digest_id)
        markets = await db.list_market_snapshots([a.symbol for a in DEFAULT_ASSETS])
        sp500_heatmap = await db.get_sp500_heatmap()
        categories = _category_order()

        grouped_items: dict[str, list[dict[str, Any]]] = {}
        category_counts: dict[str, int] = {}
        if digest:
            for item in digest["items"]:
                cat = item["category"]
                category_counts[cat] = category_counts.get(cat, 0) + 1
                grouped_items.setdefault(cat, []).append(item)

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "active_nav": "briefing",
                "is_admin": is_admin,
                "base_path": "/admin" if is_admin else "/",
                "digest": digest,
                "digests": digests,
                "markets": markets,
                "sp500_heatmap": sp500_heatmap,
                "categories": categories,
                "categories_map": manifest.categories,
                "selected_category": category,
                "grouped_items": grouped_items,
                "category_counts": category_counts,
                "is_running": pipeline.is_running,
                "llm_configured": cfg.llm_configured,
                "schedule_info": f"{cfg.schedule_time} ({cfg.timezone})" if cfg.schedule_enabled else "Manual only",
            },
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(
        request: Request,
        digest_id: int | None = Query(default=None),
        category: str = Query(default="all"),
    ) -> HTMLResponse:
        return await _render_briefing(request, digest_id=digest_id, category=category, is_admin=False)

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_index(
        request: Request,
        digest_id: int | None = Query(default=None),
        category: str = Query(default="all"),
    ) -> HTMLResponse:
        return await _render_briefing(request, digest_id=digest_id, category=category, is_admin=True)

    @app.post("/markets/refresh")
    async def refresh_markets_web() -> RedirectResponse:
        snaps, heatmap = await asyncio.gather(
            fetch_market_snapshots(),
            fetch_sp500_heatmap(),
        )
        await db.save_market_snapshots(snaps)
        await db.save_sp500_heatmap(heatmap)
        return RedirectResponse(url="/admin", status_code=303)

    @app.get("/sources", response_class=HTMLResponse)
    async def sources_page(request: Request) -> HTMLResponse:
        sources = await db.list_sources(enabled_only=False)
        return templates.TemplateResponse(
            request=request,
            name="sources.html",
            context={
                "active_nav": "sources",
                "is_admin": True,
                "sources": sources,
                "categories": _category_order(),
                "categories_map": manifest.categories,
                "is_running": pipeline.is_running,
            },
        )

    @app.post("/sources/add")
    async def add_source_form(
        name: str = Form(...),
        category: str = Form(...),
        kind: str = Form("rss"),
        url: str = Form(...),
        max_items: int = Form(15),
    ) -> RedirectResponse:
        if kind not in {"rss", "hn_top", "hn_search"}:
            raise HTTPException(status_code=400, detail="Invalid source kind")
        try:
            await db.add_source(
                name=name,
                category=category,
                kind=kind,
                url=url,
                max_items=max(1, min(max_items, 50)),
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not add source: {exc}") from exc
        return RedirectResponse(url="/sources", status_code=303)

    @app.post("/sources/{source_id}/toggle")
    async def toggle_source_form(source_id: int) -> RedirectResponse:
        state = await db.toggle_source(source_id)
        if state is None:
            raise HTTPException(status_code=404, detail="Source not found")
        return RedirectResponse(url="/sources", status_code=303)

    @app.post("/sources/{source_id}/delete")
    async def delete_source_form(source_id: int) -> RedirectResponse:
        ok = await db.delete_source(source_id)
        if not ok:
            raise HTTPException(status_code=404, detail="Source not found")
        return RedirectResponse(url="/sources", status_code=303)

    @app.get("/runs", response_class=HTMLResponse)
    async def runs_page(request: Request) -> HTMLResponse:
        runs = await db.list_runs(limit=25)
        return templates.TemplateResponse(
            request=request,
            name="runs.html",
            context={
                "active_nav": "runs",
                "is_admin": True,
                "runs": runs,
                "is_running": pipeline.is_running,
                "llm_configured": cfg.llm_configured,
                "llm_model": cfg.llm_model,
                "schedule_info": f"{cfg.schedule_time} ({cfg.timezone})" if cfg.schedule_enabled else "Manual only",
            },
        )

    @app.post("/run")
    async def trigger_run_web(background_tasks: BackgroundTasks) -> RedirectResponse:
        if not pipeline.is_running:
            background_tasks.add_task(pipeline.run, "manual")
        return RedirectResponse(url="/runs", status_code=303)

    # ---------------- JSON API ----------------

    @app.get("/api/health")
    async def api_health() -> dict[str, Any]:
        sources = await db.list_sources(enabled_only=True)
        return {
            "status": "ok",
            "llm_configured": cfg.llm_configured,
            "model": cfg.llm_model,
            "enabled_sources": len(sources),
            "is_running": pipeline.is_running,
        }

    @app.get("/api/digests")
    async def api_list_digests() -> list[dict[str, Any]]:
        return await db.list_digests(limit=30)

    @app.get("/api/digests/latest")
    async def api_latest_digest() -> dict[str, Any]:
        digest = await db.get_digest(None)
        if not digest:
            raise HTTPException(status_code=404, detail="No digests generated yet")
        return digest

    @app.get("/api/digests/{digest_id}")
    async def api_get_digest(digest_id: int) -> dict[str, Any]:
        digest = await db.get_digest(digest_id)
        if not digest:
            raise HTTPException(status_code=404, detail="Digest not found")
        return digest

    @app.get("/api/sources")
    async def api_list_sources() -> list[dict[str, Any]]:
        sources = await db.list_sources(enabled_only=False)
        return [s.__dict__ for s in sources]

    @app.post("/api/run")
    async def api_trigger_run(wait: bool = Query(default=False)) -> JSONResponse:
        if pipeline.is_running:
            return JSONResponse({"status": "already_running"}, status_code=202)
        if wait:
            result = await pipeline.run(trigger="api")
            return JSONResponse(result, status_code=200)
        asyncio.create_task(pipeline.run(trigger="api"))
        return JSONResponse({"status": "started"}, status_code=202)

    @app.get("/api/runs")
    async def api_list_runs() -> list[dict[str, Any]]:
        return await db.list_runs(limit=25)

    @app.get("/api/markets")
    async def api_markets() -> list[dict[str, Any]]:
        return await db.list_market_snapshots([a.symbol for a in DEFAULT_ASSETS])

    @app.get("/api/markets/sp500")
    async def api_markets_sp500() -> dict[str, Any]:
        heatmap = await db.get_sp500_heatmap()
        return heatmap or {"fetched_at": None, "count": 0, "items": []}

    @app.post("/api/markets/refresh")
    async def api_refresh_markets() -> dict[str, Any]:
        snaps, heatmap = await asyncio.gather(
            fetch_market_snapshots(),
            fetch_sp500_heatmap(),
        )
        await db.save_market_snapshots(snaps)
        await db.save_sp500_heatmap(heatmap)
        return {
            "markets": await db.list_market_snapshots([a.symbol for a in DEFAULT_ASSETS]),
            "sp500_count": len(heatmap.get("items", [])),
        }

    return app


app = create_app()


def run() -> None:
    cfg = Settings()
    uvicorn.run(
        "slop_news.main:app",
        host=cfg.app_host,
        port=cfg.app_port,
        reload=False,
    )


if __name__ == "__main__":
    run()
