
from contextlib import asynccontextmanager
import os
import warnings

# --- WARNING FILTERS (must register BEFORE any import that pulls in yfinance/pandas) -----
try:
    # Suppress yfinance-internal Pandas FutureWarning/DeprecationWarning floods.
    # yfinance still uses pd.Timestamp.utcnow() internally as of 2026; we can't
    # patch their code, but we can silence the noise so it doesn't drown the
    # operator console every poll tick.
    warnings.filterwarnings(
        'ignore',
        message=r'.*Timestamp\.utcnow.*deprecated.*',
        category=FutureWarning,
    )
    warnings.filterwarnings(
        'ignore',
        message=r'.*Timestamp\.utcnow.*',
    )
    warnings.filterwarnings(
        'ignore',
        message=r'.*utcnow\(\) is deprecated.*',
    )
    warnings.filterwarnings(
        'ignore',
        category=FutureWarning,
        module=r'yfinance.*',
    )
    warnings.filterwarnings(
        'ignore',
        category=DeprecationWarning,
        module=r'yfinance.*',
    )
    warnings.filterwarnings(
        'ignore',
        message=r'.*possibly delisted.*',
    )
    warnings.filterwarnings(
        'ignore',
        message=r'.*No data found.*',
    )
    # Belt-and-suspenders: silence anything mentioning "Timestamp" + "deprecated".
    warnings.filterwarnings(
        'ignore',
        message=r'.*deprecated.*Timestamp.*',
    )
except Exception:
    pass

from pathlib import Path
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from app.config import settings
from app.security import (
    AdminGuardMiddleware,
    announce_security_settings,
    cors_origins,
    unhandled_exception_handler,
)
from app.routes.health import router as health_router
from app.routes.search import router as search_router
from app.routes.results import router as results_router
from app.routes.status import router as status_router
from app.routes.detail import router as detail_router
from app.routes.active_scan import router as active_scan_router
from app.routes.guidebook import router as guidebook_router
from app.services import runtime

FRONTEND_DIR = Path(__file__).resolve().parent.parent / 'frontend'


# --- structured logging defaults ---------------------------------------------
import logging
import warnings
# Phase 26.24: hard guard against console floods. A single misplaced
# `datetime.utcnow()` deep in the options-chain hot path emitted a
# DeprecationWarning for every option row parsed (hundreds per CBOE
# symbol). On Windows, console writes block synchronously when the
# terminal buffer fills, which then chain-froze the snapshot loop AND
# every FastAPI handler trying to flush its response — subpages
# perpetually "Loading…", scanner appears to freeze 3 sweeps in. The
# root-cause utcnow() was replaced, but we also install a process-wide
# filter so any FUTURE deprecation / resource / pending-deprecation
# warning anywhere in the dependency tree can't ever produce that
# cascade again. Real warnings still go through Python's warning
# machinery (just not duplicated thousands of times to stdout).
warnings.filterwarnings('ignore', category=DeprecationWarning)
warnings.filterwarnings('ignore', category=PendingDeprecationWarning)
warnings.filterwarnings('ignore', category=ResourceWarning)

logging.getLogger('yfinance').setLevel(logging.CRITICAL)
logging.getLogger('peewee').setLevel(logging.ERROR)
# Phase 26.23: silence the per-request INFO chatter from httpx + httpcore.
# These libraries log every outbound HTTP call ("HTTP Request: GET ... 200 OK"
# / "... 403 Forbidden"), which on a busy CBOE polling loop produces hundreds
# of lines per minute. The provider-level call counters surfaced on
# /api/providers/status already capture the same telemetry in aggregate.
# Real connection errors still surface at WARNING.
logging.getLogger('httpx').setLevel(logging.WARNING)
logging.getLogger('httpcore').setLevel(logging.WARNING)
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(name)s %(message)s',
)


class ForceHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        # Phase 26.16 / Tier 2.5: do NOT clobber a Cache-Control header
        # the route already set. Routes that want browser-side caching
        # (e.g. /api/scan/snapshot with ETag + If-None-Match) need their
        # `private, must-revalidate` directive preserved; everything else
        # defaults to `no-store` so stale envelopes don't linger.
        if 'cache-control' not in {k.lower() for k in response.headers.keys()}:
            response.headers['Cache-Control'] = 'no-store'
        return response


