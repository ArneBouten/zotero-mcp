"""One search index on two computers: what one indexes, the other copies.

Each computer keeps its own ChromaDB index (an index must never live in a synced
folder), and the two stay the same copy through a log in the shared folder
(``<state_dir>/index/``):

- **Publications.** After an update, every paper whose index entries changed is
  written to the log whole: its entries' ids, texts and metadata (the
  embeddings are in the shared embedding store, by text). A paper removed from
  the index is published as deleted.
- **Newest wins, both ways.** For each paper the newest publication, from
  whichever computer, is the truth. Before an update, a computer copies the
  papers the other one published more recently than what it has (``pull``):
  no PDF reading, no API calls.
- **One computer per paper.** Before a computer reads a new or changed paper's
  PDF it claims it in the log. The other computer leaves a paper claimed by its
  peer in the last 30 minutes alone and copies it once it is published; a claim
  that was never finished (the computer went to sleep) runs out, and the other
  one does the work.

Files are written by one computer each and only appended to
(``<COMPUTER>-<YYYY-MM>.jsonl``, a full publication in ``<COMPUTER>-pack-<NNNN>.jsonl``),
one line per publication or claim, so a synced folder never has two writers for a
file. A line the sync has only half delivered waits until the rest arrives.
What this computer has read and applied is kept outside the synced folder, in
``~/.config/zotero-mcp/index-sync/``.

Part of the shared store (``semantic_search.shared_store.enabled``); see
``docs/two-computers.md``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from zotero_mcp.embedding_store import _config_dir, _slug, computer_name, locked

logger = logging.getLogger(__name__)

#: A claim older than this is taken to have been abandoned.
CLAIM_TTL_SECONDS = 30 * 60
#: The index layout this build writes: 2 = every record keyed by its own Zotero item
#: (upstream 0.18, #826). Records without a ``layout`` come from 0.17 and earlier
#: (arne.78), whose passages are keyed by their parent item.
LAYOUT = 2
#: The item of the record that says which layout a computer now writes. Sent as a
#: claim, so a computer on 0.17 files it among the claims, where it matches no paper.
LAYOUT_MARK = "__layout__"
#: A computer whose newest record is older than this no longer holds the others back.
PEER_ACTIVE_SECONDS = 30 * 24 * 3600
#: How long a paper whose attachment file has not arrived here is left to the other computer.
MISSING_FILE_WAIT_SECONDS = 24 * 3600
PACK_FILE_BYTES = 50 * 1024 * 1024
#: A computer's monthly log file moves on to ``-02``, ``-03`` ... beyond this size.
OWN_FILE_BYTES = 32 * 1024 * 1024
#: Compact this computer's log automatically once it holds this much ...
AUTO_COMPACT_MIN_BYTES = 1024 * 1024 * 1024
#: ... and less than this share of it is still the newest version of a paper.
AUTO_COMPACT_LIVE_SHARE = 0.4


def log_root() -> Path:
    from zotero_mcp.fulltext_fetch import shared_dir

    return shared_dir() / "index"


def item_of(doc_id: str) -> str:
    return str(doc_id).split("#", 1)[0]


def canonical_fingerprint(rows: Iterable[dict]) -> str:
    """The same for two sets of entries exactly when ids, texts and metadata are equal."""
    h = hashlib.sha256()
    for r in sorted(rows, key=lambda r: r["id"]):
        h.update(json.dumps([r["id"], r["doc"], r.get("meta") or {}], sort_keys=True,
                            ensure_ascii=False).encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()[:32]


class IndexSync:
    def __init__(self, client: Any, store: Any, root: Path | None = None, state_dir: Path | None = None,
                 computer: str | None = None) -> None:
        self.client = client          # ChromaClient
        self.store = store            # EmbeddingStore (vectors by text)
        self.dir = Path(root) if root else log_root()
        self.computer = _slug(computer or computer_name()).upper()
        state_dir = state_dir or (_config_dir() / "index-sync")
        state_dir.mkdir(parents=True, exist_ok=True)
        self._lock_path = state_dir / "log.lock"
        self._db = sqlite3.connect(str(state_dir / f"{_slug(client.collection_name)}.sqlite"),
                                   check_same_thread=False, timeout=30)
        for ddl in (
            "CREATE TABLE IF NOT EXISTS files (name TEXT PRIMARY KEY, scanned INTEGER)",
            "CREATE TABLE IF NOT EXISTS pubs (item TEXT PRIMARY KEY, t REAL, who TEXT, file TEXT, "
            "offset INTEGER, length INTEGER, fp TEXT, deleted INTEGER)",
            "CREATE TABLE IF NOT EXISTS claims (item TEXT PRIMARY KEY, t REAL, who TEXT)",
            "CREATE TABLE IF NOT EXISTS applied (item TEXT PRIMARY KEY, t REAL, who TEXT)",
            "CREATE TABLE IF NOT EXISTS missing (item TEXT PRIMARY KEY, since REAL)",
            # The layout each computer's newest record was written in, and papers
            # this computer holds back from the log while another one is on 0.17.
            "CREATE TABLE IF NOT EXISTS peers (who TEXT PRIMARY KEY, t REAL, layout INTEGER)",
            "CREATE TABLE IF NOT EXISTS held (item TEXT PRIMARY KEY)",
        ):
            self._db.execute(ddl)
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(pubs)")}
        if "layout" not in columns:
            # Publications read before this build knew layouts are re-read, so
            # each gets the layout it was written in.
            self._db.execute("ALTER TABLE pubs ADD COLUMN layout INTEGER")
            self._db.execute("DELETE FROM pubs")
            self._db.execute("DELETE FROM files")
        self._db.commit()
        self._lock = threading.RLock()
        self._touched: set[str] = set()
        self._suspended = 0
        self._last_refresh = 0.0

    # -- journal of local writes ------------------------------------------------------

    def touch(self, keys: Iterable[str]) -> None:
        if self._suspended:
            return
        with self._lock:
            self._touched.update(k for k in keys if k)

    @contextlib.contextmanager
    def suspended(self):
        """Writes made while copying from the other computer are not published back."""
        with self._lock:
            self._suspended += 1
        try:
            yield
        finally:
            with self._lock:
                self._suspended -= 1

    @property
    def pending(self) -> int:
        return len(self._touched)

    # -- reading the log ---------------------------------------------------------------

    def has_news(self) -> bool:
        """Cheap: has any log file grown since it was last read?"""
        if not self.dir.is_dir():
            return False
        with self._lock:
            known = dict(self._db.execute("SELECT name, scanned FROM files"))
        for p in self.dir.glob("*.jsonl"):
            try:
                if p.stat().st_size > known.get(p.name, 0) and not p.name.startswith(self.computer + "-"):
                    return True
            except OSError:
                continue
        return False

    def refresh(self, force: bool = False) -> int:
        with self._lock:
            if not force and time.monotonic() - self._last_refresh < 5:
                return 0
            self._last_refresh = time.monotonic()
            if not self.dir.is_dir():
                return 0
            known = dict(self._db.execute("SELECT name, scanned FROM files"))
            gone = [name for name in known if not (self.dir / name).exists()]
            # A file shorter than what was read of it was replaced (a version the sync
            # restored): its publications are at other offsets now, and the same time
            # stamp would not move them, so it is treated as gone and read again.
            gone += [name for name in known if name not in gone and self._shrank(name, known[name])]
            if gone:
                # A computer compacted its log: the newest version of each paper now
                # sits in other files. Forget where things were and read every file anew.
                self._db.executemany("DELETE FROM pubs WHERE file = ?", [(g,) for g in gone])
                self._db.execute("DELETE FROM files")
                known = {}
            n = 0
            for path in sorted(self.dir.glob("*.jsonl")):
                try:
                    n += self._scan(path, known.get(path.name, 0))
                except Exception as e:
                    logger.warning(f"Index log: could not read {path.name}: {e}")
            self._db.commit()
            return n

    def _shrank(self, name: str, scanned: int) -> bool:
        try:
            return (self.dir / name).stat().st_size < scanned
        except OSError:
            return False

    def _scan(self, path: Path, scanned: int) -> int:
        size = path.stat().st_size
        if size < scanned:
            scanned = 0
        if size == scanned:
            return 0
        n = 0
        with open(path, "rb") as f:
            f.seek(scanned)
            pos = scanned
            for raw in f:
                if not raw.endswith(b"\n"):
                    break  # half delivered: wait for the rest
                try:
                    rec = json.loads(raw)
                    self._index_record(rec, path.name, pos, len(raw) - 1)
                    n += 1
                except Exception:
                    pass
                pos += len(raw)
        self._db.execute("INSERT OR REPLACE INTO files VALUES (?, ?)", (path.name, pos))
        return n

    def _index_record(self, rec: dict, file: str, offset: int, length: int) -> None:
        item, t, who = rec["item"], float(rec["t"]), rec.get("by", "")
        layout = int(rec.get("layout") or 1)
        self._db.execute(
            "INSERT INTO peers VALUES (?, ?, ?) ON CONFLICT(who) DO UPDATE SET t = excluded.t, "
            "layout = excluded.layout WHERE excluded.t >= peers.t", (who, t, layout))
        if rec.get("claim"):
            self._db.execute(
                "INSERT INTO claims VALUES (?, ?, ?) ON CONFLICT(item) DO UPDATE SET t = excluded.t, "
                "who = excluded.who WHERE excluded.t > claims.t", (item, t, who))
            return
        fp = None if rec.get("deleted") else canonical_fingerprint(rec.get("rows") or [])
        self._db.execute(
            "INSERT INTO pubs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(item) DO UPDATE SET "
            "t = excluded.t, who = excluded.who, file = excluded.file, offset = excluded.offset, "
            "length = excluded.length, fp = excluded.fp, deleted = excluded.deleted, layout = excluded.layout "
            "WHERE excluded.t > pubs.t OR (excluded.t = pubs.t AND excluded.who > pubs.who)",
            (item, t, who, file, offset, length, fp, 1 if rec.get("deleted") else 0, layout))

    # -- computers on another layout ---------------------------------------------------

    def old_layout_computers(self) -> list[str]:
        """Other computers whose newest record (in the last 30 days) is in the layout of 0.17.

        Exchanging papers with one would loop for ever: each rewrites the other's
        papers in its own layout and publishes them again. Until it runs this
        build too, this computer neither copies its papers nor publishes its own
        (they are kept, and go out once it has caught up).
        """
        self.refresh()
        since = time.time() - PEER_ACTIVE_SECONDS
        with self._lock:
            return [who for who, layout in self._db.execute(
                "SELECT who, layout FROM peers WHERE who != ? AND t >= ? AND layout < ?",
                (self.computer, since, LAYOUT))]

    def announce_layout(self) -> None:
        """Tell the other computers which layout this one writes, once it does not say so yet."""
        with self._lock:
            row = self._db.execute("SELECT layout FROM peers WHERE who = ?", (self.computer,)).fetchone()
        if row and int(row[0] or 1) >= LAYOUT:
            return
        self._append([{"item": LAYOUT_MARK, "t": time.time(), "by": self.computer,
                       "claim": True, "layout": LAYOUT}], self._own_file())

    def _read(self, file: str, offset: int, length: int) -> dict:
        with open(self.dir / file, "rb") as f:
            f.seek(offset)
            return json.loads(f.read(length))

    # -- writing the log ------------------------------------------------------------------

    def _own_file(self) -> Path:
        base = f"{self.computer}-{time.strftime('%Y-%m')}"
        path = self.dir / f"{base}.jsonl"
        n = 1
        while path.exists() and path.stat().st_size >= OWN_FILE_BYTES:
            n += 1
            path = self.dir / f"{base}-{n:02d}.jsonl"
        return path

    def _pack_file(self) -> Path:
        existing = sorted(self.dir.glob(f"{self.computer}-pack-*.jsonl")) if self.dir.is_dir() else []
        if existing and existing[-1].stat().st_size < PACK_FILE_BYTES:
            return existing[-1]
        n = int(existing[-1].stem.rsplit("-", 1)[-1]) + 1 if existing else 1
        return self.dir / f"{self.computer}-pack-{n:04d}.jsonl"

    def _append(self, records: list[dict], path: Path) -> None:
        if not records:
            return
        self.dir.mkdir(parents=True, exist_ok=True)
        lines = [(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8") for r in records]
        with locked(self._lock_path), open(path, "ab") as f:
            f.seek(0, os.SEEK_END)
            start = f.tell()
            f.write(b"".join(lines))
            f.flush()
            os.fsync(f.fileno())
        pos = start
        with self._lock:
            for rec, line in zip(records, lines):
                self._index_record(rec, path.name, pos, len(line) - 1)
                if not rec.get("claim"):
                    self._db.execute("INSERT OR REPLACE INTO applied VALUES (?, ?, ?)",
                                     (rec["item"], rec["t"], self.computer))
                pos += len(line)
            self._db.commit()

    def claim(self, keys: Iterable[str]) -> None:
        now = time.time()
        self._append([{"item": k, "t": now, "by": self.computer, "claim": True, "layout": LAYOUT} for k in keys],
                     self._own_file())

    def claimed_elsewhere(self, keys: Iterable[str]) -> set[str]:
        """Papers the other computer started on in the last 30 minutes and has not published yet."""
        self.refresh()
        now = time.time()
        out = set()
        with self._lock:
            for k in keys:
                c = self._db.execute("SELECT t, who FROM claims WHERE item = ?", (k,)).fetchone()
                if not c or c[1] == self.computer or now - c[0] > CLAIM_TTL_SECONDS:
                    continue
                p = self._db.execute("SELECT t FROM pubs WHERE item = ?", (k,)).fetchone()
                if p and p[0] >= c[0]:
                    continue  # published since: pull copies it
                out.add(k)
        return out

    def still_waiting_for_files(self, keys: Iterable[str]) -> set[str]:
        """Of papers whose attachment file is not on this computer yet, those to leave for now.

        Zotero syncs an item before its file; indexing it here then would publish a
        text-less copy that the other computer takes over. Such a paper is left alone (and not
        claimed) for up to a day: the computer that has the file indexes it, or the file
        arrives. After a day it is indexed as it is (a link to a file that never comes).
        """
        now = time.time()
        out = set()
        with self._lock:
            for k in keys:
                row = self._db.execute("SELECT since FROM missing WHERE item = ?", (k,)).fetchone()
                if row is None:
                    self._db.execute("INSERT INTO missing VALUES (?, ?)", (k, now))
                    out.add(k)
                elif now - row[0] < MISSING_FILE_WAIT_SECONDS:
                    out.add(k)
            self._db.commit()
        return out

    def files_arrived(self, keys: Iterable[str]) -> None:
        with self._lock:
            self._db.executemany("DELETE FROM missing WHERE item = ?", [(k,) for k in keys])
            self._db.commit()

    def _rows_for(self, keys: list[str], with_vectors: bool) -> dict[str, list[dict]]:
        include = ["documents", "metadatas"] + (["embeddings"] if with_vectors else [])
        rows: dict[str, list[dict]] = defaultdict(list)
        for collection in self._collections():
            got = collection.get(where={"item_key": {"$in": keys}}, include=include)
            vecs = got.get("embeddings") if with_vectors else None
            for i, doc_id in enumerate(got.get("ids") or []):
                meta = (got.get("metadatas") or [None])[i] or {}
                row = {"id": doc_id, "doc": (got.get("documents") or [None])[i], "meta": meta}
                if vecs is not None:
                    row["_vec"] = vecs[i]
                rows[meta.get("item_key") or item_of(doc_id)].append(row)
        return rows

    def _collections(self) -> list:
        """The index's collections: articles, and passages once an index keeps them apart."""
        collections = getattr(self.client, "collections", None)
        return collections() if callable(collections) else [self.client.collection]

    def _delete_item(self, item: str) -> None:
        for collection in self._collections():
            collection.delete(where={"item_key": item})

    def publish(self, keys: Iterable[str] | None = None, pack: bool = False,
                log: Callable[[str], None] | None = None, batch: int = 50) -> int:
        """Write the current entries of the touched papers (or ``keys``) to the log.

        A paper whose newest publication already holds exactly these entries is skipped.
        """
        self.refresh()
        with self._lock:
            if keys is None:
                held = [row[0] for row in self._db.execute("SELECT item FROM held")]
                keys, self._touched = sorted(self._touched | set(held)), set()
            else:
                keys = sorted(set(keys))
        if not keys:
            return 0
        old = self.old_layout_computers()
        if old:
            with self._lock:
                self._db.executemany("INSERT OR IGNORE INTO held VALUES (?)", [(k,) for k in keys])
                self._db.commit()
            logger.warning(
                f"Index log: {', '.join(old)} still runs the 0.17 layout; {len(keys)} paper(s) are kept "
                "here and published once it runs this version too."
            )
            if log:
                log(f"  {len(keys)} papers kept back: {', '.join(old)} still runs zotero-mcp 0.17")
            return 0
        with self._lock:
            self._db.execute("DELETE FROM held")
            self._db.commit()
        prepare = getattr(self.client.embedding_function, "_prepare_document", lambda t: t)
        done = unchanged = 0
        for i in range(0, len(keys), batch):
            part = keys[i:i + batch]
            rows = self._rows_for(part, with_vectors=True)
            vectors = [(prepare(r["doc"]), r["_vec"]) for rs in rows.values() for r in rs
                       if r["doc"] is not None and r.get("_vec") is not None]
            if vectors:
                self.store.put_many(vectors)
            now = time.time()
            with self._lock:
                marks = ",".join("?" * len(part))
                newest = {item: (fp, deleted) for item, fp, deleted in self._db.execute(
                    f"SELECT item, fp, deleted FROM pubs WHERE item IN ({marks})", part)}
            records = []
            for k in part:
                rs = rows.get(k) or []
                if rs:
                    entries = [{"id": r["id"], "doc": r["doc"], "meta": r["meta"]} for r in rs]
                    if newest.get(k) == (canonical_fingerprint(entries), 0):
                        unchanged += 1
                        continue
                    records.append({"item": k, "t": now, "by": self.computer, "rows": entries, "layout": LAYOUT})
                else:
                    if k in newest and newest[k][1]:
                        unchanged += 1
                        continue
                    records.append({"item": k, "t": now, "by": self.computer, "deleted": True, "layout": LAYOUT})
            self._append(records, self._pack_file() if pack else self._own_file())
            done += len(records)
            if log and ((done + unchanged) % 500 < batch or done + unchanged == len(keys)):
                log(f"  {done}/{len(keys)} papers published"
                    + (f", {unchanged} unchanged since their last publication" if unchanged else ""))
        return done

    def publish_all(self, log: Callable[[str], None] | None = None) -> int:
        keys = set()
        for ids, metas in self.client.iter_metadatas():
            for doc_id, meta in zip(ids, metas):
                keys.add((meta or {}).get("item_key") or item_of(doc_id))
        return self.publish(keys, pack=True, log=log)

    # -- copying from the log ------------------------------------------------------------

    def pull(self, keys: Iterable[str] | None = None, force: bool = False,
             log: Callable[[str], None] | None = None, batch_rows: int = 2000) -> dict:
        """Copy the papers the other computer published more recently than this index has them.

        With ``keys`` and ``force``, copy those papers' newest publication whoever made it
        (used to repair a difference ``compare`` found).
        """
        self.refresh(force=True)
        self.store.refresh(force=True)
        with self._lock:
            if keys is not None:
                ks = list(set(keys))
                marks = ",".join("?" * len(ks))
                rows = self._db.execute(
                    f"SELECT p.item, p.t, p.who, p.file, p.offset, p.length, p.deleted, a.t, p.layout FROM pubs p "
                    f"LEFT JOIN applied a ON a.item = p.item WHERE p.item IN ({marks})", ks).fetchall() if ks else []
            else:
                rows = self._db.execute(
                    "SELECT p.item, p.t, p.who, p.file, p.offset, p.length, p.deleted, a.t, p.layout FROM pubs p "
                    "LEFT JOIN applied a ON a.item = p.item WHERE p.who != ? AND (a.t IS NULL OR p.t > a.t)",
                    (self.computer,)).fetchall()
        todo = [r[:8] for r in rows if force or (r[2] != self.computer and (r[7] is None or r[1] > r[7]))
                if int(r[8] or 1) >= LAYOUT]
        result = {"copied": 0, "deleted": 0, "waiting": 0}
        # A 0.17 computer's publication keys passages by their parent item: copied
        # into this layout it would stand beside the attachment's own passages, and
        # this computer's next publication would rewrite it on the other one. Left
        # alone; that computer publishes the paper again once it runs this version.
        old_layout = sum(1 for r in rows if int(r[8] or 1) < LAYOUT
                         and (force or (r[2] != self.computer and (r[7] is None or r[1] > r[7]))))
        if old_layout:
            result["old_layout"] = old_layout
        if not todo:
            return result
        prepare = getattr(self.client.embedding_function, "_prepare_document", lambda t: t)
        buf_ids: list[str] = []
        buf_docs: list[str] = []
        buf_metas: list[dict] = []
        buf_vecs: list[list[float]] = []
        done_marks: list[tuple[str, float, str]] = []

        def flush():
            if buf_ids:
                with self.suspended():
                    self.client.upsert_embeddings(list(buf_docs), list(buf_metas), list(buf_ids), list(buf_vecs))
                buf_ids.clear(), buf_docs.clear(), buf_metas.clear(), buf_vecs.clear()
            with self._lock:
                self._db.executemany("INSERT OR REPLACE INTO applied VALUES (?, ?, ?)", done_marks)
                self._db.commit()
            done_marks.clear()

        for n, (item, t, who, file, offset, length, deleted, _applied) in enumerate(todo, 1):
            if deleted:
                with self.suspended():
                    self._delete_item(item)
                done_marks.append((item, t, who))
                result["deleted"] += 1
                continue
            try:
                rec = self._read(file, offset, length)
            except Exception as e:
                logger.warning(f"Index log: {item} unreadable ({e})")
                result["waiting"] += 1
                continue
            entries = rec.get("rows") or []
            found = self.store.get_many([prepare(r["doc"]) for r in entries])
            if len(found) < len(entries):
                # The embeddings have not arrived through the sync yet: try again later.
                result["waiting"] += 1
                continue
            with self.suspended():
                self._delete_item(item)
                stale = [r["id"] for r in entries]
                if stale:
                    for collection in self._collections():
                        collection.delete(ids=stale)
            for i, r in enumerate(entries):
                buf_ids.append(r["id"])
                buf_docs.append(r["doc"])
                buf_metas.append(r["meta"])
                buf_vecs.append(found[i])
            done_marks.append((item, t, who))
            result["copied"] += 1
            if len(buf_ids) >= batch_rows:
                flush()
                if log:
                    log(f"  {n}/{len(todo)} papers copied")
        flush()
        if log:
            log(f"  {result['copied']} copied, {result['deleted']} removed"
                + (f", {result['waiting']} waiting for the sync" if result["waiting"] else ""))
        return result

    # -- compacting this computer's log -----------------------------------------------------

    def _own_log_files(self) -> list[Path]:
        if not self.dir.is_dir():
            return []
        return sorted(p for p in self.dir.glob(f"{self.computer}-*.jsonl") if p.is_file())

    def log_usage(self) -> dict:
        """This computer's log: bytes on disk, and bytes still holding a paper's newest version."""
        self.refresh(force=True)
        files = self._own_log_files()
        total = sum(p.stat().st_size for p in files)
        with self._lock:
            live = self._db.execute("SELECT COALESCE(SUM(length + 1), 0), COUNT(*) FROM pubs WHERE who = ?",
                                    (self.computer,)).fetchone()
        return {"files": len(files), "bytes": total, "live_bytes": int(live[0]), "papers": int(live[1])}

    def compact(self, archive_dir: Path | None = None, log: Callable[[str], None] | None = None) -> dict:
        """Rewrite this computer's log with only the newest version of each paper it published.

        Superseded publications (a paper published again later, by either computer) and
        claims that have run out are left out. The new files are packs written beside the
        old ones; the old files are then moved out of the synced folder into
        ``archive_dir`` (default ``~/.config/zotero-mcp/_archive/index-log-<time>``), not
        deleted. The other computer notices the files are gone at its next read and reads
        the folder afresh; what it already copied stays copied (same publication times).
        """
        import datetime as _dt
        import shutil

        log = log or (lambda _m: None)
        with locked(self._lock_path):
            self.refresh(force=True)
            old_files = self._own_log_files()
            if not old_files:
                return {"papers": 0, "before": 0, "after": 0, "files_archived": 0}
            before = sum(p.stat().st_size for p in old_files)
            with self._lock:
                keep = self._db.execute(
                    "SELECT item, file, offset, length FROM pubs WHERE who = ? ORDER BY file, offset",
                    (self.computer,)).fetchall()
                claims = self._db.execute("SELECT item, t FROM claims WHERE who = ? AND t > ?",
                                          (self.computer, time.time() - CLAIM_TTL_SECONDS)).fetchall()
            existing = sorted(self.dir.glob(f"{self.computer}-pack-*.jsonl"))
            n = int(existing[-1].stem.rsplit("-", 1)[-1]) + 1 if existing else 1
            written: list[tuple[Path, Path]] = []      # (temporary name, final name)
            moved: list[tuple[str, str, int]] = []     # (item, new file, new offset)
            out = None

            def next_file():
                nonlocal n, out
                if out is not None:
                    out.flush()
                    os.fsync(out.fileno())
                    out.close()
                final = self.dir / f"{self.computer}-pack-{n:04d}.jsonl"
                tmp = final.with_suffix(".jsonl.tmp")
                written.append((tmp, final))
                n += 1
                out = open(tmp, "wb")
                return final

            current = next_file()
            pos = 0
            handles: dict[str, Any] = {}
            try:
                for i, (item, file, offset, length) in enumerate(keep, 1):
                    f = handles.get(file)
                    if f is None:
                        f = handles[file] = open(self.dir / file, "rb")
                    f.seek(offset)
                    line = f.read(length)
                    if len(line) != length:
                        raise RuntimeError(f"{file} is shorter than the index of it says; nothing was changed")
                    if pos and pos + length + 1 > PACK_FILE_BYTES:
                        current = next_file()
                        pos = 0
                    out.write(line + b"\n")
                    moved.append((item, current.name, pos))
                    pos += length + 1
                    if i % 500 == 0:
                        log(f"  {i}/{len(keep)} papers rewritten")
                for item, t in claims:
                    # Rewritten by this build, so in its layout (the layout mark among them).
                    out.write((json.dumps({"item": item, "t": t, "by": self.computer, "claim": True,
                                           "layout": LAYOUT},
                                          separators=(",", ":")) + "\n").encode("utf-8"))
                out.flush()
                os.fsync(out.fileno())
                out.close()
                out = None
            except BaseException:
                if out is not None:
                    out.close()
                for tmp, _final in written:
                    tmp.unlink(missing_ok=True)
                raise
            finally:
                for f in handles.values():
                    f.close()

            for tmp, final in written:
                os.replace(tmp, final)
            # From here the new packs hold every current publication; the old files only
            # repeat them (same times), so one that cannot be moved yet does no harm.
            with self._lock:
                self._db.executemany("UPDATE pubs SET file = ?, offset = ? WHERE item = ? AND who = ?",
                                     [(f, o, item, self.computer) for item, f, o in moved])
                self._db.executemany("INSERT OR REPLACE INTO files VALUES (?, ?)",
                                     [(final.name, final.stat().st_size) for _tmp, final in written])
                self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
                self._db.execute("INSERT OR REPLACE INTO meta VALUES ('last_compact', ?)", (str(time.time()),))
                self._db.commit()
            stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            archive = Path(archive_dir) if archive_dir else _config_dir() / "_archive" / f"index-log-{stamp}"
            archive.mkdir(parents=True, exist_ok=True)
            archived, stuck = [], []
            for p in old_files:
                for attempt in range(5):
                    try:
                        shutil.move(str(p), str(archive / p.name))
                        archived.append(p)
                        break
                    except OSError:  # OneDrive or a reader holds it open: try again shortly
                        time.sleep(1 + attempt)
                else:
                    stuck.append(p.name)
            with self._lock:
                self._db.executemany("DELETE FROM files WHERE name = ?", [(p.name,) for p in archived])
                self._db.commit()
            after = sum(final.stat().st_size for _tmp, final in written)
        log(f"Compacted this computer's index log: {len(keep)} papers, {before / 1e6:.0f} MB -> "
            f"{after / 1e6:.0f} MB; the old files are in {archive}"
            + (f"; still in use, left in place for now: {', '.join(stuck)}" if stuck else ""))
        return {"papers": len(keep), "before": before, "after": after, "files_archived": len(archived),
                "files_left": stuck, "archive": str(archive)}

    def maybe_compact(self, log: Callable[[str], None] | None = None) -> dict | None:
        """Compact when most of a large log is superseded; at most once a day."""
        usage = self.log_usage()
        if usage["bytes"] < AUTO_COMPACT_MIN_BYTES or usage["live_bytes"] > AUTO_COMPACT_LIVE_SHARE * usage["bytes"]:
            return None
        with self._lock:
            self._db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            row = self._db.execute("SELECT value FROM meta WHERE key = 'last_compact'").fetchone()
        if row and time.time() - float(row[0]) < 24 * 3600:
            return None
        return self.compact(log=log)

    # -- comparing ----------------------------------------------------------------------------

    def compare(self, log: Callable[[str], None] | None = None) -> dict:
        """Papers whose entries here differ from their newest publication."""
        self.refresh(force=True)
        local: dict[str, list[dict]] = defaultdict(list)
        for collection in self._collections():
            offset, total = 0, collection.count()
            while offset < total:
                got = collection.get(limit=2000, offset=offset, include=["documents", "metadatas"])
                ids = got.get("ids") or []
                if not ids:
                    break
                for i, doc_id in enumerate(ids):
                    meta = (got.get("metadatas") or [None])[i] or {}
                    local[meta.get("item_key") or item_of(doc_id)].append(
                        {"id": doc_id, "doc": (got.get("documents") or [None])[i], "meta": meta})
                offset += len(ids)
        with self._lock:
            pubs = {item: (fp, deleted, who) for item, fp, deleted, who in
                    self._db.execute("SELECT item, fp, deleted, who FROM pubs")}
        different, only_here, only_log, same = [], [], [], 0
        for item, rows in local.items():
            p = pubs.get(item)
            if p is None or p[1]:
                only_here.append(item)
            elif p[0] != canonical_fingerprint(rows):
                different.append(item)
            else:
                same += 1
        for item, (fp, deleted, who) in pubs.items():
            if not deleted and item not in local:
                only_log.append(item)
        out = {"same": same, "different": sorted(different), "only_here": sorted(only_here),
               "only_in_log": sorted(only_log)}
        if log:
            log(f"Papers the same as their newest publication: {same}")
            log(f"Different: {len(different)}; only in this index: {len(only_here)}; "
                f"published but not in this index: {len(only_log)}")
        return out

    def close(self) -> None:
        with self._lock:
            self._db.close()


def attach(client: Any, semantic_config: dict | None) -> IndexSync | None:
    """Give a ChromaClient the shared index log when the shared store is on."""
    store = getattr(getattr(client, "embedding_function", None), "_shared_store", None)
    if store is None or client is None:
        return None
    sync_cfg = ((semantic_config or {}).get("shared_store") or {}).get("index", True)
    if not sync_cfg:
        return None
    try:
        sync = IndexSync(client, store)
    except Exception as e:
        logger.warning(f"Shared index log unavailable ({e}); this index is kept on its own.")
        return None
    client.index_sync = sync
    try:
        sync.refresh(force=True)
        sync.announce_layout()
    except Exception as e:
        logger.debug(f"Index log: could not announce this computer's layout ({e})")
    return sync
