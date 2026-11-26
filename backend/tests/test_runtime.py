"""Phase 5: the background-service registry, stop events and the lifespan.

The registry tests use their own ThreadRegistry. The service tests start
one real service at a time on the shared registry and stop it by name;
none of them calls REGISTRY.stop_all(), which would mark the whole test
process as shutting down. Anything that imports app.main runs in a
subprocess, so the app's logging and warning filters stay out of this
process.
"""
from __future__ import annotations

import importlib
import json
import logging
import os
import queue
import subprocess
import sys
import threading
import time
from concurrent.futures import Executor, Future, ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import runtime

REPO = Path(__file__).resolve().parents[2]


def _wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


# --- ThreadRegistry -------------------------------------------------------

@pytest.fixture()
def registry():
    reg = runtime.ThreadRegistry()
    yield reg
    # Every test thread ends with its test.
    for name in list(reg._services):
        reg.get(name).stop_event.set()
    for name in list(reg._services):
        reg.get(name).stop(2)


def test_start_runs_one_named_daemon_thread_and_a_second_start_returns_it(registry):
    stop = threading.Event()
    ticks = []

    def loop():
        while not stop.wait(0.01):
            ticks.append(1)

    handle = registry.start('svc-a', loop, stop_event=stop)
    assert handle.alive and handle.thread.name == 'svc-a' and handle.thread.daemon
    # A second start, even with other options, returns the running handle unchanged.
    assert registry.start('svc-a', lambda: None, daemon=False, stop_event=threading.Event()) is handle
    assert [t.name for t in threading.enumerate()].count('svc-a') == 1
    assert handle.starts == 1 and handle.stop_event is stop
    assert handle.describe()['daemon'] is True
    assert _wait_for(lambda: ticks)
    assert registry.is_running('svc-a') and registry.get('svc-a') is handle


def test_stop_sets_the_event_and_returns_once_the_thread_ended(registry):
    stop = threading.Event()
    handle = registry.start('svc-b', stop.wait, args=(60,), stop_event=stop)
    started = time.monotonic()
    assert registry.stop('svc-b', timeout=5) is True
    assert time.monotonic() - started < 1.0
    assert not handle.alive and handle.finished_at is not None
    assert not registry.is_running('svc-b')
    assert registry.stop('never-registered') is True


def test_a_service_that_ignores_its_event_is_reported_after_the_timeout(registry):
    release = threading.Event()
    handle = registry.start('stubborn', release.wait, args=(10,))
    started = time.monotonic()
    assert registry.stop('stubborn', timeout=0.2) is False
    assert 0.15 <= time.monotonic() - started < 2.0
    assert handle.alive
    release.set()
    assert _wait_for(lambda: not handle.alive)


def test_a_stopped_service_starts_again_with_its_new_target(registry):
    stop = threading.Event()
    first = registry.start('svc-c', stop.wait, args=(60,), stop_event=stop)
    assert registry.stop('svc-c', 2)
    ran = threading.Event()

    def second():
        ran.set()
        stop.wait(60)

    again = registry.start('svc-c', second, stop_event=stop)
    assert again is first and again.starts == 2
    assert ran.wait(2) and again.alive and not stop.is_set()


def test_stop_all_stops_everything_and_names_what_is_left(registry, caplog):
    stop = threading.Event()
    polite = registry.start('polite', stop.wait, args=(60,), stop_event=stop)
    release = threading.Event()
    for index in range(3):
        registry.start(f'stubborn-{index}', release.wait, args=(10,))
    caplog.set_level(logging.INFO, logger='app.runtime')
    started = time.monotonic()
    survivors = registry.stop_all(timeout=0.5)
    # The joins share one deadline: three stuck threads cost 0.5 s, not 1.5 s.
    assert time.monotonic() - started < 1.2
    assert survivors == ['stubborn-0', 'stubborn-1', 'stubborn-2']
    assert not polite.alive and registry.stopping
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any('stubborn-2' in message and 'polite' not in message for message in warnings)
    release.set()


def test_stop_all_without_survivors_logs_info(registry, caplog):
    stop = threading.Event()
    registry.start('quick', stop.wait, args=(60,), stop_event=stop)
    caplog.set_level(logging.INFO, logger='app.runtime')
    assert registry.stop_all(timeout=2) == []
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert any('stopped in' in r.getMessage() for r in caplog.records)


def test_stop_all_shuts_executors_down_and_drops_queued_work(registry):
    gate = threading.Event()
    pool = registry.register_executor(
        'pool', ThreadPoolExecutor(max_workers=1, thread_name_prefix='test-pool'),
    )
    assert registry.get_executor('pool') is pool
    running = pool.submit(gate.wait, 10)
    queued = pool.submit(lambda: 'never')
    assert _wait_for(running.running)
    survivors = registry.stop_all(timeout=0.2)
    assert queued.cancelled()
    assert survivors == ['test-pool_0']
    with pytest.raises(RuntimeError):
        pool.submit(lambda: None)
    gate.set()
    assert running.result(2) is True
    assert _wait_for(lambda: registry.alive_threads() == [])
    assert registry.snapshot()['executors'] == [{'name': 'pool', 'threads': 0, 'shut_down': True}]


class _BrokenExecutor(Executor):
    def shutdown(self, wait=True, *, cancel_futures=False):
        raise RuntimeError('cannot shut down')


def test_one_executor_failing_to_shut_down_does_not_block_the_rest(registry, caplog):
    registry.register_executor('broken', _BrokenExecutor())
    ok = registry.register_executor('ok', ThreadPoolExecutor(max_workers=1))
    caplog.set_level(logging.WARNING, logger='app.runtime')
    registry.stop_all(timeout=0.5)
    assert ok._shutdown
    assert any('broken' in r.getMessage() and 'cannot shut down' in r.getMessage()
               for r in caplog.records)


def test_registering_an_executor_again_replaces_it(registry):
    old = registry.register_executor('pool', ThreadPoolExecutor(max_workers=1))
    new = registry.register_executor('pool', ThreadPoolExecutor(max_workers=1))
    assert registry.get_executor('pool') is new
    registry.stop_all(timeout=0.5)
    assert new._shutdown and not old._shutdown
    old.shutdown()


