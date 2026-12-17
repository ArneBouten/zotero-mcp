"""Compact the semantic index beside the one in use, and put it in place at the next start.

ChromaDB's vector index (hnswlib) never reuses the slot of a vector that was
deleted or replaced: it only marks it. After the 0.18 migration gave 5,774
items new ids, the passage index held 1,019,192 slots for 416,348 passages,
11.8 GB on disk and in memory instead of about 5. ``db-rebuild-vectors``
compacts, but it copies the whole index first (22 GB), loads the old graph
into memory (17 GB committed), holds the update lock for an hour, starts over
when it is stopped, and cannot swap folders while Claude Desktop's server has
them open.

This module builds the compacted index without any of that:

* Vectors are read straight from ``data_level0.bin`` in small batches, each
  under the update lock for a moment only (searches wait for that lock, and
  give up after 20 s), plus the ones still waiting in ChromaDB's log. Text and
  metadata come from SQLite, read-only. Nothing is copied and the old graph is
  never loaded.
* The new index grows in ``chroma_db.next`` in a fixed shuffled order (see
  ``index_repair.rebuild_vector_index`` for why shuffled). It can be stopped
  at any time: the next run adds only what is missing, and copies again any
  record that changed in the index since (by ChromaDB's sequence number) or
  drops it when it was deleted.
* When complete and checked it holds ``READY.json``. :func:`adopt_next` puts it
  in place under the update lock, after a last catch-up, in a process that has
  not opened the index: the background update at the next server start. A
  server that has the index open is never disturbed; the swap simply waits.
* :func:`maybe_start` starts a build in the background after an update when
  the index is fragmented, at most once a day and only when the disk and
  memory have room for it.

An item whose vector cannot be read is left out whole, as by the repair
rebuild; the next update indexes it again from its text (with the embedding
store on, without new API calls).
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import random
import shutil
import sqlite3
import struct
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from zotero_mcp.index_repair import (
    _DELETE_MARK,
    _HEADER,
    REBUILD_HNSW,
    IndexRepairError,
    _item_key,
    _seq_id,
    _vector_segment_dir,
    index_collections,
    load_index_metadata,
)

Progress = Callable[[str], None]

NEXT_DIR = "chroma_db.next"
READY_FILE = "READY.json"
STATE_FILE = "compact-state.json"
BACKUP_PREFIX = "chroma_db-before-rebuild-"
BUILD_LOCK = "compact.lock"
LAST_START = "compact-last-start.json"
#: Written by index_migrate_beside while it migrates a copy; no automatic build meanwhile.
MIGRATION_MARKER = "migrate-beside.json"

#: Start a background build when the index holds this many slots per live record.
FRAGMENTATION_LIMIT = 1.5
#: At most one automatic start per this many hours.
AUTO_INTERVAL_HOURS = 24
#: Records per batch; one batch's vectors are read under the update lock.
BATCH = 500
#: How long one batch waits for an update that holds the lock.
LOCK_WAIT_SECONDS = 6 * 3600
#: A build runs in the background: after each batch it pauses this many times as
#: long as the batch took (1.0: busy half the time). ZOTERO_MCP_COMPACT_PACE overrides.
PACE = 1.0
#: Cores a build may use (ChromaDB 1.5 ignores its own num_threads setting, so
#: the process is pinned to them). ZOTERO_MCP_COMPACT_CORES overrides.
CORES = 2

_ADD, _UPDATE, _UPSERT, _DELETE = 0, 1, 2, 3

#: Set for the child that adopt_next runs while it holds both locks itself.
_PARENT_HOLDS = "ZOTERO_MCP_COMPACT_LOCKS_HELD"


class CompactError(RuntimeError):
    """The compacted index could not be built or put in place."""


class Stopped(Exception):
    """A build stopped on request (``stop_after``); run it again to continue."""


# --- locks ---------------------------------------------------------------------


def _update_lock_path(base: Path) -> Path:
    return base / "update.lock"


@contextmanager
def _update_lock(base: Path, wait_seconds: float = LOCK_WAIT_SECONDS):
    """Hold zotero-mcp's update lock; wait for it while an update runs."""
    from zotero_mcp.semantic_search import _acquire_update_lock

    if os.environ.get(_PARENT_HOLDS) == "1":  # adopt_next holds it for this child
        yield
        return
    started = time.monotonic()
    while True:
        with _acquire_update_lock(_update_lock_path(base)) as acquired:
            if acquired:
                yield
                return
        if time.monotonic() - started > wait_seconds:
            raise CompactError("An index update kept the update lock for too long")
        time.sleep(2)


