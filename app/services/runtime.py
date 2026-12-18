"""Phase 5: one registry for the app's background threads and executors.

Importing a module starts nothing. The FastAPI lifespan in app/main.py
starts the background services through REGISTRY, in the order the app
used to start them at import time, and stops them all on shutdown.

- A service is a named thread with a stop event. Its loop waits with
  ``stop_event.wait(seconds)`` instead of ``time.sleep`` and returns once
  the event is set. Starting a service that is already running returns
  its handle, so nothing starts twice.
- Module-level executors register here as well. stop_all() shuts them
  down with cancel_futures=True: queued work is dropped and idle workers
  exit. Long tasks running on them check stopping() and return early.
- stop_all() sets every stop event at once, joins every thread against
  one shared deadline, and logs each thread still running by name.
- When shutdown begins, arm_exit_guard() starts a timer that ends the
  process if it is still alive when the shutdown budget runs out, because
  a worker stuck in a network call would otherwise keep the interpreter
  waiting for it.

Settings, read here and nowhere else:

- MRD_START_BACKGROUND (default 1): 0 starts no background services, and
  routes answer from empty state. The test suite sets it.
- MRD_SHUTDOWN_TIMEOUT_SECONDS (default 10): how long shutdown waits for
  background threads before it names the ones still running and exits.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from concurrent.futures import Executor
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

log = logging.getLogger('app.runtime')

DEFAULT_SHUTDOWN_TIMEOUT_SECONDS = 10.0
MIN_SHUTDOWN_TIMEOUT_SECONDS = 1.0
EXIT_GUARD_THREAD_NAME = 'shutdown-exit-guard'

_bad_timeout_values: set[str] = set()
_bad_timeout_lock = threading.Lock()


def background_enabled() -> bool:
    """MRD_START_BACKGROUND, default on. Only the value 0 turns it off."""
    return os.environ.get('MRD_START_BACKGROUND', '1').strip() != '0'


def shutdown_timeout_seconds() -> float:
    """MRD_SHUTDOWN_TIMEOUT_SECONDS, default 10. Anything but a number of at
    least 1 uses the default (with one warning per bad value)."""
    raw = (os.environ.get('MRD_SHUTDOWN_TIMEOUT_SECONDS') or '').strip()
    if not raw:
        return DEFAULT_SHUTDOWN_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if math.isfinite(value) and value >= MIN_SHUTDOWN_TIMEOUT_SECONDS:
        return value
    with _bad_timeout_lock:
        first = raw not in _bad_timeout_values
        _bad_timeout_values.add(raw)
    if first:
        log.warning('MRD_SHUTDOWN_TIMEOUT_SECONDS=%r is not a number of at least %.0f; using %.0f',
                    raw, MIN_SHUTDOWN_TIMEOUT_SECONDS, DEFAULT_SHUTDOWN_TIMEOUT_SECONDS)
    return DEFAULT_SHUTDOWN_TIMEOUT_SECONDS


def _iso(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec='seconds')


class ServiceHandle:
    """A named background thread with a stop event.

    The target is called as ``target(*args, **kwargs)`` on a thread named
    after the service. A loop that wants its heartbeat in /system/status
    calls ``heartbeat()`` once per tick.
    """

    def __init__(
        self,
        name: str,
        target: Callable[..., Any],
        *,
        args: Iterable[Any] = (),
        kwargs: dict[str, Any] | None = None,
        daemon: bool = True,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.name = name
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self.thread: threading.Thread | None = None
        self.started_at: float | None = None
        self.finished_at: float | None = None
        self.last_heartbeat: float | None = None
        self.last_error: str | None = None
        self.starts = 0
        self._lock = threading.Lock()
        self._configure(target, args, kwargs, daemon)

    def _configure(self, target, args, kwargs, daemon) -> None:
        self._target = target
        self._args = tuple(args)
        self._kwargs = dict(kwargs or {})
        self.daemon = bool(daemon)

    @property
    def alive(self) -> bool:
        thread = self.thread
        return thread is not None and thread.is_alive()

    @property
    def stopping(self) -> bool:
        return self.stop_event.is_set()

    def start(self) -> 'ServiceHandle':
        """Start the thread unless it is already running. Returns the handle."""
        with self._lock:
            if self.alive:
                return self
            self.stop_event.clear()
            self.started_at = time.time()
            self.finished_at = None
            self.last_error = None
            self.starts += 1
            self.thread = threading.Thread(target=self._run, name=self.name, daemon=self.daemon)
            self.thread.start()
        return self

    def _run(self) -> None:
        try:
            self._target(*self._args, **self._kwargs)
        except Exception as exc:  # noqa: BLE001 - recorded on the handle and logged
            self.last_error = f'{type(exc).__name__}: {exc}'[:300]
            log.exception('background service %s stopped with an error', self.name)
        finally:
            self.finished_at = time.time()

    def heartbeat(self) -> None:
        self.last_heartbeat = time.time()

    def wait(self, seconds: float) -> bool:
        """Sleep up to `seconds`; True as soon as the service is asked to stop."""
        return self.stop_event.wait(max(0.0, float(seconds)))

    def stop(self, timeout: float = 5.0) -> bool:
        """Set the stop event and join for up to `timeout` seconds. True once stopped."""
        self.stop_event.set()
        thread = self.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(max(0.0, float(timeout)))
        return not self.alive

    def describe(self) -> dict[str, Any]:
        return {
            'name': self.name,
            'alive': self.alive,
            'daemon': self.daemon,
            'starts': self.starts,
            'started_at': _iso(self.started_at),
            'finished_at': _iso(self.finished_at),
            'last_heartbeat': _iso(self.last_heartbeat),
            'last_error': self.last_error,
        }


def _executor_threads(executor: Executor) -> list[threading.Thread]:
    # ThreadPoolExecutor keeps its workers in `_threads`; other executors
    # have nothing to join.
    return list(getattr(executor, '_threads', None) or ())


class ThreadRegistry:
    """Every background service and executor the app runs, by name."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._services: dict[str, ServiceHandle] = {}
        self._executors: dict[str, Executor] = {}
        self._stopping = threading.Event()

    @property
    def stopping(self) -> bool:
        """True once stop_all() has begun. Long tasks check it and return early."""
        return self._stopping.is_set()

    def register(
        self,
        name: str,
        target: Callable[..., Any],
        *,
        daemon: bool = True,
        args: Iterable[Any] = (),
        kwargs: dict[str, Any] | None = None,
        stop_event: threading.Event | None = None,
    ) -> ServiceHandle:
        """The handle for `name`, created on first use; it is not started.

        A handle that is not running takes the new target and arguments, so
        a restart after a stop picks up new settings. A running one is
        returned unchanged.
        """
        with self._lock:
            handle = self._services.get(name)
            if handle is None:
                handle = ServiceHandle(name, target, args=args, kwargs=kwargs,
                                       daemon=daemon, stop_event=stop_event)
                self._services[name] = handle
            elif not handle.alive:
                handle._configure(target, args, kwargs, daemon)
                if stop_event is not None:
                    handle.stop_event = stop_event
            return handle

    def start(self, name: str, target: Callable[..., Any], **options: Any) -> ServiceHandle:
        """Register `name` and start it unless it already runs. Returns its handle.

        Once stop_all() has begun nothing new starts; the handle comes back
        unstarted.
        """
        handle = self.register(name, target, **options)
        if self.stopping:
            log.info('background service %s not started: shutdown in progress', name)
            return handle
        return handle.start()

    def get(self, name: str) -> ServiceHandle | None:
        with self._lock:
            return self._services.get(name)

    def is_running(self, name: str) -> bool:
        handle = self.get(name)
        return handle is not None and handle.alive

    def heartbeat(self, name: str) -> None:
        handle = self.get(name)
        if handle is not None:
            handle.heartbeat()

    def stop(self, name: str, timeout: float = 5.0) -> bool:
        """Stop one service. True when it is stopped (or was never registered)."""
        handle = self.get(name)
        return True if handle is None else handle.stop(timeout)

    def register_executor(self, name: str, executor: Executor) -> Executor:
        """Track a module-level executor so stop_all() shuts it down. Returns it.

        Registering again under the same name replaces the earlier entry
        (a rebuilt pool).
        """
        with self._lock:
            self._executors[name] = executor
        return executor

    def get_executor(self, name: str) -> Executor | None:
        with self._lock:
            return self._executors.get(name)

    def start_all(self) -> list[str]:
        """Start every registered service that is not running, in registration order."""
        with self._lock:
            handles = list(self._services.values())
        started = []
        for handle in handles:
            if self.stopping:
                break
            if not handle.alive:
                handle.start()
                started.append(handle.name)
        return started

    def alive_threads(self) -> list[str]:
        """Names of the registered threads still running: services, then executor workers."""
        with self._lock:
            handles = list(self._services.values())
            executors = list(self._executors.values())
        names = [h.name for h in handles if h.alive]
        for executor in executors:
            names.extend(t.name for t in _executor_threads(executor) if t.is_alive())
        return names

    def stop_all(self, timeout: float | None = None) -> list[str]:
        """Stop everything within one deadline. Returns the threads still running.

        Every stop event is set first, so the services wind down together,
        and every executor is shut down with cancel_futures=True. The joins
        then share the deadline, and anything still running is logged by
        name at WARNING.
        """
        budget = shutdown_timeout_seconds() if timeout is None else max(0.0, float(timeout))
        began = time.monotonic()
        deadline = began + budget
        self._stopping.set()
        with self._lock:
            handles = list(self._services.values())
            executors = list(self._executors.items())
        for handle in handles:
            handle.stop_event.set()
        for name, executor in executors:
            try:
                executor.shutdown(wait=False, cancel_futures=True)
            except Exception as exc:  # noqa: BLE001 - one executor must not block the rest
                log.warning('shutdown: executor %s did not shut down: %s: %s',
                            name, type(exc).__name__, exc)
        current = threading.current_thread()
        threads = [h.thread for h in handles if h.thread is not None]
        for _name, executor in executors:
            threads.extend(_executor_threads(executor))
        for thread in threads:
            if thread is not current and thread.is_alive():
                thread.join(max(0.0, deadline - time.monotonic()))
        survivors = self.alive_threads()
        elapsed = time.monotonic() - began
        if survivors:
            log.warning('shutdown: %d thread(s) still running after %.1f s: %s',
                        len(survivors), elapsed, ', '.join(survivors))
        else:
            log.info('shutdown: %d background services and %d executors stopped in %.1f s',
                     len(handles), len(executors), elapsed)
        return survivors

    def snapshot(self) -> dict[str, Any]:
        """Services and executors for /system/status."""
        with self._lock:
            handles = list(self._services.values())
            executors = list(self._executors.items())
        return {
            'enabled': background_enabled(),
            'stopping': self.stopping,
            'services': [h.describe() for h in handles],
            'executors': [
                {
                    'name': name,
                    'threads': sum(1 for t in _executor_threads(ex) if t.is_alive()),
                    'shut_down': bool(getattr(ex, '_shutdown', False)),
                }
                for name, ex in executors
            ],
        }