def test_nothing_starts_once_shutdown_began(registry):
    registry.register('registered-early', lambda: None)
    registry.stop_all(timeout=0.1)
    handle = registry.start('late', lambda: None)
    assert not handle.alive and handle.starts == 0
    assert registry.start_all() == []
    assert registry.get('registered-early').starts == 0


def test_start_all_starts_what_is_not_running_in_registration_order(registry):
    stop = threading.Event()
    registry.register('first', stop.wait, args=(60,), stop_event=stop)
    registry.register('second', stop.wait, args=(60,), stop_event=stop)
    assert registry.start_all() == ['first', 'second']
    assert registry.is_running('first') and registry.is_running('second')
    assert registry.start_all() == []


def test_a_service_that_raises_records_and_logs_the_error(registry, caplog):
    def boom():
        raise ValueError('bad tick')

    caplog.set_level(logging.ERROR, logger='app.runtime')
    handle = registry.start('crashy', boom)
    assert _wait_for(lambda: handle.finished_at is not None)
    assert handle.last_error == 'ValueError: bad tick'
    assert not handle.alive
    assert any('crashy' in r.getMessage() for r in caplog.records)
    (service,) = registry.snapshot()['services']
    assert service['last_error'] == 'ValueError: bad tick'
    # A restart clears the error.
    stop = threading.Event()
    registry.start('crashy', stop.wait, args=(60,), stop_event=stop)
    assert registry.get('crashy').last_error is None


def test_snapshot_reports_each_service_and_its_heartbeat(registry):
    stop = threading.Event()

    def loop():
        while not stop.wait(0.01):
            registry.heartbeat('beating')

    registry.start('beating', loop, stop_event=stop)
    registry.register('idle', lambda: None)
    registry.heartbeat('not-registered')  # ignored
    assert _wait_for(lambda: registry.get('beating').last_heartbeat is not None)
    snap = registry.snapshot()
    json.dumps(snap)
    services = {s['name']: s for s in snap['services']}
    assert list(services) == ['beating', 'idle']
    beating = services['beating']
    assert beating['alive'] and beating['daemon'] and beating['starts'] == 1
    assert beating['started_at'].endswith('+00:00') and beating['last_heartbeat']
    assert beating['finished_at'] is None and beating['last_error'] is None
    assert services['idle'] == {
        'name': 'idle', 'alive': False, 'daemon': True, 'starts': 0, 'started_at': None,
        'finished_at': None, 'last_heartbeat': None, 'last_error': None,
    }
    assert snap['enabled'] is False  # conftest.py sets MRD_START_BACKGROUND=0
    assert snap['stopping'] is False and snap['executors'] == []

    pool = registry.register_executor('pool', ThreadPoolExecutor(max_workers=1, thread_name_prefix='pool'))
    pool.submit(lambda: None).result(5)
    assert registry.snapshot()['executors'] == [{'name': 'pool', 'threads': 1, 'shut_down': False}]
    pool.shutdown(wait=True)
    assert registry.snapshot()['executors'] == [{'name': 'pool', 'threads': 0, 'shut_down': True}]


def test_handle_wait_returns_true_as_soon_as_the_service_is_asked_to_stop(registry):
    handle = registry.register('waiter', lambda: None)
    assert handle.wait(0.01) is False
    threading.Timer(0.05, handle.stop_event.set).start()
    started = time.monotonic()
    assert handle.wait(5) is True
    assert time.monotonic() - started < 2.0
    assert handle.stopping


# --- Settings -------------------------------------------------------------

@pytest.mark.parametrize('raw, expected', [
    (None, True), ('', True), ('1', True), ('0', False), (' 0 ', False), ('false', True),
])
def test_only_zero_turns_the_background_services_off(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv('MRD_START_BACKGROUND', raising=False)
    else:
        monkeypatch.setenv('MRD_START_BACKGROUND', raw)
    assert runtime.background_enabled() is expected


@pytest.mark.parametrize('raw, expected', [
    (None, 10.0), ('', 10.0), ('3', 3.0), ('2.5', 2.5), ('1', 1.0), (' 4 ', 4.0),
    ('0.5', 10.0), ('0', 10.0), ('-4', 10.0), ('soon', 10.0), ('inf', 10.0), ('nan', 10.0),
])
def test_the_shutdown_timeout_comes_from_the_environment(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv('MRD_SHUTDOWN_TIMEOUT_SECONDS', raising=False)
    else:
        monkeypatch.setenv('MRD_SHUTDOWN_TIMEOUT_SECONDS', raw)
    assert runtime.shutdown_timeout_seconds() == expected


def test_a_bad_shutdown_timeout_warns_once_per_value(monkeypatch, caplog):
    monkeypatch.setattr(runtime, '_bad_timeout_values', set())
    caplog.set_level(logging.WARNING, logger='app.runtime')
    monkeypatch.setenv('MRD_SHUTDOWN_TIMEOUT_SECONDS', 'soon')
    for _ in range(3):
        runtime.shutdown_timeout_seconds()
    monkeypatch.setenv('MRD_SHUTDOWN_TIMEOUT_SECONDS', '0')
    runtime.shutdown_timeout_seconds()
    messages = [r.getMessage() for r in caplog.records]
    assert len([m for m in messages if "'soon'" in m]) == 1
    assert len([m for m in messages if "'0'" in m]) == 1


def test_stop_all_uses_the_configured_timeout_by_default(registry, monkeypatch):
    monkeypatch.setenv('MRD_SHUTDOWN_TIMEOUT_SECONDS', '1')
    release = threading.Event()
    registry.start('stubborn', release.wait, args=(10,))
    started = time.monotonic()
    assert registry.stop_all() == ['stubborn']
    assert 0.9 <= time.monotonic() - started < 3.0
    release.set()


# --- Exit guard -----------------------------------------------------------

def test_the_exit_guard_names_the_non_daemon_threads_and_exits(caplog):
    exits = []
    release = threading.Event()
    straggler = threading.Thread(target=release.wait, args=(10,), name='straggler', daemon=False)
    straggler.start()
    bystander = threading.Thread(target=release.wait, args=(10,), name='bystander', daemon=True)
    bystander.start()
    # A registered daemon thread is named too: Python joins executor
    # workers at exit whether or not they are daemon threads.
    worker_stop = threading.Event()
    runtime.REGISTRY.start('guard-test-worker', worker_stop.wait, args=(10,), stop_event=worker_stop)
    caplog.set_level(logging.WARNING, logger='app.runtime')
    try:
        guard = runtime.arm_exit_guard(0.05, exit_process=exits.append)
        assert guard.daemon and guard.name == runtime.EXIT_GUARD_THREAD_NAME
        guard.join(5)
        assert exits == [0]
        (message,) = [r.getMessage() for r in caplog.records if 'shutdown budget' in r.getMessage()]
        assert 'straggler' in message and 'guard-test-worker' in message
        assert 'bystander' not in message
    finally:
        release.set()
        straggler.join(5)
        bystander.join(5)
        assert runtime.REGISTRY.stop('guard-test-worker', 5)


def _child_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith('PYTEST')}
    env.update({
        'MRD_START_BACKGROUND': '0',
        'MRD_AUTO_TUNNEL_ON_STARTUP': '0',
        'MRD_ADMIN_TOKEN': 'phase5-test-token',
        'PYTHONDONTWRITEBYTECODE': '1',
        'PYTHONUNBUFFERED': '1',
    })
    env.update(extra)
    return env


# Run first in every child: no network, and the repository on sys.path.
_PRELUDE = f'''
import socket, sys
sys.path.insert(0, {str(REPO)!r})
def _blocked(*args, **kwargs):
    raise OSError('network blocked in this test')
socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked
'''


def _run_child(script: str, *, timeout: float = 120, **env: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, '-c', _PRELUDE + script],
        cwd=REPO, env=_child_env(**env), capture_output=True, text=True, timeout=timeout,
    )