@contextmanager
def _build_lock(base: Path):
    """One build at a time per index; yields False when another one runs."""
    from zotero_mcp.semantic_search import _try_lock, _unlock

    if os.environ.get(_PARENT_HOLDS) == "1":
        yield True
        return
    path = base / BUILD_LOCK
    fd = open(path, "a")
    try:
        if not _try_lock(fd):
            yield False
            return
        try:
            yield True
        finally:
            _unlock(fd)
    finally:
        fd.close()


# --- staying in the background -------------------------------------------------


def _setting(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def background_mode() -> None:
    """Keep this process out of the way: idle CPU priority, low memory priority, :data:`CORES` cores.

    A compaction takes an hour or more and nobody waits for it, so it should
    never slow down what Arne is doing. Not Windows' full background mode:
    that gives memory the lowest priority, so Windows kept taking the new
    index's pages away while it was being built (21 MB in memory on the
    laptop) and the build slowed to 3 records a second. On other systems:
    lowest nice value and the same cores.
    """
    total = os.cpu_count() or 1
    cores = min(total, max(1, int(_setting("ZOTERO_MCP_COMPACT_CORES", CORES))))
    mask = ((1 << cores) - 1) << (total - cores)
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # Handles are pointer-sized: without these types ctypes passes a
            # 32-bit int and both calls fail without a word.
            kernel32.GetCurrentProcess.restype = ctypes.c_void_p
            kernel32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            kernel32.SetProcessAffinityMask.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
            kernel32.SetProcessInformation.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32
            ]
            handle = kernel32.GetCurrentProcess()
            kernel32.SetPriorityClass(handle, 0x00000040)  # IDLE_PRIORITY_CLASS
            # ProcessMemoryPriority (0) = MEMORY_PRIORITY_LOW (2): its pages go
            # before those of programs in use, but not at the first squeeze.
            priority = ctypes.c_ulong(2)
            kernel32.SetProcessInformation(handle, 0, ctypes.byref(priority), ctypes.sizeof(priority))
            if cores < total and total <= 64:
                kernel32.SetProcessAffinityMask(handle, mask)
        else:
            os.nice(19)
            if cores < total and hasattr(os, "sched_setaffinity"):
                os.sched_setaffinity(0, {i for i in range(total) if mask >> i & 1})
    except Exception:
        pass


# --- reading the live index ----------------------------------------------------


@dataclass
class _Segment:
    """What a build needs to know about one collection's vector segment."""

    name: str
    segment_id: str
    segment_dir: Path
    dimension: int
    saved_seq: int = 0
    id_to_label: dict | None = None
    #: hnswlib label -> element number in data_level0.bin, live elements only.
    element_of: dict | None = None
    per_element: int = 0
    offset_data: int = 0
    stamp: tuple = ()


def _stamp(segment_dir: Path) -> tuple:
    out = []
    for name in ("header.bin", "data_level0.bin", "index_metadata.pickle"):
        try:
            st = (segment_dir / name).stat()
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=30)


