
from __future__ import annotations
import logging
import threading
import time
from app.config import settings
from app.services import runtime
from app.services.batch_service import get_total_batches, get_batch_slice
from app.services.scoring_service import score_symbol_rows
from app.utils.time import utcnow_iso

log = logging.getLogger('app.warmer')

_status = {
    'enabled': settings.warmer_enabled,
    'running': False,
    'interval_seconds': settings.warmer_interval_seconds,
    'last_cycle_utc': None,
    'warmed_symbols': 0,
    'last_batch': 0,
    'market': 'stocks',
    # Counts from the last auto_log_scan_predictions() call, or
    # {'error': ...} when it raised. The random slice is the unbiased
    # baseline; ranked rows and manual saves are separate samples.
    'last_auto_log': None,
    # Scoring batches that raised; the first of a run of identical errors
    # is logged as a warning, repeats at debug level.
    'batch_errors': 0,
}
WARMER_THREAD_NAME = 'quote-warmer'
_stop = threading.Event()


_last_auto_log_error: list[str | None] = [None]
_last_batch_error: list[str | None] = [None]


def _auto_log(rows, batch, market, random_slice_symbols=None):
    """Log scanner predictions for the batch; a failure is recorded, never raised.

    auto_log_scan_predictions saves at most
    settings.auto_log_predictions_max_new_per_cycle rows per tick, and only
    for fully scored symbols. Random-slice symbols are promoted to full
    depth by the scoring pipeline before logging.
    A new error is logged as a warning, a repeat at debug level.
    """
    try:
        from app.services.prediction_tracker_service import auto_log_scan_predictions
        _status['last_auto_log'] = auto_log_scan_predictions(
            rows, market=market, random_slice_symbols=random_slice_symbols,
        )
        _last_auto_log_error[0] = None
    except Exception as exc:  # noqa: BLE001 - the warmer must keep warming
        text = f'{type(exc).__name__}: {exc}'
        _status['last_auto_log'] = {'error': text, 'batch': batch, 'market': market}
        level = logging.DEBUG if text == _last_auto_log_error[0] else logging.WARNING
        log.log(level, 'auto_log_scan_predictions failed for batch %d (%s): %s', batch, market, text,
                exc_info=level == logging.WARNING)
        _last_auto_log_error[0] = text


def _loop():
    batch = 0
    last_market = _status.get('market', 'stocks')
    total_batches = get_total_batches(settings.batch_size, last_market)
    while not _stop.is_set():
        market = _status.get('market', 'stocks')
        if market != last_market:
            batch = 0
            total_batches = get_total_batches(settings.batch_size, market)
            last_market = market
        rows = get_batch_slice(batch, settings.batch_size, market)
        try:
            random_slice_symbols = []
            if settings.auto_log_predictions_enabled:
                from app.services.prediction_tracker_service import select_random_slice_symbols
                random_slice_symbols = select_random_slice_symbols(rows)
            score_symbol_rows(rows, force_full_symbols=random_slice_symbols)
            _status['warmed_symbols'] += len(rows)
            _status['last_cycle_utc'] = utcnow_iso()
            _status['last_batch'] = batch
            _auto_log(rows, batch, market, random_slice_symbols)
            _last_batch_error[0] = None
        except Exception as exc:  # noqa: BLE001 - the next batch still runs
            text = f'{type(exc).__name__}: {exc}'
            _status['batch_errors'] = int(_status.get('batch_errors') or 0) + 1
            level = logging.DEBUG if text == _last_batch_error[0] else logging.WARNING
            log.log(level, 'warmer: scoring batch %d (%s) failed: %s', batch, market, text)
            _last_batch_error[0] = text
            _status['last_cycle_utc'] = utcnow_iso()
            _status['last_batch'] = batch
        runtime.REGISTRY.heartbeat(WARMER_THREAD_NAME)
        batch = (batch + 1) % total_batches
        _stop.wait(settings.warmer_interval_seconds)


def start_warmer() -> runtime.ServiceHandle | None:
    """Start the warmer loop unless it is disabled or already running.

    Returns its handle, or None when settings.warmer_enabled is off.
    Starting again after stop_warmer() works: the stop event is cleared.
    """
    if not settings.warmer_enabled:
        return None
    handle = runtime.REGISTRY.start(WARMER_THREAD_NAME, _loop, stop_event=_stop)
    _status['running'] = handle.alive
    return handle


def stop_warmer(timeout: float = 5.0) -> None:
    runtime.REGISTRY.stop(WARMER_THREAD_NAME, timeout)
    _status['running'] = False


def warmer_status() -> dict:
    status = dict(_status)
    status['running'] = runtime.REGISTRY.is_running(WARMER_THREAD_NAME)
    return status


def set_warmer_market(market: str = 'stocks') -> None:
    _status['market'] = 'crypto' if str(market).lower() == 'crypto' else 'stocks'