async def _signal_index_refresher():
    """Keep the in-process regulatory signal index warm so the scoring service
    can read it synchronously on every batch assemble. Rebuilds every 60s
    (cheap — just an SQLite scan over the last 5 days of filings).
    """
    import asyncio
    from app.regulatory.services.signal_service import refresh_signal_index
    last_error = None
    while True:
        try:
            await refresh_signal_index()
            last_error = None
        except Exception as exc:  # noqa: BLE001 - retried next minute
            # A new error is a warning; the same error again is debug.
            text = f'{type(exc).__name__}: {exc}'
            level = logging.DEBUG if text == last_error else logging.WARNING
            logging.getLogger('app.regulatory').log(level, 'signal index refresh failed: %s', text)
            last_error = text
        await asyncio.sleep(60)


# --- Phase 5: background services -------------------------------------------
# Importing this module mounts the routers and starts nothing. The lifespan
# below starts the background services (when MRD_START_BACKGROUND is not 0)
# in the order they used to start at import time, and stops them all on
# shutdown. app/services/runtime.py keeps the registry of every thread and
# executor they use.

_startup_log = logging.getLogger('app.startup')
_shutdown_log = logging.getLogger('app.shutdown')

# Seconds of the shutdown budget kept for the final flushes after the
# background threads are stopped, and for the process to exit after them.
_FLUSH_RESERVE_SECONDS = 2.0
_EXIT_GRACE_SECONDS = 1.0
# Longest wait for each regulatory shutdown step.
_REGULATORY_STOP_TIMEOUT_SECONDS = 2.0


