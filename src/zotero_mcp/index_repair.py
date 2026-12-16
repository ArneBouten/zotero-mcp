"""Check and rebuild the local ChromaDB vector index.

ChromaDB keeps each collection's vectors in an hnswlib index on disk
(``<segment>/data_level0.bin`` with ``header.bin``) and the map from document
id to hnswlib label in ``index_metadata.pickle``. When two processes write the
same persistent index at once — which happened on Windows before index updates
were locked there — both hand out the same labels and each saves its own copy
over the other's: labels end up stored twice, and ids map to labels the index
no longer holds. Nothing notices until a later write touches one of those ids.
Then ChromaDB fails with "Failed to apply logs to the hnsw segment writer",
keeps the change pending, and every process that opens the index afterwards
fails or hangs replaying it.

:func:`check_vector_index` finds such ids by reading the files directly.
:func:`rebuild_vector_index` writes a fresh index holding every passage whose
vector can be trusted, copied as stored — nothing is re-embedded. Items with
an untrusted passage are left out entirely, so the next ``update-db`` sees
them as not indexed and indexes them again from their text.
"""

from __future__ import annotations

import io
import os
import pickle
import pickletools
import random
import shutil
import sqlite3
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: hnswlib persistent header: int version, then size_t/int fields in this order.
_HEADER = struct.Struct("<i Q Q Q Q Q Q i I Q Q Q d Q")
_DELETE_MARK = 0x01
_DELETE_OP = 3  # chromadb.db.mixins.embeddings_queue operation code

Progress = Callable[[str], None]

#: HNSW parameters for a rebuilt index. ChromaDB's defaults (16 neighbours,
#: ef_construction 100, ef_search 100) lost passages on a library of book-
#: length documents with near-duplicate passages; on clustered test data like
#: it, these raised recall@200 from 0.68 to 0.99. They cost a little more
#: memory for links (small next to 12 KB per 3072-dim vector) and build time.
REBUILD_HNSW = {"max_neighbors": 32, "ef_construction": 200, "ef_search": 400}


class IndexRepairError(RuntimeError):
    """The index could not be checked or rebuilt."""


# --- index_metadata.pickle -------------------------------------------------------


class _DataOnlyUnpickler(pickle.Unpickler):
    """``index_metadata.pickle`` is a dict of dicts, strs and ints; refuse anything else."""

    def find_class(self, module, name):
        raise pickle.UnpicklingError(f"refusing to load {module}.{name}")


@dataclass
class IndexMetadata:
    """The contents of ``index_metadata.pickle``, whole or as far as it could be read."""

    data: dict
    #: False when the file was cut short and ``data`` holds only what came before the cut.
    complete: bool = True

    @property
    def id_to_label(self) -> dict[str, int]:
        return self.data.get("id_to_label") or {}


#: Opcodes that push one plain value given as their argument.
_VALUE_OPS = frozenset({
    "INT", "BININT", "BININT1", "BININT2", "LONG", "LONG1", "LONG4", "FLOAT", "BINFLOAT",
    "STRING", "BINSTRING", "SHORT_BINSTRING", "UNICODE", "SHORT_BINUNICODE", "BINUNICODE",
    "BINUNICODE8", "BINBYTES", "SHORT_BINBYTES", "BINBYTES8",
})