def _last_json(proc: subprocess.CompletedProcess):
    lines = [line for line in proc.stdout.splitlines() if line.startswith('{') or line.startswith('[')]
    assert lines, (proc.returncode, proc.stdout[-2000:], proc.stderr[-4000:])
    return json.loads(lines[-1])


def test_the_exit_guard_ends_a_process_that_a_stuck_thread_keeps_alive():
    # Without the guard this child never exits: Python waits for every
    # non-daemon thread at exit, and this one waits forever.
    script = '''
import threading
from app.services import runtime
threading.Thread(target=threading.Event().wait, name='stuck-worker').start()
runtime.arm_exit_guard(0.5)
print('main thread done', flush=True)
'''
    started = time.monotonic()
    proc = _run_child(script, timeout=60)
    assert proc.returncode == 0, proc.stderr[-2000:]
    assert time.monotonic() - started < 30
    assert 'main thread done' in proc.stdout
    assert 'stuck-worker' in proc.stderr


# --- Nothing starts at import ---------------------------------------------

def test_importing_every_app_module_starts_no_thread():
    script = '''
import importlib, json, pkgutil, threading
import app
before = {t.ident for t in threading.enumerate()}
started, failed = {}, {}
for info in sorted(pkgutil.walk_packages(app.__path__, 'app.'), key=lambda m: m.name):
    try:
        importlib.import_module(info.name)
    except BaseException as exc:
        failed[info.name] = f'{type(exc).__name__}: {exc}'[:200]
    new = sorted(t.name for t in threading.enumerate() if t.ident not in before)
    if new:
        started[info.name] = new
        before |= {t.ident for t in threading.enumerate()}
print(json.dumps({'started': started, 'failed': failed}))
'''
    for flag in ('0', '1'):
        result = _last_json(_run_child(script, MRD_START_BACKGROUND=flag))
        assert result == {'started': {}, 'failed': {}}, flag


def test_importing_app_main_is_quick_and_testclient_serves_with_background_off():
    script = '''
import json, threading, time
before = {t.ident for t in threading.enumerate()}
began = time.monotonic()
import app.main
import_seconds = time.monotonic() - began
after_import = sorted(t.name for t in threading.enumerate() if t.ident not in before)
from fastapi.testclient import TestClient
from app.services import runtime
with TestClient(app.main.app) as client:
    health = client.get('/healthz')
    status = client.get('/system/status')
deadline = time.monotonic() + 5
while time.monotonic() < deadline:
    left = sorted(t.name for t in threading.enumerate() if t.ident not in before and not t.daemon)
    if not left:
        break
    time.sleep(0.05)
background = status.json().get('background')
print(json.dumps({
    'import_seconds': import_seconds,
    'after_import': after_import,
    'health': health.status_code,
    'status': status.status_code,
    'background': background,
    'non_daemon_left': left,
    'services': [s['name'] for s in runtime.REGISTRY.snapshot()['services']],
}))
'''
    result = _last_json(_run_child(script))
    assert result['after_import'] == []
    assert result['import_seconds'] < 30
    assert result['health'] == 200 and result['status'] == 200
    assert result['services'] == []
    assert result['non_daemon_left'] == []
    background = result['background']
    assert background['enabled'] is False and background['stopping'] is False
    assert background['services'] == []
    names = {e['name'] for e in background['executors']}
    assert {'yf-download', 'intraday', 'dh-yf-history'} <= names
    assert all(e['threads'] == 0 for e in background['executors'])


def test_the_lifespan_starts_and_stops_background_services_only_when_enabled():
    script = '''
import json, os
import app.main as m
calls = []
m._start_background_services = lambda: calls.append('start services')
async def _lifespan_services(app):
    calls.append('start lifespan services')
m._start_lifespan_services = _lifespan_services
async def _stop(app):
    calls.append('stop')
m._stop_background_services = _stop
from fastapi.testclient import TestClient
for flag in ('1', '0'):
    os.environ['MRD_START_BACKGROUND'] = flag
    calls.append('background=' + flag)
    with TestClient(m.app) as client:
        calls.append('healthz %d' % client.get('/healthz').status_code)
print(json.dumps(calls))
'''
    assert _last_json(_run_child(script)) == [
        'background=1', 'start services', 'start lifespan services', 'healthz 200', 'stop',
        'background=0', 'healthz 200',
    ]


