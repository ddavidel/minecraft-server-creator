"""
Safety net against orphan Java processes (FR-006, SC-005) and ports left open on
the router.

The normal exit path stops the servers from the UI (confirm -> ``stop_all`` ->
telemetry -> bridge shutdown). These helpers cover abnormal exits: interpreter
exit (``atexit``) and anything that skips the UI path. They block, so they must
not run in the bridge thread.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine
from typing import Any

import psutil

from mcsc_gui.config import settings as mcssettings
from mcsc_gui.core import port_mapping
from mcsc_gui.core import server_manager as sm
from mcsc_gui.core.async_bridge import AsyncBridge

logger = logging.getLogger(__name__)


def kill_server_processes() -> int:
    """Kill the process tree of every active server. Returns how many were killed."""
    killed = 0
    for server in sm.manager.active_servers:
        pid = server.pid
        if pid is None:
            continue
        try:
            root = psutil.Process(pid)
            processes = [*root.children(recursive=True), root]
        except psutil.NoSuchProcess:
            continue
        for process in processes:
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        psutil.wait_procs(processes, timeout=5)
        logger.warning(f"Killed server {server.id} (pid {pid})")
        killed += 1
    return killed


def _submit(bridge: AsyncBridge | None, make_coro: Callable[[], Coroutine[Any, Any, Any]],
            timeout: float) -> bool:
    """Run a coroutine in the bridge and wait for it. False if it can't run or fails."""
    if bridge is None or not bridge.is_running or bridge.in_bridge_thread():
        return False
    try:
        bridge.submit(make_coro()).result(timeout)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.error(f"Graceful emergency stop failed: {e!r}")
        return False
    return True


def emergency_stop(bridge: AsyncBridge | None, timeout: float | None = None) -> None:
    """Synchronously stop every active server; kill them if that's not possible. Their
    ports are closed on the router too (if it can't be done now, they expire)."""
    sm.begin_quit()
    if sm.any_server_active():
        if timeout is None:
            timeout = mcssettings.SERVER_STOP_TIMEOUT + mcssettings.PORT_CLOSE_TIMEOUT + 5
        logger.warning("Emergency stop of the running servers")
        _submit(bridge, sm.stop_all_servers, timeout)
        if sm.any_server_active():
            kill_server_processes()
    if sm.ports_open():
        logger.warning("Closing the ports still open on the router")
        _submit(bridge, port_mapping.close_all, mcssettings.PORT_CLOSE_TIMEOUT + 2)