def _salvage_pickle(raw: bytes) -> dict | None:
    """Read a plain-data pickle up to where it was cut off.

    A save that dies part way (the process is ended, the disk fills) leaves
    ``index_metadata.pickle`` short, and ``pickle.load`` then gives up on the
    whole file although nearly all of it is there. This walks the opcodes
    instead, stops at the cut, and closes every dict and list that was still
    being filled. Anything but plain data (a class, a reduce) is refused, as
    by :class:`_DataOnlyUnpickler`.
    """
    stack: list = []
    marks: list[int] = []
    memo: dict = {}
    try:
        for op, arg, _pos in pickletools.genops(io.BytesIO(raw)):
            name = op.name
            if name in ("PROTO", "FRAME"):
                continue
            if name == "STOP":
                break
            if name in _VALUE_OPS:
                stack.append(arg)
            elif name == "NONE":
                stack.append(None)
            elif name in ("NEWTRUE", "NEWFALSE"):
                stack.append(name == "NEWTRUE")
            elif name == "EMPTY_DICT":
                stack.append({})
            elif name == "EMPTY_LIST":
                stack.append([])
            elif name == "EMPTY_TUPLE":
                stack.append(())
            elif name == "MARK":
                marks.append(len(stack))
            elif name == "MEMOIZE":
                memo[len(memo)] = stack[-1]
            elif name in ("PUT", "BINPUT", "LONG_BINPUT"):
                memo[arg] = stack[-1]
            elif name in ("GET", "BINGET", "LONG_BINGET"):
                stack.append(memo[arg])
            elif name in ("TUPLE1", "TUPLE2", "TUPLE3"):
                n = int(name[-1])
                stack[-n:] = [tuple(stack[-n:])]
            elif name in ("TUPLE", "LIST", "DICT"):
                m = marks.pop()
                items = stack[m:]
                del stack[m:]
                if name == "TUPLE":
                    stack.append(tuple(items))
                elif name == "LIST":
                    stack.append(items)
                else:
                    stack.append(dict(zip(items[0::2], items[1::2])))
            elif name == "SETITEM":
                value = stack.pop()
                key = stack.pop()
                stack[-1][key] = value
            elif name == "SETITEMS":
                m = marks.pop()
                items = stack[m:]
                del stack[m:]
                stack[-1].update(zip(items[0::2], items[1::2]))
            elif name == "APPEND":
                value = stack.pop()
                stack[-1].append(value)
            elif name == "APPENDS":
                m = marks.pop()
                items = stack[m:]
                del stack[m:]
                stack[-1].extend(items)
            else:
                raise IndexRepairError(f"it holds more than plain data ({name})")
    except ValueError:
        pass  # the opcode stream ends at the cut
    except (IndexError, KeyError, TypeError, AttributeError) as e:
        raise IndexRepairError(f"it is not a plain-data pickle ({e})") from e
    # Close what was still being filled, innermost first. A key whose value
    # was cut off is dropped.
    while marks:
        m = marks.pop()
        items = stack[m:]
        del stack[m:]
        if not stack:
            break
        if isinstance(stack[-1], dict):
            stack[-1].update(zip(items[0::2], items[1::2]))
        elif isinstance(stack[-1], list):
            stack[-1].extend(items)
    return stack[0] if stack and isinstance(stack[0], dict) else None


def load_index_metadata(path: str | os.PathLike) -> IndexMetadata:
    """Read ``index_metadata.pickle``, recovering what it can from a truncated file.

    Raises :class:`IndexRepairError` when the file holds anything but plain
    data or nothing readable at all.
    """
    raw = Path(path).read_bytes()
    try:
        data = _DataOnlyUnpickler(io.BytesIO(raw)).load()
    except Exception as e:
        try:
            data = _salvage_pickle(raw)
        except IndexRepairError as why:
            raise IndexRepairError(f"{path} cannot be read: {why}") from e
        if not isinstance(data, dict) or not isinstance(data.get("id_to_label"), dict):
            raise IndexRepairError(f"{path} cannot be read ({e})") from e
        return IndexMetadata(data, complete=False)
    if not isinstance(data, dict):
        raise IndexRepairError(f"{path} does not hold the expected mapping")
    return IndexMetadata(data)


def _seq_id(value) -> int:
    # Older ChromaDB stored sequence ids as big-endian blobs.
    return int.from_bytes(value, "big") if isinstance(value, bytes) else int(value)