def test_startup_runs_every_step_in_order_and_a_failing_step_does_not_stop_the_rest():
    script = '''
import json
import app.main as m
from app.mount_errors import mount_errors
calls = []
def _step(name, fail=False):
    def run():
        calls.append(name)
        if fail:
            raise RuntimeError(name + ' broke')
    return run
m._start_prediction_tracker = _step('prediction tracker', fail=True)
m._start_cache_audit = _step('cache audit')
m._clear_crypto_cooldowns = _step('crypto cooldowns', fail=True)
m._start_scan_loop = _step('scan loop')
m._start_top10_lane = _step('top-10 lane')
m._start_wedge_watchdog = _step('wedge watchdog')
m._start_nasdaq_refresh = _step('NASDAQ refresh')
m._start_tiered_scanner = _step('tiered scanner', fail=True)
m._start_background_services()
print(json.dumps({'calls': calls, 'mount_errors': sorted(mount_errors())}))
'''
    proc = _run_child(script)
    result = _last_json(proc)
    # The order the services used to start in at import time.
    assert result['calls'] == [
        'prediction tracker', 'cache audit', 'crypto cooldowns', 'scan loop',
        'top-10 lane', 'wedge watchdog', 'NASDAQ refresh', 'tiered scanner',
    ]
    # Steps that used to run while their router mounted keep that name.
    assert result['mount_errors'] == ['prediction_tracker', 'tiered_scanner']
    assert 'crypto cooldowns broke' in proc.stderr


def test_shutdown_stops_the_services_flushes_and_exits_within_the_budget():
    # A stuck, non-daemon service stands in for an executor worker blocked
    # in a network call: shutdown names it, flushes state anyway, and the
    # exit guard ends the process when the 2 s budget runs out.
    script = '''
import asyncio, json, threading, time
import app.main as m
from app.services import runtime
calls = []
polite_stop = threading.Event()
def _start():
    runtime.REGISTRY.start('test-polite', polite_stop.wait, args=(60,), stop_event=polite_stop)
    runtime.REGISTRY.start('test-stuck', threading.Event().wait, daemon=False)
m._start_background_services = _start
async def _lifespan_services(app):
    m._track_task(app, asyncio.sleep(3600))
m._start_lifespan_services = _lifespan_services
def _flush(name):
    def run():
        task = m.app.state._background_tasks[0]
        calls.append((name, runtime.REGISTRY.is_running('test-polite'),
                      task.cancelled() or task.cancelling() > 0))
    return run
for name in ('_flush_tier_state', '_flush_tier3_summaries', '_flush_quote_cache', '_flush_daily_history'):
    setattr(m, name, _flush(name))
from fastapi.testclient import TestClient
with TestClient(m.app) as client:
    health = client.get('/healthz').status_code
    running = sorted(s['name'] for s in runtime.REGISTRY.snapshot()['services'] if s['alive'])
print(json.dumps({
    'health': health,
    'running_before_shutdown': running,
    'flushes': calls,
    'task_cancelled': m.app.state._background_tasks[0].cancelled(),
    'survivors': runtime.REGISTRY.alive_threads(),
    'stopping': runtime.stopping(),
    'shutdown_ended_at': time.time(),
}), flush=True)
'''
    proc = _run_child(script, timeout=60, MRD_START_BACKGROUND='1', MRD_SHUTDOWN_TIMEOUT_SECONDS='2')
    exited_at = time.time()
    assert proc.returncode == 0, proc.stderr[-4000:]
    result = _last_json(proc)
    assert result['health'] == 200
    assert result['running_before_shutdown'] == ['test-polite', 'test-stuck']
    # Every flush ran, after the services were stopped and the lifespan's
    # tasks were cancelled.
    assert result['flushes'] == [
        ['_flush_tier_state', False, True], ['_flush_tier3_summaries', False, True],
        ['_flush_quote_cache', False, True], ['_flush_daily_history', False, True],
    ]
    assert result['task_cancelled'] is True
    assert result['survivors'] == ['test-stuck'] and result['stopping'] is True
    # The second exit guard ended the process a second after the flushes;
    # without it the stuck thread would keep the child alive until the
    # test's timeout.
    assert exited_at - result['shutdown_ended_at'] < 5
    assert 'still running after' in proc.stderr and 'test-stuck' in proc.stderr
    assert 'a second after the final flushes; exiting now' in proc.stderr


def test_shutdown_keeps_time_for_the_flushes_and_exits_a_second_after_them():
    # Of a 10 s budget, stop_all gets 7 s: 2 s stay for the flushes and
    # 1 s for the process to exit. A second guard is armed after the
    # flushes only while threads are still running.
    script = '''
import asyncio, json, types
import app.main as m
from app.services import runtime
calls = []
runtime.shutdown_timeout_seconds = lambda: 10.0
runtime.arm_exit_guard = lambda seconds, **kw: calls.append(['guard', seconds, kw.get('reason')])
survivors = [['stuck-worker'], []]
def _stop_all(timeout=None):
    calls.append(['stop_all', round(timeout, 1)])
    return survivors.pop(0)
runtime.REGISTRY.stop_all = _stop_all
for name in ('_flush_tier_state', '_flush_tier3_summaries', '_flush_quote_cache', '_flush_daily_history'):
    setattr(m, name, lambda name=name: calls.append([name]))
app = types.SimpleNamespace(state=types.SimpleNamespace(_background_tasks=[], _reg_stop_scheduler=None))
asyncio.run(m._stop_background_services(app))
asyncio.run(m._stop_background_services(app))
print(json.dumps(calls))
'''
    flushes = [['_flush_tier_state'], ['_flush_tier3_summaries'], ['_flush_quote_cache'],
               ['_flush_daily_history']]
    assert _last_json(_run_child(script)) == [
        ['guard', 10.0, None], ['stop_all', 7.0], *flushes,
        ['guard', 1.0, 'a second after the final flushes'],
        ['guard', 10.0, None], ['stop_all', 7.0], *flushes,
    ]


# --- Converted services ---------------------------------------------------

@pytest.fixture()
def dh(monkeypatch):
    from app.services import daily_history_service as dhs
    monkeypatch.setattr(dhs, '_PREFETCH_POLL_SECONDS', 0.05)
    monkeypatch.setattr(dhs, '_prefetch_q', queue.Queue())
    yield dhs
    assert dhs.stop_prefetch_workers(5)


def _dh_worker_threads() -> list[str]:
    return sorted(t.name for t in threading.enumerate() if t.name.startswith('dh-worker-'))


