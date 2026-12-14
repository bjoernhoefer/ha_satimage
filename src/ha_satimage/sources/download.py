"""Bounded execution of EUMETSAT downloads in a child process."""

from __future__ import annotations

import multiprocessing
import os
import threading
import time

from ha_satimage.sources import NoNewData, RenderError, get_source

DOWNLOAD_TIMEOUT_SECONDS = 10 * 60
REQUEST_CONNECT_TIMEOUT_SECONDS = 15
REQUEST_READ_TIMEOUT_SECONDS = 60
REQUEST_RETRIES = 2
WATCHDOG_INTERVAL_SECONDS = 0.2

_context_lock = threading.Lock()
_contexts: dict[str, object] = {}


def start_method() -> str:
    method = os.environ.get("HA_SATIMAGE_DOWNLOAD_START_METHOD", "forkserver").strip()
    if method not in multiprocessing.get_all_start_methods():
        return "spawn"
    return method


def _context():
    method = start_method()
    with _context_lock:
        context = _contexts.get(method)
        if context is None:
            context = multiprocessing.get_context(method)
            _contexts[method] = context
        return context


def _bound_eumdac_requests() -> None:
    """Set hard per-request bounds; eumdac otherwise uses no socket timeout."""
    try:
        from eumdac import request as eumdac_request
    except ImportError:  # Tests may provide a deliberately small fake eumdac.
        return

    original = eumdac_request._request

    def bounded(method, url, max_retries=None, backoff_factor=None, **kwargs):
        kwargs.setdefault(
            "timeout",
            (REQUEST_CONNECT_TIMEOUT_SECONDS, REQUEST_READ_TIMEOUT_SECONDS),
        )
        if max_retries is None:
            max_retries = REQUEST_RETRIES
        return original(
            method,
            url,
            max_retries=max_retries,
            backoff_factor=backoff_factor,
            **kwargs,
        )

    eumdac_request._request = bounded


def _worker(driver, entry, config, connection) -> None:
    _bound_eumdac_requests()
    try:
        sensing = get_source(driver).fetch(entry, config)
        connection.send(("ok", sensing))
    except NoNewData as exc:
        connection.send(("no_new_data", str(exc)))
    except Exception as exc:  # noqa: BLE001 - failures are reported to the parent
        connection.send(("error", str(exc)))
    finally:
        connection.close()


def fetch_in_subprocess(
    driver: str,
    entry,
    config,
    timeout: float = DOWNLOAD_TIMEOUT_SECONDS,
):
    """Fetch a capture with a killable total deadline.

    A blocked thread cannot be cancelled safely and would permanently occupy
    APScheduler's ``max_instances=1`` slot. The child also isolates eumdac
    request state from the web server.
    """
    context = _context()
    parent, child = context.Pipe(duplex=False)
    process = context.Process(
        target=_worker,
        args=(driver, entry, config, child),
        daemon=True,
    )
    started = time.monotonic()
    process_started = False
    try:
        process.start()
        process_started = True
        child.close()
        while not parent.poll(WATCHDOG_INTERVAL_SECONDS):
            if not process.is_alive():
                break
            if time.monotonic() - started > timeout:
                process.kill()
                raise RenderError(
                    f"Download of source {getattr(entry, 'id', driver)} timed out "
                    f"after {timeout:.0f}s"
                )
        if parent.poll():
            status, payload = parent.recv()
        else:
            process.join(timeout=1)
            raise RenderError(
                f"Download process for source {getattr(entry, 'id', driver)} exited "
                f"without a result (exit code {process.exitcode})"
            )
        if status == "no_new_data":
            raise NoNewData(payload)
        if status == "error":
            raise RenderError(payload)
        return payload
    finally:
        if process_started:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
                process.join()
        parent.close()