def restore_index_metadata(
    segment_dir: Path, db: sqlite3.Connection, collection: str, meta: IndexMetadata
) -> int:
    """Write a complete ``index_metadata.pickle`` from a truncated one; returns the ids kept.

    ``id_to_label`` comes from the readable part of the old file and
    ``label_to_id`` is its inverse. ``id_to_seq_id`` is rebuilt from the
    metadata segment, which records the log position of every passage it
    holds. Ids that were cut off stay out: ChromaDB cannot read their vectors,
    so the rebuild leaves their items out and the next update indexes them
    again.
    """
    id_to_label = dict(meta.id_to_label)
    label_to_id: dict[int, str] = {}
    for doc_id, label in list(id_to_label.items()):
        if label in label_to_id:  # two ids on one label: trust neither
            id_to_label.pop(label_to_id.pop(label), None)
            id_to_label.pop(doc_id, None)
            continue
        label_to_id[label] = doc_id
    row = db.execute(
        "select c.dimension, s.id from collections c join segments s on s.collection = c.id "
        "where c.name = ? and s.scope = 'METADATA'",
        (collection,),
    ).fetchone()
    dimension, metadata_segment = row if row else (None, None)
    vector_segment = segment_dir.name
    saved = db.execute("select seq_id from max_seq_id where segment_id = ?", (vector_segment,)).fetchone()
    saved_seq = _seq_id(saved[0]) if saved else 0
    seq_ids: dict[str, int] = {}
    if metadata_segment:
        for doc_id, seq in db.execute(
            "select embedding_id, seq_id from embeddings where segment_id = ?", (metadata_segment,)
        ):
            seq_ids[doc_id] = _seq_id(seq)

    header = (segment_dir / "header.bin").read_bytes()
    count = _HEADER.unpack_from(header)[3] if len(header) >= _HEADER.size else 0
    data = {
        "dimensionality": meta.data.get("dimensionality") or dimension,
        "total_elements_added": max(
            int(meta.data.get("total_elements_added") or 0), count, max(label_to_id, default=-1) + 1
        ),
        "max_seq_id": meta.data.get("max_seq_id", saved_seq),
        "id_to_label": id_to_label,
        "label_to_id": label_to_id,
        "id_to_seq_id": {i: seq_ids.get(i, saved_seq) for i in id_to_label},
    }
    path = segment_dir / "index_metadata.pickle"
    tmp = path.with_suffix(".pickle.tmp")
    tmp.write_bytes(pickle.dumps(data, protocol=3))
    os.replace(tmp, path)
    return len(id_to_label)


@dataclass
class VectorIndexCheck:
    """Result of :func:`check_vector_index`."""

    segment_dir: Path
    elements: int = 0
    ids_mapped: int = 0
    duplicate_labels: int = 0
    missing_labels: int = 0
    #: Document ids whose stored vector cannot be trusted.
    untrusted_ids: set[str] = field(default_factory=set)
    #: Pending (not yet saved) changes in ChromaDB's log, by operation code.
    pending: dict[int, int] = field(default_factory=dict)
    #: ``index_metadata.pickle`` was cut short (an interrupted save). ChromaDB
    #: cannot open such an index at all; ``ids_mapped`` counts the ids recovered.
    metadata_truncated: bool = False

    @property
    def untrusted_items(self) -> set[str]:
        return {_item_key(i) for i in self.untrusted_ids}

    @property
    def healthy(self) -> bool:
        return not self.untrusted_ids and not self.metadata_truncated


def _item_key(doc_id: str) -> str:
    return doc_id.split("#", 1)[0]


def _vector_segment_dir(chroma_dir: Path, db: sqlite3.Connection, collection: str) -> tuple[str, Path]:
    row = db.execute(
        "select s.id from segments s join collections c on c.id = s.collection "
        "where c.name = ? and s.scope = 'VECTOR'",
        (collection,),
    ).fetchone()
    if not row:
        raise IndexRepairError(f"No vector segment for collection {collection!r} in {chroma_dir}")
    return row[0], chroma_dir / row[0]


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)