def test_daily_history_workers_stop_when_asked_and_start_again(dh, monkeypatch):
    fetched = []
    monkeypatch.setattr(dh, 'get_daily_history', lambda sym, **kwargs: fetched.append(sym))
    dh._ensure_prefetch_pool_running()
    assert _dh_worker_threads() == [f'dh-worker-{i}' for i in range(10)]
    dh._prefetch_q.put('AAPL')
    assert _wait_for(lambda: fetched == ['AAPL'])
    started = time.monotonic()
    assert dh.stop_prefetch_workers(5)
    assert time.monotonic() - started < 2.0
    assert _dh_worker_threads() == []
    dh._ensure_prefetch_pool_running()
    assert len(_dh_worker_threads()) == 10


def test_a_prefetch_that_raises_is_counted(dh, monkeypatch):
    def boom(sym, **kwargs):
        raise RuntimeError('provider down')

    monkeypatch.setattr(dh, 'get_daily_history', boom)
    before = dh.stats_snapshot()['prefetch_errors']
    dh._ensure_prefetch_pool_running()
    dh._prefetch_q.put('MSFT')
    assert _wait_for(lambda: dh.stats_snapshot()['prefetch_errors'] == before + 1)
    assert dh._prefetch_q.unfinished_tasks == 0


def test_no_prefetch_is_queued_or_started_once_shutdown_began(dh, monkeypatch):
    assert dh.stop_prefetch_workers(5)
    monkeypatch.setattr(runtime, 'stopping', lambda: True)
    dh.prefetch_daily_history('NVDA')
    dh._ensure_prefetch_pool_running()
    assert dh._prefetch_q.qsize() == 0
    assert _dh_worker_threads() == []


@pytest.mark.parametrize('reserved', [False, True])
def test_the_in_flight_slot_is_released_when_a_fetch_raises(monkeypatch, reserved):
    from app.services import daily_history_service as dhs

    def boom(*args, **kwargs):
        raise RuntimeError('parse error')

    monkeypatch.setattr(dhs, '_fetch_and_store', boom)
    monkeypatch.setattr(dhs, '_inflight', 1 if reserved else 0)
    with pytest.raises(RuntimeError):
        dhs._fetch_daily_history(
            'AAPL', True, True, None, dhs._DEFAULT_INTERVAL, dhs._DEFAULT_PERIOD,
            dhs._DEFAULT_ADJUSTMENT_MODE, dhs._DEFAULT_SESSION, inflight_reserved=reserved,
        )
    assert dhs._inflight == 0


def test_a_history_wait_ends_when_shutdown_begins(monkeypatch):
    from app.services import daily_history_service as dhs
    stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    monkeypatch.setattr(dhs, '_YF_HISTORY_WAIT_SLICE_SECONDS', 0.05)
    fut = Future()
    threading.Timer(0.2, stopping.set).start()
    started = time.monotonic()
    assert dhs._wait_for_history(fut) is None
    assert 0.15 <= time.monotonic() - started < 2.0
    assert fut.cancelled()


def test_a_fetch_that_ends_at_shutdown_writes_nothing(monkeypatch):
    from collections import OrderedDict
    from app.services import daily_history_service as dhs
    from app.services.providers import cryptocompare_provider
    fallbacks = []
    monkeypatch.setattr(cryptocompare_provider, 'fetch_daily_history',
                        lambda sym, limit=90: fallbacks.append(sym))
    monkeypatch.setattr(dhs, '_fail_until', {})
    monkeypatch.setattr(dhs, '_cache', OrderedDict())
    monkeypatch.setattr(runtime, 'stopping', lambda: True)
    assert dhs._fetch_and_store(
        'PHASE5-USD', 'cryptocompare', dhs._DEFAULT_INTERVAL, dhs._DEFAULT_PERIOD,
        dhs._DEFAULT_ADJUSTMENT_MODE, dhs._DEFAULT_SESSION,
    ) is None
    # No fallback fetch, no failure cooldown, no cache entry.
    assert fallbacks == [] and dhs._fail_until == {} and len(dhs._cache) == 0


def test_waiting_for_a_batch_prefetch_ends_when_shutdown_begins(monkeypatch):
    from app.services import daily_history_service as dhs
    stopping = threading.Event()
    monkeypatch.setattr(dhs, 'prefetch_daily_history', lambda sym: None)
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    threading.Timer(0.2, stopping.set).start()
    started = time.monotonic()
    assert dhs.await_prefetch_for_batch(['PHASE5'], timeout=3.0) == 0
    assert time.monotonic() - started < 1.5


def test_daily_history_flushes_synchronously_at_shutdown_not_in_a_new_thread(monkeypatch):
    from app.services import daily_history_service as dhs
    writes = []
    monkeypatch.setattr(dhs, '_flush_disk_sync', lambda force_log=False: writes.append(force_log))
    monkeypatch.setattr(dhs, '_dirty_shards', {'A'})
    monkeypatch.setattr(runtime, 'stopping', lambda: True)
    threads_before = threading.active_count()
    dhs._flush_disk(force=True)
    assert writes == [] and threading.active_count() == threads_before
    dhs.flush_for_shutdown(timeout=1)
    assert writes == [True]


def test_the_scan_loop_stops_within_one_wait(monkeypatch):
    from app.services import snapshot_store as ss
    swept = []
    monkeypatch.setattr(ss, '_sweep_one_batch', swept.append)
    monkeypatch.setattr(ss, '_INTER_BATCH_SLEEP', 0.01)
    monkeypatch.setattr(ss, '_INTER_MARKET_SLEEP', 0.01)
    monkeypatch.setenv('SNAPSHOT_FORCE_SCAN_LOOP', '1')
    handle = ss.start_scan_loop()
    try:
        assert handle is not None and handle.alive and handle.name == 'snapshot-scanner'
        assert ss.start_scan_loop() is handle
        assert _wait_for(lambda: {'stocks', 'crypto'} <= set(swept))
        assert _wait_for(lambda: handle.last_heartbeat is not None)
    finally:
        started = time.monotonic()
        assert ss.stop_scan_loop(5)
    assert time.monotonic() - started < 3.0
    pool = runtime.REGISTRY.get_executor(ss.SNAP_WORKER_EXECUTOR_NAME)
    assert pool is None or pool._shutdown