REGISTRY = ThreadRegistry()


def stopping() -> bool:
    """True once the app has begun shutting down."""
    return REGISTRY.stopping


def arm_exit_guard(
    seconds: float,
    *,
    reason: str = 'after its shutdown budget',
    exit_process: Callable[[int], Any] = os._exit,
) -> threading.Thread:
    """End the process `seconds` from now if it is still running then.

    The lifespan calls it when shutdown begins, with the whole budget, and
    again with a short delay once the final flushes are done if threads
    were still running. At exit Python waits for every non-daemon thread
    and joins every executor worker (daemon or not), so one worker stuck
    in a network call would otherwise keep the server alive after Ctrl+C.
    If the process exits normally first, this daemon thread dies with it.
    """
    def _guard() -> None:
        time.sleep(max(0.0, float(seconds)))
        me = threading.current_thread()
        running = {
            t.name for t in threading.enumerate()
            if t.is_alive() and not t.daemon
            and t is not me and t is not threading.main_thread()
        }
        running.update(REGISTRY.alive_threads())
        log.warning('shutdown: the process is still running %s; exiting now. '
                    'Threads still running: %s', reason, ', '.join(sorted(running)) or 'none')
        for handler in logging.getLogger().handlers:
            try:
                handler.flush()
            except (OSError, ValueError):  # a closed or broken stream this late is fine
                pass
        exit_process(0)

    guard = threading.Thread(target=_guard, name=EXIT_GUARD_THREAD_NAME, daemon=True)
    guard.start()
    return guard