def check_vector_index(chroma_dir: str | os.PathLike, collection: str = "zotero_library") -> VectorIndexCheck:
    """Find document ids whose vector the on-disk hnswlib index does not hold reliably.

    Read-only. An id is untrusted when its label is absent from the index or
    stored for more than one element (two writers handed out the same label).
    """
    chroma_dir = Path(chroma_dir)
    db = _open_ro(chroma_dir / "chroma.sqlite3")
    try:
        segment_id, segment_dir = _vector_segment_dir(chroma_dir, db, collection)
        saved = db.execute("select seq_id from max_seq_id where segment_id = ?", (segment_id,)).fetchone()
        saved_seq = int(saved[0]) if saved else 0
        pending = dict(
            db.execute(
                "select operation, count(*) from embeddings_queue where seq_id > ? group by operation",
                (saved_seq,),
            ).fetchall()
        )
    finally:
        db.close()

    result = VectorIndexCheck(segment_dir=segment_dir, pending=pending)
    header_path = segment_dir / "header.bin"
    if not header_path.exists():
        return result  # nothing saved yet: an index too small to have been persisted

    header = header_path.read_bytes()
    if len(header) < _HEADER.size:
        raise IndexRepairError(f"{header_path} is truncated")
    (version, off_level0, _max_elements, count, per_element, label_offset,
     *_rest) = _HEADER.unpack_from(header)
    if version != 1:
        raise IndexRepairError(f"Unsupported hnswlib index version {version} in {header_path}")

    data_path = segment_dir / "data_level0.bin"
    if data_path.stat().st_size < count * per_element:
        raise IndexRepairError(f"{data_path} is shorter than its header says")

    meta = load_index_metadata(segment_dir / "index_metadata.pickle")
    if meta.complete:
        label_to_id: dict[int, str] = meta.data["label_to_id"]
    else:
        # The cut usually falls in label_to_id, which is saved after
        # id_to_label; its inverse is the complete map.
        result.metadata_truncated = True
        label_to_id = {label: doc_id for doc_id, label in meta.id_to_label.items()}
    result.ids_mapped = len(label_to_id)
    result.elements = count

    seen: dict[int, int] = {}
    deleted: set[int] = set()
    chunk = max(1, (64 * 1024 * 1024) // per_element)
    with open(data_path, "rb") as f:
        for start in range(0, count, chunk):
            n = min(chunk, count - start)
            f.seek(start * per_element)
            block = f.read(n * per_element)
            for i in range(n):
                base = i * per_element
                label = struct.unpack_from("<Q", block, base + label_offset)[0]
                seen[label] = seen.get(label, 0) + 1
                if block[base + off_level0 + 2] & _DELETE_MARK:
                    deleted.add(label)

    duplicated = {label for label, n in seen.items() if n > 1}
    missing = {label for label in label_to_id if label not in seen}
    result.duplicate_labels = len(duplicated)
    result.missing_labels = len(missing)
    result.untrusted_ids = {
        label_to_id[label] for label in (duplicated | missing) if label in label_to_id
    }
    return result


def index_collections(chroma_dir: str | os.PathLike, collection: str = "zotero_library") -> list[str]:
    """The collections of one index that exist in ``chroma_dir``: articles, then passages.

    An index keeps its passages in ``<collection>_passages`` once migrated
    (#826; the name ``chroma_client.passage_collection_name`` gives, repeated
    here so a check never imports ChromaDB). Every one of them is checked and
    rebuilt: a rebuild that copied the article collection alone would drop
    every passage.
    """
    db = _open_ro(Path(chroma_dir) / "chroma.sqlite3")
    try:
        found = {row[0] for row in db.execute("select name from collections")}
    finally:
        db.close()
    return [name for name in (collection, f"{collection}_passages") if name in found]


def check_index(chroma_dir: str | os.PathLike, collection: str = "zotero_library") -> VectorIndexCheck:
    """:func:`check_vector_index` over every collection of the index, as one result.

    Counts are summed, untrusted ids joined; ``segment_dir`` is the article
    collection's. ``pending`` is ChromaDB's one log, so the largest count per
    operation is kept rather than a sum.
    """
    names = index_collections(chroma_dir, collection) or [collection]
    checks = [check_vector_index(chroma_dir, name) for name in names]
    combined = VectorIndexCheck(segment_dir=checks[0].segment_dir)
    for check in checks:
        combined.elements += check.elements
        combined.ids_mapped += check.ids_mapped
        combined.duplicate_labels += check.duplicate_labels
        combined.missing_labels += check.missing_labels
        combined.untrusted_ids |= check.untrusted_ids
        combined.metadata_truncated = combined.metadata_truncated or check.metadata_truncated
        for op, n in check.pending.items():
            combined.pending[op] = max(combined.pending.get(op, 0), n)
    return combined


def rebuild_vector_index(
    chroma_dir: str | os.PathLike,
    work_dir: str | os.PathLike,
    collection: str = "zotero_library",
    skip_items: set[str] | None = None,
    batch_size: int = 1000,
    progress: Progress = print,
    seed: int = 0,
) -> dict:
    """Write a fresh copy of the index into ``work_dir`` from ``chroma_dir``.

    ``chroma_dir`` is only read: it is first copied to ``work_dir/source``,
    whose pending deletes are dropped from the log (the metadata already
    reflects them, and replaying one that touches a damaged label is exactly
    what fails). Every record of every collection of the index (articles, and
    passages once they have their own collection, see
    :func:`index_collections`) is then copied — id, vector, text, metadata —
    into ``work_dir/chroma_db``, in random order (see below), except all
    records of ``skip_items`` and of any item whose vectors cannot be read,
    in whichever collection. Returns counts and the items left out; they are
    indexed again by the next update.
    """
    import chromadb
    from chromadb.config import Settings

    chroma_dir = Path(chroma_dir)
    work_dir = Path(work_dir)
    source = work_dir / "source"
    target = work_dir / "chroma_db"
    if target.exists() or source.exists():
        raise IndexRepairError(f"{work_dir} already holds a rebuild; remove it or pick another folder")
    if not (chroma_dir / "chroma.sqlite3").exists():
        raise IndexRepairError(f"No index at {chroma_dir}")
    names = index_collections(chroma_dir, collection) or [collection]
    work_dir.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    progress(f"Copying the index to {source} ...")
    shutil.copytree(chroma_dir, source)

    dropped = 0
    db = sqlite3.connect(source / "chroma.sqlite3")
    try:
        for name in names:
            segment_id, _ = _vector_segment_dir(source, db, name)
            saved = db.execute("select seq_id from max_seq_id where segment_id = ?", (segment_id,)).fetchone()
            saved_seq = int(saved[0]) if saved else 0
            dropped += db.execute(
                "delete from embeddings_queue where seq_id > ? and operation = ?",
                (saved_seq, _DELETE_OP),
            ).rowcount
        db.commit()
    finally:
        db.close()
    if dropped:
        progress(f"Dropped {dropped} pending deletes from the copy's log.")

    # ChromaDB will not open an index whose id map was cut short by an
    # interrupted save; give the copy a complete one first.
    db = sqlite3.connect(source / "chroma.sqlite3")
    try:
        for name in names:
            _, segment_dir = _vector_segment_dir(source, db, name)
            pickle_path = segment_dir / "index_metadata.pickle"
            if pickle_path.exists():
                meta = load_index_metadata(pickle_path)
                if not meta.complete:
                    kept = restore_index_metadata(segment_dir, db, name, meta)
                    progress(f"The id map of {name} was cut short; rebuilt it in the copy with {kept} ids.")
    finally:
        db.close()

    settings = Settings(anonymized_telemetry=False, allow_reset=False)
    src_client = chromadb.PersistentClient(path=str(source), settings=settings)
    dst_client = chromadb.PersistentClient(path=str(target), settings=settings)
    skip = set(skip_items or ())

    plans: list[tuple[str, Any, Any, list[str], list[str]]] = []
    all_ids: list[str] = []
    for name in names:
        src = src_client.get_collection(name)
        # No embedding function: the collection's stored configuration names
        # none, as in an index zotero-mcp created, so its own client opens it
        # with whatever embedding model is configured. Graph parameters: see
        # REBUILD_HNSW.
        dst = dst_client.create_collection(
            name, embedding_function=None, configuration={"hnsw": dict(REBUILD_HNSW)}
        )
        ids: list[str] = []
        offset = 0
        while True:
            page = src.get(include=[], limit=10000, offset=offset)["ids"]
            if not page:
                break
            ids.extend(page)
            offset += len(page)
        # Random insertion order. A paper's passages are near-duplicates of one
        # another, and an HNSW graph built one paper at a time links each such
        # cluster mostly to itself: searches that enter one cannot leave it. A
        # rebuild that copied paper by paper returned 200 passages from two books
        # for a query whose answer was in a third. Shuffled, the graph keeps the
        # long-range links search needs.
        order = [i for i in ids if _item_key(i) not in skip]
        random.Random(seed).shuffle(order)
        plans.append((name, src, dst, ids, order))
        all_ids.extend(ids)
    progress(f"{len(all_ids)} records in the index ({', '.join(names)}).")
    left_out = sorted({_item_key(i) for i in all_ids} & skip)

    copied = 0
    failed_ids: list[str] = []

    def copy_ids(src: Any, dst: Any, ids: list[str]) -> None:
        nonlocal copied
        try:
            got = src.get(ids=ids, include=["embeddings", "documents", "metadatas"])
        except Exception:
            if len(ids) == 1:
                failed_ids.append(ids[0])
                return
            mid = len(ids) // 2
            copy_ids(src, dst, ids[:mid])
            copy_ids(src, dst, ids[mid:])
            return
        if got["ids"]:
            dst.add(
                ids=got["ids"],
                embeddings=got["embeddings"],
                documents=got["documents"],
                metadatas=got["metadatas"],
            )
            copied += len(got["ids"])

    total = sum(len(order) for *_rest, order in plans)
    for _name, src, dst, _ids, order in plans:
        for start in range(0, len(order), batch_size):
            copy_ids(src, dst, order[start:start + batch_size])
            if (start // batch_size) % 10 == 0 or start + batch_size >= len(order):
                progress(f"  {copied} of {total} records copied")

    # An item with any unreadable record is left out whole, in every
    # collection, so the next update re-indexes it completely rather than
    # serving half of it.
    failed_items = sorted({_item_key(i) for i in failed_ids})
    if failed_items:
        failed_set, failed_id_set = set(failed_items), set(failed_ids)
        for _name, _src, dst, _ids, order in plans:
            partial = [i for i in order if _item_key(i) in failed_set and i not in failed_id_set]
            for start in range(0, len(partial), batch_size):
                dst.delete(ids=partial[start:start + batch_size])
            copied -= len(partial)

    count = sum(dst.count() for _name, _src, dst, _ids, _order in plans)
    if count != copied:
        raise IndexRepairError(f"The new index holds {count} records, expected {copied}")
    for _name, _src, dst, _ids, _order in plans:
        probe = dst.get(limit=1, include=["embeddings"])
        if probe["ids"]:
            dst.query(query_embeddings=[list(probe["embeddings"][0])], n_results=1, include=[])

    left_out = sorted(set(left_out) | set(failed_items))
    elapsed = time.monotonic() - started
    progress(f"Done in {elapsed / 60:.1f} min: {copied} records copied, {len(left_out)} item(s) left out.")
    return {
        "target": str(target),
        "source_copy": str(source),
        "collections": names,
        "passages": len(all_ids),
        "copied": copied,
        "left_out_items": left_out,
        "unreadable_items": failed_items,
        "dropped_pending_deletes": dropped,
    }


def _main(argv: list[str]) -> int:
    """``python -m zotero_mcp.index_repair <request.json>``: run one rebuild.

    Used by ``zotero-mcp db-rebuild-vectors``, which runs the rebuild in a
    child process so every ChromaDB file handle is closed before it swaps the
    folders. Writes ``rebuild-result.json`` next to the request.
    """
    import json

    request_path = Path(argv[0])
    request = json.loads(request_path.read_text())
    try:
        result = rebuild_vector_index(
            request["chroma_dir"],
            request["work_dir"],
            skip_items=set(request.get("skip_items") or ()),
        )
    except IndexRepairError as e:
        print(f"Rebuild failed: {e}")
        return 2
    (request_path.parent / "rebuild-result.json").write_text(json.dumps(result))
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv[1:]))