@pytest.mark.parametrize('signal', ['scan loop stopped', 'app shutting down'])
def test_a_batch_scored_during_shutdown_is_not_published(monkeypatch, signal):
    from app.services import result_store
    from app.services import snapshot_store as ss
    published, scored = [], []
    app_stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', app_stopping.is_set)

    def scored_while_stopping(batch, limit, market):
        scored.append(market)
        (ss._SCAN_STOP if signal == 'scan loop stopped' else app_stopping).set()
        return {'results': [{'symbol': 'AAPL', 'final_score': 1.0}], 'total_batches': 3}

    monkeypatch.setattr(result_store, 'get_results_batch', scored_while_stopping)
    monkeypatch.setattr(ss, 'upsert_rows', lambda market, rows: published.append(('upsert', rows)))
    monkeypatch.setattr(ss, 'mark_batch_completed', lambda *a, **k: published.append(('mark', a)))
    monkeypatch.setattr(ss, '_snapshot_meta', {'stocks': {}})
    ss._SCAN_STOP.clear()  # stop_scan_loop() leaves it set
    try:
        ss._sweep_one_batch('stocks')
    finally:
        ss._SCAN_STOP.clear()
    assert scored == ['stocks']
    assert published == []


@pytest.mark.parametrize('module_name, tier, force_env, tick', [
    ('tier_1_active_scanner', 1, 'TIER1_FORCE_START', '_run_tick'),
    ('tier_2_monitor_scanner', 2, 'TIER2_FORCE_START', None),
    ('tier_3_background_scanner', 3, 'TIER3_FORCE_START', '_run_full_pass'),
])
def test_each_tier_scanner_starts_once_and_stops_promptly(monkeypatch, module_name, tier, force_env, tick):
    from app.services import tier_manager, universe_service
    mod = importlib.import_module(f'app.services.{module_name}')
    monkeypatch.setenv(force_env, '1')
    monkeypatch.setattr(universe_service, 'load_universe', lambda market: [])
    monkeypatch.setattr(tier_manager, 'get_tier_symbols', lambda tier: [])
    if tick:
        monkeypatch.setattr(mod, tick, lambda *args, **kwargs: None)
    start = getattr(mod, f'start_tier{tier}_scanner')
    stop = getattr(mod, f'stop_tier{tier}_scanner')
    handle = start(interval_seconds=3600)
    try:
        assert handle is not None and handle.alive and handle.name == f'tier{tier}-scanner'
        assert start(interval_seconds=3600) is handle
        assert mod.get_status()['running'] is True
        assert _wait_for(lambda: handle.last_heartbeat is not None)
    finally:
        started = time.monotonic()
        stop(timeout=3)
    assert not handle.alive
    assert time.monotonic() - started < 2.0
    assert mod.get_status()['running'] is False


def test_tier_scanners_do_not_start_under_pytest_unless_forced(monkeypatch):
    from app.services import tier_1_active_scanner, tier_2_monitor_scanner, tier_3_background_scanner
    for name in ('TIER1_FORCE_START', 'TIER2_FORCE_START', 'TIER3_FORCE_START'):
        monkeypatch.delenv(name, raising=False)
    assert tier_1_active_scanner.start_tier1_scanner() is None
    assert tier_2_monitor_scanner.start_tier2_scanner() is None
    assert tier_3_background_scanner.start_tier3_scanner() is None


def test_the_tier_state_flusher_saves_on_its_interval_and_stops(monkeypatch):
    from app.services import tier_manager as tm
    saves = []
    monkeypatch.setattr(tm, '_FLUSH_INTERVAL_S', 0.01)
    monkeypatch.setattr(tm, '_save_state', lambda: saves.append('save'))
    monkeypatch.setattr(tm, '_load_state', lambda: saves.append('load'))
    monkeypatch.setattr(tm, '_initialized', False)
    handle = tm.initialize()
    try:
        assert handle.alive and handle.name == 'tier-state-flusher'
        assert tm.initialize() is handle
        assert _wait_for(lambda: saves.count('save') >= 2)
        assert saves[0] == 'load' and saves.count('load') == 1
    finally:
        assert runtime.REGISTRY.stop(tm.FLUSHER_THREAD_NAME, 2)
    # Started again after a stop, it does not load the state a second time.
    again = tm.initialize()
    try:
        assert again is handle and again.alive and saves.count('load') == 1
    finally:
        assert runtime.REGISTRY.stop(tm.FLUSHER_THREAD_NAME, 2)


def test_tier_state_is_saved_at_shutdown_only_once_it_was_loaded(monkeypatch, tmp_path):
    from app.services import tier_manager as tm
    target = tmp_path / 'tier_state.json'
    monkeypatch.setattr(tm, '_state_file_path', lambda: target)
    monkeypatch.setattr(tm, '_initialized', False)
    assert tm.save_state_if_loaded() is False
    assert not target.exists()
    monkeypatch.setattr(tm, '_initialized', True)
    assert tm.save_state_if_loaded() is True
    saved = json.loads(target.read_text(encoding='utf-8'))
    assert {'assignments', 'scores', 'pinned', 'saved_at'} <= set(saved)
    assert [p.name for p in tmp_path.iterdir()] == ['tier_state.json']


def test_the_tier3_cache_flusher_flushes_on_its_interval_and_stops(monkeypatch):
    from app.services import tier_cache_store as tcs
    flushes = []
    monkeypatch.setattr(tcs, '_t3_flush_interval_s', 0.01)
    monkeypatch.setattr(tcs, '_flush_dirty_shards', lambda: flushes.append(1) or 0)
    handle = tcs.initialize()
    try:
        assert handle.alive and handle.name == 'tier3-cache-flusher'
        assert tcs.initialize() is handle
        assert _wait_for(lambda: len(flushes) >= 2)
    finally:
        assert runtime.REGISTRY.stop(tcs.FLUSHER_THREAD_NAME, 2)
    assert not handle.alive