def _load_segment(chroma_dir: Path, name: str, lock: Callable) -> _Segment:
    """Map every live hnswlib label to its element, under the update lock.

    hnswlib never moves an element: a vector keeps its place until the index
    is rebuilt, and new ones are appended. The map stays valid while the
    index grows; records added after it was made come from ChromaDB's log or,
    once saved, from a fresh map (see :func:`_copy_collection`).
    """
    with lock():
        db = _open_ro(chroma_dir / "chroma.sqlite3")
        try:
            segment_id, segment_dir = _vector_segment_dir(chroma_dir, db, name)
            row = db.execute("select dimension from collections where name = ?", (name,)).fetchone()
            saved = db.execute("select seq_id from max_seq_id where segment_id = ?", (segment_id,)).fetchone()
        finally:
            db.close()
        seg = _Segment(name, segment_id, segment_dir, int(row[0] or 0) if row else 0,
                       _seq_id(saved[0]) if saved else 0)
        header_path = segment_dir / "header.bin"
        seg.id_to_label, seg.element_of = {}, {}
        seg.stamp = _stamp(segment_dir)
        if not header_path.exists() or not (segment_dir / "index_metadata.pickle").exists():
            return seg  # never saved whole: every vector is still in the log
        header = header_path.read_bytes()
        (version, off_level0, _max, count, per_element, label_offset, offset_data,
         *_rest) = _HEADER.unpack_from(header)
        if version != 1:
            raise CompactError(f"Unsupported hnswlib index version {version} in {header_path}")
        seg.per_element, seg.offset_data = per_element, offset_data
        meta = load_index_metadata(segment_dir / "index_metadata.pickle")
        if not meta.complete:
            raise CompactError(
                f"The id map of {name} was cut short; run zotero-mcp db-rebuild-vectors to repair it"
            )
        seg.id_to_label = dict(meta.id_to_label)
        seen: dict[int, int] = {}
        doubled: set[int] = set()
        chunk = max(1, (64 * 1024 * 1024) // per_element)
        with open(segment_dir / "data_level0.bin", "rb") as f:
            for start in range(0, count, chunk):
                n = min(chunk, count - start)
                f.seek(start * per_element)
                block = f.read(n * per_element)
                if len(block) < n * per_element:
                    raise CompactError(f"{segment_dir / 'data_level0.bin'} is shorter than its header says")
                for i in range(n):
                    at = i * per_element
                    if block[at + off_level0 + 2] & _DELETE_MARK:
                        continue
                    label = struct.unpack_from("<Q", block, at + label_offset)[0]
                    if label in seen:
                        doubled.add(label)
                    seen[label] = start + i
        for label in doubled:  # two elements, one label: trust neither (see index_repair)
            seen.pop(label, None)
        seg.element_of = seen
        if seg.dimension and seg.offset_data + 4 * seg.dimension > per_element:
            raise CompactError(f"Vectors of {seg.dimension} dimensions do not fit {segment_dir}")
    return seg


def _source_rows(chroma_dir: Path, name: str) -> dict[str, tuple[int, int]]:
    """Every record of a collection: id -> (sequence number, SQLite row id)."""
    db = _open_ro(chroma_dir / "chroma.sqlite3")
    try:
        rows = db.execute(
            """
            SELECT e.embedding_id, e.seq_id, e.id FROM embeddings e
            JOIN segments s ON e.segment_id = s.id
            JOIN collections c ON s.collection = c.id
            WHERE c.name = ? AND s.scope = 'METADATA'
            """,
            (name,),
        ).fetchall()
    finally:
        db.close()
    return {doc_id: (_seq_id(seq), rowid) for doc_id, seq, rowid in rows}


def _source_records(chroma_dir: Path, name: str) -> dict[str, int]:
    """Every record of a collection with its sequence number, from SQLite."""
    return {doc_id: seq for doc_id, (seq, _rowid) in _source_rows(chroma_dir, name).items()}


def _logged_vectors(chroma_dir: Path, seg: _Segment) -> dict[str, bytes | None]:
    """Vectors written after the segment was last saved: id -> float32 bytes, None if deleted."""
    db = _open_ro(chroma_dir / "chroma.sqlite3")
    try:
        cid = db.execute(
            "select c.id from collections c join segments s on s.collection = c.id where s.id = ?",
            (seg.segment_id,),
        ).fetchone()
        if not cid:
            return {}
        rows = db.execute(
            "select operation, id, vector, encoding from embeddings_queue "
            "where seq_id > ? and topic like ? order by seq_id",
            (seg.saved_seq, f"%{cid[0]}"),
        ).fetchall()
    finally:
        db.close()
    out: dict[str, bytes | None] = {}
    for op, doc_id, vector, encoding in rows:
        if op == _DELETE:
            out[doc_id] = None
        elif vector is not None and (encoding or "FLOAT32").upper() == "FLOAT32":
            out[doc_id] = bytes(vector)
    return out


def _read_fields(chroma_dir: Path, rows: dict[str, int]) -> dict[str, tuple[str | None, dict]]:
    """Document and metadata of records given as id -> SQLite row id, with their stored types.

    By row id, the primary key of ``embedding_metadata``: looking records up
    by their document id instead took 44 s per 500 on a 400,000-record index.
    """
    ids = list(rows)
    found: dict[str, tuple[str | None, dict]] = {i: (None, {}) for i in ids}
    by_row = {rowid: doc_id for doc_id, rowid in rows.items()}
    db = _open_ro(chroma_dir / "chroma.sqlite3")
    try:
        for start in range(0, len(ids), 400):
            part = [rows[i] for i in ids[start:start + 400]]
            marks = ",".join("?" * len(part))
            fetched = db.execute(
                f"""
                SELECT m.id, m.key, m.string_value, m.int_value, m.float_value, m.bool_value
                FROM embedding_metadata m WHERE m.id IN ({marks})
                """,
                part,
            ).fetchall()
            for rowid, key, s, i, f, b in fetched:
                doc_id = by_row[rowid]
                doc, meta = found[doc_id]
                if key == "chroma:document":
                    found[doc_id] = (s, meta)
                    continue
                if key.startswith("chroma:"):
                    continue
                if s is not None:
                    meta[key] = s
                elif b is not None:
                    meta[key] = bool(b)
                elif i is not None:
                    meta[key] = int(i)
                elif f is not None:
                    meta[key] = float(f)
    finally:
        db.close()
    return found


def _read_vectors(seg: _Segment, lock: Callable, ids: list[str]) -> tuple[dict[str, bytes], list[str]]:
    """Vectors of ids from data_level0.bin, read under the update lock.

    Returns the vectors read and the ids with none in the file (added after
    the map was made, or never saved). Raises :class:`_Moved` when the file
    was rewritten under the read, so the caller makes a fresh map.
    """
    wanted = []
    missing = []
    for doc_id in ids:
        label = seg.id_to_label.get(doc_id)
        element = seg.element_of.get(label) if label is not None else None
        if element is None:
            missing.append(doc_id)
        else:
            wanted.append((element, doc_id))
    wanted.sort()
    out: dict[str, bytes] = {}
    if not wanted:
        return out, missing
    size = 4 * seg.dimension
    with lock():
        if _stamp(seg.segment_dir) != seg.stamp:
            raise _Moved()
        with open(seg.segment_dir / "data_level0.bin", "rb") as f:
            for element, doc_id in wanted:
                f.seek(element * seg.per_element + seg.offset_data)
                out[doc_id] = f.read(size)
        if _stamp(seg.segment_dir) != seg.stamp:
            raise _Moved()
    return out, missing


class _Moved(Exception):
    """The vector file was saved again while it was being read."""


# --- building -----------------------------------------------------------------


def _floats(raw: bytes) -> list[float]:
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


def _paginated_ids(collection: Any) -> set[str]:
    ids: set[str] = set()
    offset = 0
    while True:
        page = collection.get(include=[], limit=10000, offset=offset)["ids"]
        if not page:
            return ids
        ids.update(page)
        offset += len(page)


def _load_state(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _copy_collection(
    chroma_dir: Path, lock: Callable, dst: Any, name: str, state: dict,
    progress: Progress, stop_after: int | None, budget: list[int],
) -> dict:
    """Bring one collection of the next index up to date with the live one."""
    seg = _load_segment(chroma_dir, name, lock)
    source_rows = _source_rows(chroma_dir, name)
    source = {doc_id: seq for doc_id, (seq, _rowid) in source_rows.items()}
    top = max(source.values(), default=0)
    # Records copied in an earlier run are current unless their sequence number
    # passed the one the index had when that run started.
    first = state.setdefault("first_seq", {}).setdefault(name, top)
    synced = int(state.get("synced_seq", {}).get(name, first))
    have = _paginated_ids(dst)

    gone = sorted(have - source.keys())
    changed = sorted(i for i in have & source.keys() if source[i] > synced)
    for start in range(0, len(gone) + len(changed), BATCH):
        part = (gone + changed)[start:start + BATCH]
        dst.delete(ids=part)
    have -= set(gone) | set(changed)
    todo = [i for i in source if i not in have]
    random.Random(int(state.get("seed", 0))).shuffle(todo)
    if gone or changed:
        progress(f"  {name}: {len(gone)} record(s) gone and {len(changed)} changed since the last run")
    progress(f"  {name}: {len(have)} of {len(source)} records already in the new index, {len(todo)} to copy")

    logged = _logged_vectors(chroma_dir, seg)
    unreadable: set[str] = set()
    done = 0
    # The catch-up adopt_next runs holds the update lock: no pauses there.
    pace = 0.0 if os.environ.get(_PARENT_HOLDS) == "1" else max(0.0, _setting("ZOTERO_MCP_COMPACT_PACE", PACE))
    for start in range(0, len(todo), BATCH):
        batch_started = time.monotonic()
        part = todo[start:start + BATCH]
        vectors: dict[str, bytes] = {}
        rest = []
        for doc_id in part:
            if doc_id in logged:
                if logged[doc_id] is not None:
                    vectors[doc_id] = logged[doc_id]
            else:
                rest.append(doc_id)
        def read(ids: list[str]) -> tuple[dict[str, bytes], list[str]]:
            nonlocal seg, logged
            for _attempt in range(5):
                try:
                    return _read_vectors(seg, lock, ids)
                except _Moved:
                    progress("  the index was saved during a read; mapping it again")
                    seg = _load_segment(chroma_dir, name, lock)
                    logged = _logged_vectors(chroma_dir, seg)
            raise CompactError("The index kept changing while it was read")

        got, missing = read(rest)
        vectors.update(got)
        if missing:
            # Saved after the map was made: one fresh map, then give up on them.
            seg = _load_segment(chroma_dir, name, lock)
            logged = _logged_vectors(chroma_dir, seg)
            vectors.update({i: logged[i] for i in missing if logged.get(i) is not None})
            again = [i for i in missing if i not in logged]
            if again:
                got, still = read(again)
                vectors.update(got)
                unreadable.update(still)
        ids = [i for i in part if i in vectors]
        if ids:
            fields = _read_fields(chroma_dir, {i: source_rows[i][1] for i in ids})
            dst.add(
                ids=ids,
                embeddings=[_floats(vectors[i]) for i in ids],
                documents=[fields[i][0] for i in ids],
                metadatas=[fields[i][1] or None for i in ids],
            )
        done += len(ids)
        budget[0] += len(ids)
        if pace:
            time.sleep(min(60.0, (time.monotonic() - batch_started) * pace))
        if (start // BATCH) % 20 == 0:
            progress(f"  {name}: {done} of {len(todo)} copied")
        if stop_after is not None and budget[0] >= stop_after:
            raise Stopped()

    # An item with an unreadable record is left out whole (see module doc).
    left_out = sorted({_item_key(i) for i in unreadable})
    if left_out:
        drop = [i for i in _paginated_ids(dst) if _item_key(i) in set(left_out)]
        for start in range(0, len(drop), BATCH):
            dst.delete(ids=drop[start:start + BATCH])
    state.setdefault("synced_seq", {})[name] = top
    left = set(left_out)
    expected = sum(1 for i in source if _item_key(i) not in left)
    return {"records": len(source), "expected": expected, "copied": done, "left_out_items": left_out}


def build_next(
    base: str | os.PathLike | None = None,
    collection: str = "zotero_library",
    progress: Progress = print,
    stop_after: int | None = None,
    seed: int | None = None,
    source: str | os.PathLike | None = None,
    target: str | os.PathLike | None = None,
    kind: str = "compact",
) -> dict:
    """Build or bring up to date a compacted copy of an index: by default ``chroma_db.next`` of the live one.

    Safe to stop at any point and to run again; also safe while servers use
    the live index. Returns a summary; ``ready`` is True when the new index is
    complete and checked. Raises :class:`Stopped` after ``stop_after`` records
    (used by tests). ``source`` and ``target`` name other folders, as
    ``index_migrate_beside`` does; a source other than the live index is
    nobody else's, so it is read without the update lock. ``kind`` is written
    to ``READY.json`` (see :func:`adopt_next`).
    """
    import chromadb
    from chromadb.config import Settings

    base = Path(base) if base else Path.home() / ".config" / "zotero-mcp"
    live = source is None or Path(source).resolve() == (base / "chroma_db").resolve()
    chroma_dir = Path(source) if source else base / "chroma_db"
    target = Path(target) if target else base / NEXT_DIR
    lock = (lambda: _update_lock(base)) if live else nullcontext
    if not (chroma_dir / "chroma.sqlite3").exists():
        raise CompactError(f"No index at {chroma_dir}")
    target.mkdir(parents=True, exist_ok=True)
    state_path = target / STATE_FILE
    state = _load_state(state_path)
    state.setdefault("seed", seed if seed is not None else random.randrange(1 << 30))
    state.setdefault("started", _dt.datetime.now().isoformat(timespec="seconds"))
    (target / READY_FILE).unlink(missing_ok=True)
    _save_state(state_path, state)

    names = index_collections(chroma_dir, collection) or [collection]
    client = chromadb.PersistentClient(
        path=str(target), settings=Settings(anonymized_telemetry=False, allow_reset=False)
    )
    started = time.monotonic()
    budget = [0]
    summary: dict[str, Any] = {"collections": {}, "left_out_items": [], "counts": {}}
    for name in names:
        dst = client.get_or_create_collection(
            name, embedding_function=None, configuration={"hnsw": dict(REBUILD_HNSW)}
        )
        try:
            result = _copy_collection(chroma_dir, lock, dst, name, state, progress, stop_after, budget)
        finally:
            _save_state(state_path, state)
        summary["collections"][name] = result
        summary["left_out_items"] += result["left_out_items"]
        summary["counts"][name] = result["expected"]
        if dst.count() != result["expected"]:
            raise CompactError(
                f"{name}: the new index holds {dst.count()} records, expected {result['expected']}"
            )
        probe = dst.get(limit=1, include=["embeddings"])
        if probe["ids"]:
            dst.query(query_embeddings=[list(probe["embeddings"][0])], n_results=1, include=[])
    del client

    summary["minutes"] = round((time.monotonic() - started) / 60, 1)
    summary["ready"] = True
    ready = {
        "kind": kind,
        "finished": _dt.datetime.now().isoformat(timespec="seconds"),
        "synced_seq": state.get("synced_seq", {}),
        "counts": summary["counts"],
        "left_out_items": summary["left_out_items"],
    }
    (target / READY_FILE).write_text(json.dumps(ready, indent=1), encoding="utf-8")
    return summary


# --- putting it in place ---------------------------------------------------------


def _run_child(base: Path, *args: str, timeout: float | None = None) -> int:
    """Run this module in a child, so ChromaDB's open files close before a swap."""
    env = dict(os.environ, **{_PARENT_HOLDS: "1"})
    return subprocess.run(
        [sys.executable, "-m", "zotero_mcp.index_compact", *args, "--base", str(base)],
        stdin=subprocess.DEVNULL, timeout=timeout, env=env,
    ).returncode


def verify_next(target: str | os.PathLike, collection: str = "zotero_library") -> str | None:
    """Check a finished index just before it goes in place; None when it is sound, else why not.

    Reads SQLite and the vector headers only. Every collection must hold the
    records ``READY.json`` says the build wrote (after the last catch-up), and
    its vector index few slots beyond its records: only the catch-up's
    replaced records leave any.
    """
    target = Path(target)
    ready = _load_state(target / READY_FILE)
    counts = ready.get("counts")
    if not counts:
        return "it does not say how many records it holds (built by an older version)"
    try:
        found = {name: len(_source_records(target, name)) for name in counts}
        frag = fragmentation(target, collection)
    except Exception as e:  # unreadable SQLite or headers
        return f"it cannot be read ({e})"
    for name, expected in counts.items():
        if found[name] != expected:
            return f"{name} holds {found[name]} records, the build wrote {expected}"
    if frag.slots > frag.live * 1.2:
        return f"its vector index has {frag.slots} slots for {frag.live} records"
    return None


def adopt_next(base: str | os.PathLike | None = None, progress: Progress = print) -> bool:
    """Put a finished ``chroma_db.next`` in place; False when there is none or it must wait.

    Call it from a process that has not opened the index. Under the update
    lock it first catches up with whatever changed since the build finished
    (in a child process), then renames the folders. When a server has the
    live index open, Windows refuses the rename: nothing changes and the next
    start tries again. The old index is kept as ``chroma_db-before-rebuild-
    <time>``; older such copies are removed, the newest stays.
    """
    from zotero_mcp.index_generation import mark_index_changed

    base = Path(base) if base else Path.home() / ".config" / "zotero-mcp"
    chroma_dir, target = base / "chroma_db", base / NEXT_DIR
    if not (target / READY_FILE).exists():
        return False
    with _build_lock(base) as mine:
        if not mine:
            return False
        try:
            lock = _update_lock(base, wait_seconds=60)
            lock.__enter__()
        except CompactError:
            return False
        try:
            kind = _load_state(target / READY_FILE).get("kind", "compact")
            # A compacted copy catches up with the live index record by record. A
            # migrated one has another layout, so it cannot: the update after the
            # swap brings it up to date with Zotero instead (see index_migrate_beside).
            if kind != "migration" and (
                _run_child(base, "build", "--quiet") != 0 or not (target / READY_FILE).exists()
            ):
                progress("The compacted index could not be brought up to date; keeping the current one.")
                return False
            problem = verify_next(target)
            if problem:
                progress(f"The new index failed its last check: {problem}; keeping the current one.")
                return False
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            old = base / f"{BACKUP_PREFIX}{stamp}"
            try:
                os.replace(chroma_dir, old)
            except OSError:
                progress("The index is open in another process; the compacted one goes in at the next start.")
                return False
            try:
                os.replace(target, chroma_dir)
            except OSError as e:
                os.replace(old, chroma_dir)
                progress(f"Could not put the compacted index in place ({e}); kept the current one.")
                return False
            for name in (READY_FILE, STATE_FILE):
                (chroma_dir / name).unlink(missing_ok=True)
            mark_index_changed(chroma_dir)
        finally:
            lock.__exit__(None, None, None)
    for stale in sorted(base.glob(f"{BACKUP_PREFIX}*"))[:-1]:
        shutil.rmtree(stale, ignore_errors=True)
    (base / MIGRATION_MARKER).unlink(missing_ok=True)
    what = "Migrated" if kind == "migration" else "Compacted"
    progress(f"{what} index in place; the previous one is kept as {old.name}.")
    return True


# --- when to build -------------------------------------------------------------


@dataclass
class Fragmentation:
    slots: int
    live: int
    index_bytes: int

    @property
    def ratio(self) -> float:
        return self.slots / self.live if self.live else 1.0


def fragmentation(chroma_dir: str | os.PathLike, collection: str = "zotero_library") -> Fragmentation:
    """Slots versus live records over every collection; reads headers and SQLite only."""
    chroma_dir = Path(chroma_dir)
    slots = live = size = 0
    db = _open_ro(chroma_dir / "chroma.sqlite3")
    try:
        for name in index_collections(chroma_dir, collection) or [collection]:
            _sid, segment_dir = _vector_segment_dir(chroma_dir, db, name)
            header = segment_dir / "header.bin"
            if header.exists():
                slots += _HEADER.unpack_from(header.read_bytes())[3]
                size += (segment_dir / "data_level0.bin").stat().st_size
            live += len(_source_records(chroma_dir, name))
    finally:
        db.close()
    return Fragmentation(slots, live, size)


def _available_memory() -> int | None:
    if sys.platform != "win32":
        try:
            return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (ValueError, OSError, AttributeError):
            return None
    import ctypes

    class _Status(ctypes.Structure):
        _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    status = _Status()
    status.dwLength = ctypes.sizeof(_Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    # Commit room, not free RAM: what decides whether the build's index fits.
    return int(status.ullAvailPageFile)


def needs_room(frag: Fragmentation, base: Path) -> tuple[int, int]:
    """Disk and memory a build needs: the compacted vector file, its SQLite and some headroom."""
    per_slot = frag.index_bytes / frag.slots if frag.slots else 0
    vectors = int(per_slot * frag.live)
    sqlite_size = (base / "chroma_db" / "chroma.sqlite3").stat().st_size
    return vectors + sqlite_size + 5 * 1024**3, int(vectors * 1.3) + 2 * 1024**3


def maybe_start(base: str | os.PathLike | None = None, progress: Progress = print) -> bool:
    """Start a background build when the index is fragmented; True when one started.

    At most once per :data:`AUTO_INTERVAL_HOURS`, never while one runs or a
    finished one waits, and only with room on the disk and in memory. Set
    ``ZOTERO_MCP_AUTO_COMPACT=0`` to turn it off.
    """
    if os.environ.get("ZOTERO_MCP_AUTO_COMPACT", "1") == "0":
        return False
    base = Path(base) if base else Path.home() / ".config" / "zotero-mcp"
    if (base / NEXT_DIR / READY_FILE).exists() or (base / MIGRATION_MARKER).exists():
        return False
    last = _load_state(base / LAST_START)
    try:
        if time.time() - float(last.get("at", 0)) < AUTO_INTERVAL_HOURS * 3600:
            return False
    except (TypeError, ValueError):
        pass
    try:
        frag = fragmentation(base / "chroma_db")
    except Exception:
        return False
    if frag.ratio < FRAGMENTATION_LIMIT:
        return False
    disk, memory = needs_room(frag, base)
    free = shutil.disk_usage(base).free
    avail = _available_memory()
    if free < disk or (avail is not None and avail < memory):
        progress(
            f"The index is fragmented ({frag.slots} slots for {frag.live} records), but compacting it "
            f"needs {disk / 1024**3:.0f} GB free disk and {memory / 1024**3:.0f} GB memory; skipped."
        )
        return False
    _save_state(base / LAST_START, {"at": time.time(), "slots": frag.slots, "live": frag.live})
    kwargs: dict = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
                    "stderr": subprocess.DEVNULL, "close_fds": True}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000 | 0x00000040 | 0x00000008  # no window, idle, detached
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, "-m", "zotero_mcp.index_compact", "build", "--base", str(base),
                      "--log", str(base / "compact.log")], **kwargs)
    progress(f"Compacting the index in the background ({frag.slots} slots for {frag.live} records).")
    return True


# --- command line ----------------------------------------------------------------


def _main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m zotero_mcp.index_compact")
    parser.add_argument("command", choices=["build", "adopt", "status"])
    parser.add_argument("--base", default=None)
    parser.add_argument("--log", default=None)
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--stop-after", type=int, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    base = Path(args.base) if args.base else Path.home() / ".config" / "zotero-mcp"
    log = open(args.log, "a", encoding="utf-8", buffering=1) if args.log else None

    def progress(message: str) -> None:
        line = f"{_dt.datetime.now():%Y-%m-%d %H:%M:%S}  {message}"
        if log:
            log.write(line + "\n")
        if not args.quiet:
            print(message, flush=True)

    if args.command == "status":
        frag = fragmentation(base / "chroma_db")
        ready = (base / NEXT_DIR / READY_FILE).exists()
        print(f"{frag.slots} slots for {frag.live} records ({frag.ratio:.2f} per record); "
              f"compacted index {'ready' if ready else 'not ready'}")
        return 0
    if args.command == "adopt":
        return 0 if adopt_next(base, progress) else 1
    if os.environ.get(_PARENT_HOLDS) != "1":
        background_mode()
    with _build_lock(base) as mine:
        if not mine:
            progress("Another compaction is running.")
            return 1
        try:
            summary = build_next(base, progress=progress, stop_after=args.stop_after)
        except Stopped:
            progress("Stopped on request; run it again to continue.")
            return 3
        except (CompactError, IndexRepairError) as e:
            progress(f"Compaction failed: {e}")
            return 2
    progress(f"Compacted index ready in {summary['minutes']} min; it goes in at the next start.")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
