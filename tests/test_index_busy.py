"""Reads in the MCP server wait for an index update in another process.

ChromaDB is not safe for two processes using one index at once, and opening
or searching the index applies and saves logged changes, so a search during
an update elsewhere could hang or save a stale vector index over the update's.
The server and its worker therefore wait for the update lock to be free
(``index_generation.guard_reads``), and give up with a clear message.
"""

import os
import subprocess
import sys
import textwrap
import time

import pytest

from zotero_mcp import chroma_client, index_generation, semantic_search
from zotero_mcp.index_generation import IndexBusyError

_HOLDER = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from zotero_mcp import semantic_search
    path = Path(sys.argv[1])
    with semantic_search._acquire_update_lock(path) as acquired:
        print("held" if acquired else "busy", flush=True)
        sys.stdin.read()
    """
)


@pytest.fixture
def guarded(monkeypatch, tmp_path):
    monkeypatch.setattr(index_generation, "_reads_guarded", True)
    lock = tmp_path / "update.lock"
    monkeypatch.setattr(semantic_search, "_update_lock_path", lambda: lock)
    monkeypatch.setattr(chroma_client, "_UPDATE_POLL_SECONDS", 0.05)
    dropped = []
    monkeypatch.setattr(chroma_client, "drop_cached_system", lambda d: dropped.append(d) or True)
    return lock, dropped


def _hold(lock):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p))
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(lock)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env,
    )
    assert proc.stdout.readline().strip() == "held"
    return proc


def _release(proc):
    proc.stdin.close()
    proc.wait(timeout=30)


def test_nothing_running_reads_at_once(guarded):
    lock, dropped = guarded
    assert chroma_client.wait_for_update_elsewhere("db", timeout=5) is False
    assert dropped == []


def test_a_read_gives_up_with_the_reason_while_another_process_updates(guarded):
    lock, dropped = guarded
    holder = _hold(lock)
    try:
        started = time.monotonic()
        # A venv launcher on Windows runs Python as a child, so the pid is not holder.pid.
        with pytest.raises(IndexBusyError, match=r"pid \d+"):
            chroma_client.wait_for_update_elsewhere("db", timeout=0.5)
        assert time.monotonic() - started < 5
    finally:
        _release(holder)
    assert dropped == []


def test_a_read_waits_for_the_update_then_reloads(guarded):
    lock, dropped = guarded
    holder = _hold(lock)
    import threading

    threading.Timer(0.4, _release, args=(holder,)).start()
    assert chroma_client.wait_for_update_elsewhere("db", timeout=20) is True
    assert dropped == ["db"]


def test_a_released_lock_with_a_live_pid_in_it_does_not_block(guarded):
    lock, dropped = guarded
    holder = _hold(lock)
    _release(holder)
    # The file still names the last holder; a long-lived one could still run.
    lock.write_text(str(os.getppid()))
    assert chroma_client.wait_for_update_elsewhere("db", timeout=5) is False


def test_this_process_holding_the_lock_does_not_block(guarded):
    lock, dropped = guarded
    with semantic_search._acquire_update_lock(lock) as acquired:
        assert acquired
        assert chroma_client.wait_for_update_elsewhere("db", timeout=5) is False


def test_unguarded_processes_never_wait(guarded, monkeypatch):
    lock, dropped = guarded
    monkeypatch.setattr(index_generation, "_reads_guarded", False)
    holder = _hold(lock)
    try:
        assert chroma_client.wait_for_update_elsewhere("db", timeout=0.2) is False
    finally:
        _release(holder)


def test_the_server_and_its_worker_turn_the_guard_on(monkeypatch):
    from zotero_mcp import chroma_worker

    monkeypatch.setattr(index_generation, "_reads_guarded", False)
    monkeypatch.setattr(chroma_worker, "_enabled", False)
    chroma_worker.enable_worker_mode()
    assert index_generation.reads_guarded()


def test_opening_the_index_checks_first(monkeypatch, tmp_path):
    def busy(_persist, timeout=None):
        raise IndexBusyError("busy")

    monkeypatch.setattr(chroma_client, "wait_for_update_elsewhere", busy)
    with pytest.raises(IndexBusyError):
        chroma_client.ChromaClient(persist_directory=str(tmp_path / "db"))