def test_tier3_shards_are_written_atomically(monkeypatch, tmp_path):
    from app.services import tier_cache_store as tcs
    from app.utils.atomic_write import write_text_atomic
    written = []
    monkeypatch.setattr(tcs, 'write_text_atomic',
                        lambda path, text: written.append(path.name) or write_text_atomic(path, text))
    monkeypatch.setattr(tcs, '_tier3_dir', lambda: tmp_path)
    monkeypatch.setattr(tcs, '_t3_shards', {'Q': {'data': {'QQQ': {'final_score': 1.5}}, 'dirty': True}})
    assert tcs.flush_tier3_summaries() == 1
    assert json.loads((tmp_path / 'Q.json').read_text(encoding='utf-8')) == {'QQQ': {'final_score': 1.5}}
    assert [p.name for p in tmp_path.iterdir()] == ['Q.json'] and written == ['Q.json']
    assert tcs._t3_shards['Q']['dirty'] is False


def test_tier_state_is_written_atomically(monkeypatch, tmp_path):
    from app.services import tier_manager as tm
    from app.utils.atomic_write import write_text_atomic
    written = []
    monkeypatch.setattr(tm, 'write_text_atomic',
                        lambda path, text: written.append(path) or write_text_atomic(path, text))
    monkeypatch.setattr(tm, '_STATE_FILE', tmp_path / 'tier_state.json')
    tm._save_state()
    assert written == [tmp_path / 'tier_state.json']
    assert 'assignments' in json.loads((tmp_path / 'tier_state.json').read_text(encoding='utf-8'))
    assert [p.name for p in tmp_path.iterdir()] == ['tier_state.json']


def test_the_tier_watchdog_logs_a_failing_check_and_stops(monkeypatch, caplog):
    from app.services import tier_resilience as tr

    class Broken:
        def check_watchdog(self):
            raise RuntimeError('no heartbeat data')

    monkeypatch.setattr(tr, '_WATCHDOG_INTERVAL_S', 0.01)
    monkeypatch.setattr(tr, '_states', {99: Broken()})
    caplog.set_level(logging.WARNING, logger='app.tier_resilience')
    handle = tr.start_watchdog()
    try:
        assert handle.name == 'tier-watchdog' and tr.start_watchdog() is handle
        assert _wait_for(lambda: any('no heartbeat data' in r.getMessage() for r in caplog.records))
    finally:
        assert tr.stop_watchdog(2)
    assert not handle.alive


def test_the_warmer_counts_failed_batches_and_starts_again_after_a_stop(monkeypatch, caplog):
    from app.config import settings
    from app.services import warmer_service as ws
    monkeypatch.setattr(settings, 'warmer_enabled', True)
    monkeypatch.setattr(settings, 'warmer_interval_seconds', 0.01)
    monkeypatch.setattr(ws, 'get_total_batches', lambda size, market: 1)
    monkeypatch.setattr(ws, 'get_batch_slice', lambda batch, size, market: [{'symbol': 'AAPL'}])

    def fail(rows, **kwargs):
        raise RuntimeError('provider down')

    monkeypatch.setattr(ws, 'score_symbol_rows', fail)
    monkeypatch.setattr(ws, '_status', dict(ws._status, batch_errors=0, market='stocks'))
    monkeypatch.setattr(ws, '_last_batch_error', [None])
    caplog.set_level(logging.DEBUG, logger='app.warmer')
    handle = ws.start_warmer()
    try:
        assert handle is not None and handle.alive and ws.warmer_status()['running'] is True
        assert _wait_for(lambda: ws._status['batch_errors'] >= 3)
    finally:
        ws.stop_warmer(5)
    assert ws.warmer_status()['running'] is False
    warnings = [r for r in caplog.records
                if r.levelno == logging.WARNING and 'provider down' in r.getMessage()]
    assert len(warnings) == 1  # repeats of the same error are debug
    again = ws.start_warmer()
    try:
        assert again is handle and again.alive and again.starts == 2
    finally:
        ws.stop_warmer(5)
    assert not again.alive


def test_the_warmer_does_not_start_when_disabled(monkeypatch):
    from app.config import settings
    from app.services import warmer_service as ws
    monkeypatch.setattr(settings, 'warmer_enabled', False)
    assert ws.start_warmer() is None
    assert ws.warmer_status()['running'] is False


# --- Scoring at shutdown --------------------------------------------------

def test_the_provider_cascade_stops_at_shutdown(monkeypatch, caplog):
    from app.services.providers import base
    stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    calls = []

    def first(symbols, market):
        calls.append('first')
        stopping.set()  # its executor was shut down under it
        raise RuntimeError('cannot schedule new futures after shutdown')

    def second(symbols, market):
        calls.append('second')
        return {}

    caplog.set_level(logging.DEBUG, logger='app.providers')
    chain = [('phase5-first', first), ('phase5-second', second)]
    assert base.run_quote_chain(['AAPL'], 'stocks', chain) == {}
    assert calls == ['first']
    assert base.provider_stats_snapshot()['phase5-first']['errors'] == 0
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
    # Once shutdown has begun no provider is called at all.
    assert base.run_quote_chain(['AAPL'], 'stocks', [('phase5-second', second)]) == {}
    assert calls == ['first']


def test_scoring_returns_nothing_once_shutdown_begins(monkeypatch):
    from app.services import scoring_service
    downloads = []
    monkeypatch.setattr(scoring_service, 'download_quotes',
                        lambda group, market: downloads.append(list(group)) or {})
    monkeypatch.setattr(runtime, 'stopping', lambda: True)
    assert scoring_service.score_symbol_rows([{'symbol': 'AAPL'}]) == []
    assert downloads == []


def test_scoring_stops_after_the_quote_download_once_shutdown_begins(monkeypatch):
    from app.services import daily_history_service, scoring_service
    stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    downloads, prefetches = [], []

    def download(group, market):
        downloads.append(list(group))
        stopping.set()  # shutdown begins while the quotes download
        return {}

    class _IntradayPool:
        def submit(self, fn, sym, market):
            intraday.append(sym)
            future = Future()
            future.set_result({})
            return future

    intraday = []
    monkeypatch.setattr(scoring_service, 'download_quotes', download)
    monkeypatch.setattr(scoring_service, '_INTRADAY_POOL', _IntradayPool())
    monkeypatch.setattr(daily_history_service, 'await_prefetch_for_batch',
                        lambda symbols, timeout=0: prefetches.append(symbols))
    assert scoring_service.score_symbol_rows([{'symbol': 'AAPL'}]) == []
    # Nothing after the download ran: no intraday fetch, no history wait.
    assert downloads == [['AAPL']] and intraday == [] and prefetches == []