def _start_step(label: str, fn, *, mount_name: str | None = None, logger: str = 'app.startup') -> None:
    """Run one startup step. A failure is logged (and, for steps that used to
    run while their router mounted, recorded under the same mount_errors
    name), and the next step still runs."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - one service must not stop the others
        if mount_name is not None:
            _record_mount_error(mount_name, exc, logger=logger)
        else:
            logging.getLogger(logger).exception('startup: %s failed: %s', label, exc)


def _start_prediction_tracker() -> None:
    # Phase 22: create or upgrade the tracker schema, then start the
    # evaluator that scores saved predictions once they expire.
    from app.services.prediction_tracker_service import init_db, start_evaluator
    init_db()
    start_evaluator()


def _start_cache_audit() -> None:
    # Cache deduplication: one non-blocking validation pass at startup.
    from app.services.cache_dedupe_service import start_startup_audit
    start_startup_audit()


def _clear_crypto_cooldowns() -> None:
    # Phase 16: clear stale failure cooldowns for crypto -USD symbols so the
    # CryptoCompare daily-history fallback gets a chance to fill them.
    from app.services.daily_history_service import invalidate_failed_crypto
    invalidate_failed_crypto()


def _start_scan_loop() -> None:
    # Phase 12: the single background scan loop behind /api/scan/snapshot,
    # so secondary devices mirror what the host already scored. Under
    # `uvicorn --reload` start_scan_loop() skips the watcher parent.
    from app.services.snapshot_store import start_scan_loop
    start_scan_loop()


def _start_top10_lane() -> None:
    # Phase 26.39: leveraged-variant top-10 priority lane, gated inside by
    # is_leveraged_variant(); started after the scan loop so it never wins
    # a race during cold boot.
    from app.services.top10_priority_service import start_top10_priority_lane
    if start_top10_priority_lane(interval_seconds=2.0, top_n=10) is not None:
        _startup_log.info('leveraged-variant: top-10 priority lane ACTIVE (2 s cadence)')


def _start_wedge_watchdog() -> None:
    # Phase 26.46: writes data/wedge_watchdog.json every 30 s with thread
    # stacks, so a wedged backend can be diagnosed from disk.
    from app.services.wedge_watchdog import start_wedge_watchdog
    start_wedge_watchdog()
    _startup_log.info('wedge watchdog ACTIVE -> data/wedge_watchdog.json (30 s cadence)')


def _start_nasdaq_refresh() -> None:
    # Background refresh of the NASDAQ canonical listing.
    from app.services.universe_extras import refresh_nasdaq_in_background
    refresh_nasdaq_in_background()


def _start_tiered_scanner() -> None:
    # Phase 28: tiered universe. Supporting services first, then each tier.
    # 1. GPU detection (before the Tier 3 scanner picks its interval).
    from app.services.gpu_acceleration import initialize as _gpu_init
    _gpu_init()
    # 2. Tier cache store (Tier 3 disk-flush thread).
    from app.services.tier_cache_store import initialize as _tc_init
    _tc_init()
    # 3. Tier manager (loads the saved state, starts its flush thread), then
    #    seed every universe symbol into Tier 3 (symbols with a saved
    #    assignment keep it).
    from app.services.tier_manager import initialize as _tm_init, seed_universe
    _tm_init()
    for market in ('stocks', 'crypto'):
        try:
            seed_universe(market)
        except Exception as exc:  # noqa: BLE001
            _startup_log.warning('tier_manager: seed_universe(%s) failed: %s', market, exc)
    # 4. Resilience watchdog.
    from app.services.tier_resilience import start_watchdog
    start_watchdog()
    # 5. Restore watchlist pins into the tier manager.
    try:
        from app.services.watchlist_service import restore_pins_to_tier_manager
        restore_pins_to_tier_manager()
    except Exception as exc:  # noqa: BLE001
        _startup_log.warning('watchlist_service: restore_pins failed: %s', exc)
    # 6. The scanner tiers.
    from app.services.tier_1_active_scanner import start_tier1_scanner
    from app.services.tier_2_monitor_scanner import start_tier2_scanner
    from app.services.tier_3_background_scanner import start_tier3_scanner
    t1, t2, t3 = start_tier1_scanner(), start_tier2_scanner(), start_tier3_scanner()
    _startup_log.info(
        'tiered scanner: T1=%s T2=%s T3=%s',
        *('ACTIVE' if handle is not None else 'skipped' for handle in (t1, t2, t3)),
    )


def _start_background_services() -> None:
    """Start what used to start when app.main was imported, in the same order."""
    _start_step('prediction tracker', _start_prediction_tracker,
                mount_name='prediction_tracker', logger='app.prediction_tracker')
    _start_step('cache dedupe startup audit', _start_cache_audit,
                mount_name='cache_admin', logger='app.cache_dedupe')
    _start_step('invalidate_failed_crypto', _clear_crypto_cooldowns)
    _start_step('snapshot scan loop', _start_scan_loop, mount_name='snapshot', logger='app.snapshot')
    _start_step('top-10 priority lane', _start_top10_lane)
    _start_step('wedge watchdog', _start_wedge_watchdog)
    _start_step('NASDAQ listing refresh', _start_nasdaq_refresh)
    _start_step('tiered scanner', _start_tiered_scanner, mount_name='tiered_scanner')


def _tune_gc() -> None:
    # Phase 26.33: tune the GC for long-haul scans before anything else
    # populates the heap. Defers gen-2 collections out of the scoring hot
    # path; without this the gen-2 walk fires randomly during batches once
    # the heap passes ~400 MB and CPU bounces between 10 % and 100 %.
    try:
        from app.services.gc_service import tune_for_long_haul
        tune_for_long_haul()
    except Exception as exc:  # noqa: BLE001
        _startup_log.warning('GC tuning failed: %s: %s', type(exc).__name__, exc)


def _widen_anyio_threadpool() -> None:
    # Phase 26.35: widen FastAPI/anyio's sync-endpoint threadpool. Every
    # non-async route handler runs on it, and the default (min(32, cpu+4),
    # 8 threads on a 4-core box) lets 8 requests stuck on a lock held by a
    # hung snap-worker queue every later request, /system/status included.
    try:
        import anyio
        limiter = anyio.to_thread.current_default_thread_limiter()
        if limiter.total_tokens < 64:
            limiter.total_tokens = 64
            _startup_log.info(
                'anyio threadpool widened to 64 tokens '
                '(prevents /system/status spinning when locks are contested)',
            )
    except Exception as exc:  # noqa: BLE001
        _startup_log.warning('anyio threadpool not widened: %s: %s', type(exc).__name__, exc)


def _track_task(app: FastAPI, coro) -> 'asyncio.Task':
    """Create a task the shutdown cancels."""
    import asyncio
    task = asyncio.create_task(coro)
    app.state._background_tasks.append(task)
    return task


async def _start_lifespan_services(app: FastAPI) -> None:
    """The services the lifespan always owned, in their original order."""
    import asyncio
    import random

    try:
        # The quote-cache write-behind worker belongs to the lifespan, so
        # reload/watch processes never get an unmanaged writer.
        from app.services.maintenance_service import start_maintenance_thread
        start_maintenance_thread()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger('app.maintenance').warning('quote-cache maintenance startup failed: %s', exc)
    try:
        from app.services.warmer_service import start_warmer
        start_warmer()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger('app.warmer').warning('quote warmer startup failed: %s', exc)

    if settings.memory_cache_warmup_enabled:
        try:
            from app.services.quote_cache import warm_quote_cache

            async def _warm_quote_disk_cache():
                jitter = max(0, settings.memory_cache_warmup_jitter_seconds)
                if jitter:
                    await asyncio.sleep(random.uniform(0, jitter))
                # Local recovery at a low rate. It never calls providers, and
                # tier-aware RAM admission keeps foreground/Tier 1 entries
                # ahead of this background work.
                loaded = await asyncio.to_thread(warm_quote_cache, rate_limit_per_second=10.0)
                logging.getLogger('app.quote_cache').info(
                    'cold-start quote-cache recovery loaded %d shards', loaded,
                )

            _track_task(app, _warm_quote_disk_cache())
        except Exception as exc:  # noqa: BLE001
            logging.getLogger('app.quote_cache').warning(
                'cold-start quote-cache recovery failed to schedule: %s', exc,
            )

    # Phase 24: cold-start daily-history pre-warm. Every symbol in the active
    # universe goes onto the bounded prefetch queue, which the 10 workers
    # drain at about 10 symbols/s; after ~12 min the scoring loop stops
    # hitting the network for daily history. PREFETCH_DAILY_HISTORY=0 skips
    # it on memory-constrained machines.
    if settings.memory_cache_warmup_enabled and os.environ.get('PREFETCH_DAILY_HISTORY', '1') != '0':
        history_log = logging.getLogger('app.daily_history')
        try:
            from app.services.universe_service import load_universe
            from app.services.daily_history_service import prefetch_daily_history
            stock_uni = load_universe('stocks') or []
            crypto_uni = load_universe('crypto') or []

            async def _enqueue_history_warmup():
                jitter = max(0, settings.memory_cache_warmup_jitter_seconds)
                if jitter:
                    await asyncio.sleep(random.uniform(0, jitter))
                queued = 0
                for row in [*stock_uni, *crypto_uni]:
                    sym = row.get('symbol') if isinstance(row, dict) else None
                    if sym:
                        prefetch_daily_history(sym)
                        queued += 1
                history_log.info(
                    'cold-start prewarm: enqueued %d symbols (stocks=%d crypto=%d) for background fetch',
                    queued, len(stock_uni), len(crypto_uni),
                )

            _track_task(app, _enqueue_history_warmup())
            history_log.info('cold-start prewarm scheduled with up to %ds jitter',
                             settings.memory_cache_warmup_jitter_seconds)
        except Exception as exc:  # noqa: BLE001
            history_log.warning('cold-start prewarm failed: %s', exc)

    # Regulatory monitor: SQLite and the signal-index refresher run in every
    # process. The heavy SEC autoscan scheduler runs here only with
    # REGULATORY_INPROCESS=1; otherwise start_regulatory.{bat,sh} runs it as
    # a separate writer (see app/regulatory/standalone_runner.py).
    regulatory_log = logging.getLogger('app.regulatory')
    try:
        from app.regulatory.db.database import init_db as _reg_init_db
        from app.regulatory.services.cik_lookup_service import initialize as _reg_init_cik
        await _reg_init_db()
        # The SEC ticker -> CIK map loads in the background; it can take a
        # few seconds on a cold start.
        _track_task(app, _reg_init_cik())
        if os.environ.get('REGULATORY_INPROCESS', '0') == '1':
            from app.regulatory.services.monitor_service import (
                start_scheduler as _reg_start_scheduler,
                stop_scheduler as _reg_stop_scheduler,
            )
            await _reg_start_scheduler()
            app.state._reg_stop_scheduler = _reg_stop_scheduler
            regulatory_log.info('regulatory scheduler running IN-PROCESS (REGULATORY_INPROCESS=1)')
        else:
            regulatory_log.info(
                'regulatory scheduler decoupled — start `start_regulatory.{bat,sh}` '
                'separately to enable the SEC autoscan writer. Main app will read '
                'from `data/regulatory.db` only.'
            )
        # The signal-index refresher always runs (a cheap SQLite read).
        _track_task(app, _signal_index_refresher())
    except Exception as exc:  # noqa: BLE001
        regulatory_log.exception('regulatory startup failed: %s', exc)

    # Phase 26.10: publish a fresh trycloudflare URL on every boot. If the
    # launcher already started cloudflared the URL shows up within the grace
    # period and nothing happens; otherwise (a direct uvicorn launch) one is
    # started here so /api/public-url has a working link.
    try:
        from app.routes.public_url_admin import ensure_public_url_on_startup
        await ensure_public_url_on_startup()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger('app.public_url').warning(
            'startup tunnel auto-refresh failed to schedule: %s', exc,
        )


def _flush_step(label: str, fn) -> None:
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - the other flushes still run
        _shutdown_log.warning('shutdown: %s flush failed: %s: %s', label, type(exc).__name__, exc)


def _flush_tier_state() -> None:
    from app.services.tier_manager import save_state_if_loaded
    save_state_if_loaded()


def _flush_tier3_summaries() -> None:
    from app.services.tier_cache_store import flush_tier3_summaries
    flush_tier3_summaries()


def _flush_quote_cache() -> None:
    # After maintenance has stopped, so no older maintenance snapshot races it.
    from app.services.quote_cache import flush_now
    flush_now()


def _flush_daily_history() -> None:
    from app.services.daily_history_service import flush_for_shutdown
    flush_for_shutdown(timeout=1.0)


async def _stop_background_services(app: FastAPI) -> None:
    """Stop everything within MRD_SHUTDOWN_TIMEOUT_SECONDS, then flush state.

    The exit guard is armed first: if the process is still alive when the
    budget runs out (a worker stuck in a network call keeps Python waiting
    at exit), it logs the threads still running and exits. When threads
    are still running after the flushes, a second guard ends the process
    _EXIT_GRACE_SECONDS later instead of waiting out the budget.
    """
    import asyncio
    import time as _time

    budget = runtime.shutdown_timeout_seconds()
    began = _time.monotonic()
    _shutdown_log.info('shutdown: stopping background services (budget %.0f s)', budget)
    runtime.arm_exit_guard(budget)

    for task in list(app.state._background_tasks):
        if not task.done():
            task.cancel()
    stop_scheduler = getattr(app.state, '_reg_stop_scheduler', None)
    if stop_scheduler is not None:
        try:
            await asyncio.wait_for(stop_scheduler(), _REGULATORY_STOP_TIMEOUT_SECONDS)
        except Exception as exc:  # noqa: BLE001
            _shutdown_log.warning('shutdown: regulatory scheduler stop failed: %s: %s',
                                  type(exc).__name__, exc)
    try:
        # Phase 21: drain the shared regulatory HTTP pool.
        from app.regulatory.services.http_client import close_all as _reg_http_close
        await asyncio.wait_for(_reg_http_close(), _REGULATORY_STOP_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001
        _shutdown_log.warning('shutdown: regulatory HTTP pool close failed: %s: %s',
                              type(exc).__name__, exc)

    remaining = budget - (_time.monotonic() - began)
    survivors = runtime.REGISTRY.stop_all(
        max(0.5, remaining - _FLUSH_RESERVE_SECONDS - _EXIT_GRACE_SECONDS),
    )

    _flush_step('tier state', _flush_tier_state)
    _flush_step('Tier 3 summaries', _flush_tier3_summaries)
    _flush_step('quote cache', _flush_quote_cache)
    _flush_step('daily history', _flush_daily_history)
    _shutdown_log.info(
        'shutdown: done in %.1f s (%d registered thread(s) still running)',
        _time.monotonic() - began, len(survivors),
    )
    if survivors:
        # Python joins executor workers at exit, so a stuck one would hold
        # the process until the budget ran out.
        runtime.arm_exit_guard(_EXIT_GRACE_SECONDS, reason='a second after the final flushes')


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Phase 1 security: create the admin token if needed and log where it
    # lives (never the token itself).
    try:
        announce_security_settings()
    except Exception as exc:  # noqa: BLE001
        _startup_log.warning('security settings announcement failed: %s: %s',
                             type(exc).__name__, exc)
    _widen_anyio_threadpool()
    app.state._background_tasks = []
    app.state._reg_stop_scheduler = None
    if not runtime.background_enabled():
        _startup_log.info('MRD_START_BACKGROUND=0: no background services started')
        yield
        return
    _tune_gc()
    _start_background_services()
    await _start_lifespan_services(app)
    try:
        yield
    finally:
        await _stop_background_services(app)


app = FastAPI(title='Market Refinement Dashboard', lifespan=lifespan)
# Phase 1 security: the admin guard is added first so it sits inside CORS
# (Starlette treats the last-added middleware as the outermost).  CORS can
# then answer preflights and decorate 401 responses.  See app/security.py.
app.add_middleware(AdminGuardMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(),
    allow_credentials=False,
    allow_methods=['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
    allow_headers=['Content-Type', 'Authorization', 'X-MRD-Admin-Token', 'If-None-Match'],
)
# Phase 26.16 / Tier 1.2: gzip the snapshot + provider-status responses
# (anything > 4 KB). Empirically cuts the 6 MB snapshot payload to ~600 KB
# and shaves measurable CPU off `json.dumps` because the encoder writes
# into the pre-sized compressed buffer.
app.add_middleware(GZipMiddleware, minimum_size=4_000, compresslevel=5)
app.add_middleware(ForceHeadersMiddleware)


# Unhandled errors answer 500 with a request id only; the traceback is
# logged under that id (app/security.py).
app.add_exception_handler(Exception, unhandled_exception_handler)


@app.get('/')
def root_redirect():
    return RedirectResponse(url='/ui')


@app.get('/ui')
def ui_page():
    return FileResponse(FRONTEND_DIR / 'market-refinement-dashboard.html')


# Download the packaged source bundle (so users can grab the zip from a browser).
_DIST_DIR = Path(__file__).resolve().parent.parent / 'dist'
_PACKAGE_ZIP = _DIST_DIR / 'market-refinement-dashboard.zip'
# Phase 26.38: separate artifact for the leveraged-ETFs-only variant.
# Built by `scripts/build_zip_leveraged.sh`.  Same code, but ships with
# `app/data/variant.json` and `data/leveraged_universe.json` so the
# stocks universe is narrowed to ~270 curated leveraged/inverse ETFs
# and crypto is disabled.
_PACKAGE_ZIP_LEVERAGED = _DIST_DIR / 'market-refinement-dashboard-leveraged.zip'


def _serve_package_zip():
    if not _PACKAGE_ZIP.exists():
        return JSONResponse(status_code=404, content={'error': 'package_not_built'})
    return FileResponse(
        _PACKAGE_ZIP,
        media_type='application/zip',
        filename='market-refinement-dashboard.zip',
    )


def _serve_package_zip_leveraged():
    if not _PACKAGE_ZIP_LEVERAGED.exists():
        return JSONResponse(status_code=404, content={'error': 'leveraged_package_not_built'})
    return FileResponse(
        _PACKAGE_ZIP_LEVERAGED,
        media_type='application/zip',
        filename='market-refinement-dashboard-leveraged.zip',
    )


@app.get('/download')
def download_package():
    return _serve_package_zip()


# /api/* alias so the Emergent preview ingress (which only routes /api/* to
# this backend) can serve the zip directly to the user's browser.
@app.get('/api/download')
def download_package_api():
    return _serve_package_zip()


# Phase 26.38: leveraged-only variant download endpoints.  Mirror the
# same /download + /api/download pattern.  Same artifact whether the
# request hits the preview ingress (/api/...) or a direct local box.
@app.get('/download/leveraged')
def download_package_leveraged():
    return _serve_package_zip_leveraged()


@app.get('/api/download/leveraged')
def download_package_leveraged_api():
    return _serve_package_zip_leveraged()


# Phase 26.39: lightweight variant introspection endpoint.  The frontend
# uses this on boot to decide whether to flip on the live-tick mode
# (2 s detail refresh + faster snapshot poll).  Always returns a 200;
# main-app build returns `universe_mode: "full"` so the frontend can
# trust the response unconditionally.
@app.get('/api/system/variant')
def system_variant():
    from app.services.universe_service import (
        is_leveraged_variant,
        is_crypto_disabled,
        _load_variant_config,
    )
    cfg = _load_variant_config()
    leveraged = is_leveraged_variant()
    payload = {
        'universe_mode': cfg.get('universe_mode', 'full'),
        'disable_crypto': bool(is_crypto_disabled()),
        'build': cfg.get('build', 'market-refinement-dashboard'),
        # Frontend will turn on tick-mode iff this flag is true.
        'live_tick_enabled': bool(leveraged),
        'live_tick_interval_ms': 2000 if leveraged else 0,
        'live_tick_top_n': 10 if leveraged else 0,
    }
    if leveraged:
        # Telemetry for the priority lane (operator-visible)
        from app.services.top10_priority_service import get_status as _t10_status
        payload['top10_priority_lane'] = _t10_status()
    return payload


# Phase 3: each optional router below keeps its own try/except so one
# broken module cannot take the whole app down, and each handler records
# its failure through _record_mount_error (see app/mount_errors.py):
# /system/status reports them as mount_errors, and MRD_STRICT_MOUNT=1
# stops startup instead.
from app.mount_errors import MOUNT_ERRORS, record_mount_error as _record_mount_error  # noqa: E402


app.mount('/frontend', StaticFiles(directory=str(FRONTEND_DIR)), name='frontend')

app.include_router(health_router)
app.include_router(status_router)
# Phase 26.35: live thread-stack dump endpoints (/system/threads, /system/threads/summary).
# Used to debug wedges where the UI hangs and we need to see, in real
# time, which threads are blocked and on what.  Works even when the
# rest of the app is sluggish because the endpoint holds no locks.
# Phase 1 security: mounted only when MRD_ENABLE_DEBUG_ROUTES=1, and then
# still behind the admin guard (SENSITIVE_PREFIXES in app/security.py).
if os.environ.get('MRD_ENABLE_DEBUG_ROUTES', '0') == '1':
    try:
        from app.routes.threads_debug import router as threads_debug_router
        app.include_router(threads_debug_router)
    except Exception as exc:
        _record_mount_error('threads_debug', exc)
app.include_router(search_router)
app.include_router(results_router)
app.include_router(detail_router)
app.include_router(active_scan_router)
app.include_router(guidebook_router)
# Phase 26.66: toggleable universe groups (per-exchange shards + crypto core/rest)
from app.routes.universes import router as universes_router
app.include_router(universes_router)
# Phase 5: manual refresh, user-added symbols, NASDAQ merge, backtest harness
from app.routes.phase5 import router as phase5_router
app.include_router(phase5_router)

# Phase 26.49: Future Mode manual deep-refresh + system reset (soft / hard).
try:
    from app.routes.future_mode import router as future_mode_router
    app.include_router(future_mode_router)
except Exception as exc:
    _record_mount_error('future_mode', exc, logger='app.future_mode')

# Phase 26.61: Metrics Hub (algorithm catalog, cache health, weight tuner).
try:
    from app.routes.metrics_hub import router as metrics_hub_router
    app.include_router(metrics_hub_router)

    @app.get('/metrics-hub.html')
    def metrics_hub_page():
        return FileResponse(FRONTEND_DIR / 'metrics-hub.html')
except Exception as exc:
    _record_mount_error('metrics_hub', exc, logger='app.metrics_hub')


# Phase 7: Regulatory Interest & Contract Monitor (insider filings, contract awards,
# auto-discovery, entity linking). Mounted under /api/regulatory/* so the Emergent
# preview ingress can reach it; also accessible via /regulatory.html in the frontend.
try:
    from app.regulatory.routes.regulatory_routes import router as regulatory_router
    app.include_router(regulatory_router)

    @app.get('/regulatory.html')
    def regulatory_page():
        return FileResponse(FRONTEND_DIR / 'regulatory.html')
except Exception as exc:
    _record_mount_error('regulatory', exc, logger='app.regulatory')

# Phase 15: user-supplied API keys (Finnhub, Polygon, etc.) for unlocking
# additional providers. Mounted under /api/api-keys/*.
try:
    from app.routes.api_keys import router as api_keys_router
    app.include_router(api_keys_router)
except Exception as exc:
    _record_mount_error('api_keys', exc, logger='app.api_keys')

# Phase 18: 10-day price-point prediction (aggregates every factor family
# into a single forward target + 95% CI). Mounted under /api/predict/*.
try:
    from app.routes.price_prediction import router as predict_router
    app.include_router(predict_router)
except Exception as exc:
    _record_mount_error('price_prediction', exc, logger='app.predict')

# Phase 22: user-saved prediction tracker.  Persists generated forecasts
# to a small SQLite DB (data/saved_predictions.db) and auto-evaluates
# them when their expiration date passes (the lifespan creates the schema
# and starts the evaluator).  Mounted under /api/predictions/*.
try:
    from app.routes.prediction_tracker import router as prediction_tracker_router
    app.include_router(prediction_tracker_router)

    @app.get('/predictions.html')
    def predictions_page():
        return FileResponse(FRONTEND_DIR / 'predictions.html')

    @app.get('/predictions.js')
    def predictions_js():
        return FileResponse(FRONTEND_DIR / 'predictions.js', media_type='application/javascript')
except Exception as exc:
    _record_mount_error('prediction_tracker', exc, logger='app.prediction_tracker')

# Phase 26: dedicated Data Providers Health page (/providers.html) and the
# /api/providers/status endpoint that powers its 10s auto-refresh.
try:
    from app.routes.providers import router as providers_router
    app.include_router(providers_router)

    @app.get('/providers.html')
    def providers_page():
        return FileResponse(FRONTEND_DIR / 'providers.html')

    @app.get('/providers.js')
    def providers_js():
        return FileResponse(FRONTEND_DIR / 'providers.js', media_type='application/javascript')
except Exception as exc:
    _record_mount_error('providers', exc, logger='app.providers')

# Phase 26.5: surface the cloudflared / LAN public URL captured by the
# start.bat / start.sh launchers so the dashboard can show it under the title.
try:
    from app.routes.public_url import router as public_url_router
    app.include_router(public_url_router)
except Exception as exc:
    _record_mount_error('public_url', exc, logger='app.public_url')

# Phase 26.6: backend-managed cloudflared tunnel (regenerate-on-demand) +
# long-run housekeeping (counter rotation + DB pruning).
try:
    from app.routes.public_url_admin import router as public_url_admin_router
    from app.routes.admin import router as admin_router
    app.include_router(public_url_admin_router)
    app.include_router(admin_router)
except Exception as exc:
    _record_mount_error('public_url_admin+admin', exc, logger='app.maintenance')

# Cache deduplication subsystem: admin/debug endpoints (the lifespan runs
# the startup audit pass over reaction clustering / options chain / daily
# history).
try:
    from app.routes.cache_admin import router as cache_admin_router
    app.include_router(cache_admin_router)
except Exception as exc:
    _record_mount_error('cache_admin', exc, logger='app.cache_dedupe')

# Future Forecast Activator: per-row forecast execution route used by the
# scanner table's details-column button.
try:
    from app.routes.forecast_activator import router as forecast_activator_router
    app.include_router(forecast_activator_router)
except Exception as exc:
    _record_mount_error('forecast_activator', exc, logger='app.forecast_activator')

# Social-share landing route: serves an OG-tagged HTML card at
# /share/{symbol} that Facebook / LinkedIn / Twitter can scrape for link
# previews, then redirects real users into the dashboard deep-link.
try:
    from app.routes.social_share import router as social_share_router
    app.include_router(social_share_router)

    @app.get('/shared-analyses.html')
    def shared_analyses_page():
        return FileResponse(FRONTEND_DIR / 'shared-analyses.html')
except Exception as exc:
    _record_mount_error('social_share', exc, logger='app.social_share')

# Source download route: ships a self-contained zip of the project at
# /download/source.zip for local testing / porting into tagedin.com.
# Phase 1 security: mounted only when MRD_ENABLE_SOURCE_DOWNLOAD=1, and
# then still behind the admin guard.
if os.environ.get('MRD_ENABLE_SOURCE_DOWNLOAD', '0') == '1':
    try:
        from app.routes.source_download import router as source_download_router
        app.include_router(source_download_router)
    except Exception as exc:
        _record_mount_error('source_download', exc, logger='app.source_download')

# Cross-Market Squeeze Radar: scans stocks + crypto simultaneously
# and cross-ranks by SSP × PVI × cross-market-correlation.
try:
    from app.routes.cross_market_radar import router as cross_market_radar_router
    app.include_router(cross_market_radar_router)

    @app.get('/cross-market-squeeze.html')
    def cross_market_squeeze_page():
        return FileResponse(FRONTEND_DIR / 'cross-market-squeeze.html')
except Exception as exc:
    _record_mount_error('cross_market_radar', exc, logger='app.cross_market_radar')

# Phase 24: blacklist admin endpoints for the persistently-failing symbol
# audit page.  Read-only by default; the manual unblock endpoint is the
# only mutating route.
try:
    from app.routes.blacklist import router as blacklist_router
    app.include_router(blacklist_router)
except Exception as exc:
    _record_mount_error('blacklist', exc, logger='app.blacklist')

# Phase 12: server-side broadcast snapshot.  Mount the /api/scan/snapshot
# endpoint; the lifespan starts the single background scan loop behind it
# so secondary devices (phones, tablets, other laptops) just mirror what
# the host already scored.
try:
    from app.routes.snapshot import router as snapshot_router
    app.include_router(snapshot_router)
except Exception as exc:
    _record_mount_error('snapshot', exc, logger='app.snapshot')

# Phase 28: Tiered Universe Architecture.  Mount the tier-status and
# watchlist routes; the lifespan starts the tier services and scanners.
try:
    from app.routes.tier_status import router as tier_status_router
    app.include_router(tier_status_router)
    from app.routes.watchlist import router as watchlist_router, symbol_router
    app.include_router(watchlist_router)
    app.include_router(symbol_router)
    logging.getLogger('app.startup').info(
        'tiered scanner: routes mounted (/api/tier-status, /api/watchlist, /api/symbol)',
    )
except Exception as _tier_exc:
    _record_mount_error('tiered_scanner', _tier_exc, logger='app.startup')
