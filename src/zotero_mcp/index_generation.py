"""Tell a running server that another process changed the semantic index.

ChromaDB caches one "system" per index directory in each process, and with it
the vector index it loaded from disk. Vectors that another process adds later
(the startup update, which runs in its own process, or a manual
``zotero-mcp update-db``) reach the SQLite store, so counts go up, but they
are not in the cached vector index: searches in the server miss them until it
restarts.

Every process that changes the index therefore records a new *generation* in
a small file beside it: its pid and a timestamp. Before opening the index, a
process compares that file with the generation it saw last. When another
process has written since, it drops ChromaDB's cached system for that
directory, and the next client loads the index afresh. Its own writes never
cause a reload, because its cached index already has them.

Standard library only, so the server can import it without ChromaDB.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

#: Index directory (absolute) -> generation this process last saw.
_seen: dict[str, str] = {}

#: Whether this process waits for another process's index update before it
#: reads the index (the MCP server and its search worker; see
#: :func:`guard_reads`).
_reads_guarded = False


class IndexBusyError(RuntimeError):
    """Another process is updating the index; reading it now could damage it."""


def guard_reads() -> None:
    """Make this process wait for another process's index update before it reads.

    ChromaDB is not safe for two processes using one index directory at once,
    and a read is not read-only: opening or searching the index applies the
    logged changes it has not seen to the vector index, and saves it. While an
    update in another process writes, a search in the server could therefore
    hang, or save a vector index that is out of date over the update's. The
    MCP server and its search worker call this at startup; an update itself
    and the command-line tools do not, since they take the update lock.
    """
    global _reads_guarded
    _reads_guarded = True


def reads_guarded() -> bool:
    return _reads_guarded


def generation_path(persist_directory: str | os.PathLike) -> Path:
    """The generation file for an index directory: ``<dir>.generation`` beside it."""
    path = Path(persist_directory)
    return path.with_name(path.name + ".generation")


def _read(persist_directory: str | os.PathLike) -> str:
    try:
        return generation_path(persist_directory).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def mark_index_changed(persist_directory: str | os.PathLike) -> None:
    """Record that this process has just changed the index. Never raises."""
    target = generation_path(persist_directory)
    value = f"{os.getpid()} {time.time_ns()}"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f"{target.name}.{os.getpid()}.tmp")
        tmp.write_text(value, encoding="utf-8")
        os.replace(tmp, target)
    except OSError:
        return
    _seen[os.path.abspath(persist_directory)] = value


def changed_elsewhere(persist_directory: str | os.PathLike) -> bool:
    """Whether another process changed the index since this process last looked.

    The first call for a directory only records its generation: nothing of it
    can be cached in this process yet.
    """
    key = os.path.abspath(persist_directory)
    current = _read(persist_directory)
    previous = _seen.get(key)
    _seen[key] = current
    if previous is None or current == previous:
        return False
    writer = current.split(" ", 1)[0] if current else ""
    return writer != str(os.getpid())


def refresh_if_changed_elsewhere(persist_directory: str | os.PathLike) -> bool:
    """Drop ChromaDB's cached system for the directory if another process wrote.

    The cached system is only removed from ChromaDB's registry, not stopped,
    so a search still running on it in another thread finishes normally; the
    next client builds a new one from disk. Returns True when it dropped one.
    """
    if not changed_elsewhere(persist_directory):
        return False
    return drop_cached_system(persist_directory)


def drop_cached_system(persist_directory: str | os.PathLike) -> bool:
    """Remove ChromaDB's cached system for the directory from its registry.

    Also used when a search fails with ChromaDB's "Error finding id": another
    process is writing the index right now (an update has not finished, so it
    has not recorded a new generation yet) and this process's cached vector
    index no longer matches the stored records.
    """
    try:
        from chromadb.api.shared_system_client import SharedSystemClient
    except Exception:
        return False
    key = os.path.abspath(persist_directory)
    dropped = False
    systems = SharedSystemClient._identifier_to_system
    for identifier in list(systems):
        try:
            same = os.path.abspath(identifier) == key
        except Exception:
            same = False
        if same:
            systems.pop(identifier, None)
            dropped = True
    return dropped