def test_pass_2_stops_between_rows_once_shutdown_begins(monkeypatch):
    from app.services import daily_history_service, scoring_service
    monkeypatch.setenv('MRD_FULL_SCORE_TOP_PCT', '30')
    monkeypatch.delenv('MRD_TWO_PASS_SCORING', raising=False)
    stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    # Complete batched quotes, so no per-symbol intraday fetch is needed.
    quote = {'last_price': 10.0, 'previous_close': 9.5, 'open': 9.6, 'day_low': 9.4,
             'day_high': 10.2, 'volume': 1000, 'source': 'test'}
    monkeypatch.setattr(scoring_service, 'download_quotes',
                        lambda group, market: {sym: dict(quote, symbol=sym) for sym in group})
    monkeypatch.setattr(scoring_service, 'save_quote', lambda sym, row: None)
    monkeypatch.setattr(daily_history_service, 'await_prefetch_for_batch',
                        lambda symbols, timeout=0: None)
    monkeypatch.setattr(daily_history_service, 'get_daily_history', lambda sym, **kwargs: None)
    monkeypatch.setattr(daily_history_service, 'prefetch_daily_history', lambda sym: None)
    depths = []

    def score(row, *args, score_depth='full', **kwargs):
        depths.append(score_depth)
        if score_depth == 'full':
            stopping.set()  # shutdown begins during the first full re-score
        return {'symbol': row['symbol'], 'final_score': 50.0}

    monkeypatch.setattr(scoring_service, 'score_from_prices', score)
    rows = [{'symbol': 'AAPL'}, {'symbol': 'MSFT'}]
    assert scoring_service.score_symbol_rows(rows, force_full_pass2=True) == []
    assert depths == ['cheap', 'cheap', 'full']


_COUNTERS = ('submits', 'completions', 'timeouts', 'errors', 'yf_download_busy', 'yf_download_abandoned')


def test_a_download_returns_none_without_counting_once_shutdown_begins(monkeypatch):
    from app.services import scoring_service
    calls = []
    monkeypatch.setattr(scoring_service.yf, 'download', lambda **kwargs: calls.append(kwargs))
    monkeypatch.setattr(runtime, 'stopping', lambda: True)
    before = scoring_service.yf_batch_executor_stats()
    assert scoring_service._yf_download_with_timeout(tickers='AAPL') is None
    after = scoring_service.yf_batch_executor_stats()
    assert calls == []
    assert {k: after[k] for k in _COUNTERS} == {k: before[k] for k in _COUNTERS}


def test_a_running_download_wait_ends_within_a_slice_when_shutdown_begins(monkeypatch):
    from app.services import scoring_service
    gate = threading.Event()
    monkeypatch.setattr(scoring_service.yf, 'download', lambda **kwargs: gate.wait(10))
    monkeypatch.setattr(scoring_service, '_YF_WAIT_SLICE_SECONDS', 0.05)
    failures = []
    monkeypatch.setattr(scoring_service, 'mark_provider_failure', failures.append)
    stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    before = scoring_service.yf_batch_executor_stats()
    threading.Timer(0.2, stopping.set).start()
    started = time.monotonic()
    try:
        assert scoring_service._yf_download_with_timeout(tickers='AAPL') is None
        assert 0.15 <= time.monotonic() - started < 2.0
    finally:
        gate.set()
    after = scoring_service.yf_batch_executor_stats()
    for key in ('timeouts', 'errors', 'yf_download_abandoned', 'completions'):
        assert after[key] == before[key], key
    assert failures == []


def test_a_slot_wait_ends_within_a_slice_when_shutdown_begins(monkeypatch):
    from app.services import scoring_service
    monkeypatch.setattr(scoring_service, '_YF_WAIT_SLICE_SECONDS', 0.05)
    monkeypatch.setattr(scoring_service, 'YF_SLOT_TIMEOUT_SECONDS', 10.0)
    stopping = threading.Event()
    monkeypatch.setattr(runtime, 'stopping', stopping.is_set)
    slots = threading.BoundedSemaphore(1)
    slots.acquire()
    threading.Timer(0.2, stopping.set).start()
    started = time.monotonic()
    with pytest.raises(scoring_service._ShutdownWait):
        scoring_service._acquire_download_slot(slots)
    assert 0.15 <= time.monotonic() - started < 2.0


# --- Atomic writes --------------------------------------------------------

def test_write_text_atomic_replaces_the_file_in_one_step(tmp_path):
    from app.utils.atomic_write import write_text_atomic
    target = tmp_path / 'state.json'
    target.write_text('old', encoding='utf-8')
    write_text_atomic(target, 'new')
    assert target.read_text(encoding='utf-8') == 'new'
    assert [p.name for p in tmp_path.iterdir()] == ['state.json']


def test_each_atomic_write_uses_its_own_temporary_file(tmp_path, monkeypatch):
    from app.utils import atomic_write
    sources = []

    def recording_replace(src, dst):
        sources.append(Path(src))
        os.replace(src, dst)

    monkeypatch.setattr(atomic_write, 'os', SimpleNamespace(replace=recording_replace))
    target = tmp_path / 'state.json'
    atomic_write.write_text_atomic(target, 'one')
    atomic_write.write_text_atomic(target, 'two')
    assert len({p.name for p in sources}) == 2
    assert all(p.parent == tmp_path and p.name.startswith('state.json.') and p.name.endswith('.tmp')
               for p in sources)
    assert target.read_text(encoding='utf-8') == 'two'


def test_a_failed_atomic_write_keeps_the_old_file_and_cleans_up(tmp_path, monkeypatch):
    from app.utils import atomic_write

    def broken_replace(src, dst):
        raise OSError('disk full')

    monkeypatch.setattr(atomic_write, 'os', SimpleNamespace(replace=broken_replace))
    target = tmp_path / 'state.json'
    target.write_text('old', encoding='utf-8')
    with pytest.raises(OSError):
        atomic_write.write_text_atomic(target, 'new')
    assert target.read_text(encoding='utf-8') == 'old'
    assert [p.name for p in tmp_path.iterdir()] == ['state.json']
