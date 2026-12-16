"""Give indexed passages their printed page, heading, chapter and section.

Metadata only: the passages' text and embeddings are not touched, so nothing
is re-embedded and nothing costs embedding money. Items are re-read when their
passages carry no labels of the current ``structure.STRUCTURE_VERSION`` (new
or re-indexed items, or after an upgrade); ``force`` re-reads everything.

Gemini (optional, ``semantic_search.structure.gemini``) judges the heading
candidates of PDFs whose bookmarks do not describe their sections. Its answers
are cached per file, so a second run costs nothing.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from zotero_mcp import structure as st
from zotero_mcp.gemini_util import DEFAULT_MODEL

logger = logging.getLogger(__name__)

#: Gemini failures in a row after which a run stops asking it.
GEMINI_STOP_AFTER = 10



def structure_dir() -> Path:
    from zotero_mcp.fulltext_fetch import config_dir

    return config_dir() / "structure"


def structure_config(config_path: str | None) -> dict:
    """``semantic_search.structure`` from the config file."""
    try:
        from zotero_mcp.cli import _semantic_config_path

        path = Path(config_path) if config_path else _semantic_config_path(None)
        with open(path, encoding="utf-8") as f:
            return (json.load(f).get("semantic_search") or {}).get("structure") or {}
    except Exception:
        return {}


def shared_cache_dir() -> Path:
    """Where arne.65 kept Gemini's structure answers in the shared folder, one file each."""
    from zotero_mcp.fulltext_fetch import shared_dir

    return shared_dir() / "structure" / "gemini-cache"


def shared_answers_dir() -> Path:
    """Gemini's structure answers in the shared folder, a few files per computer."""
    from zotero_mcp.fulltext_fetch import shared_dir

    return shared_dir() / "structure" / "answers"


def shared_answer_store():
    from zotero_mcp.answer_store import AnswerStore

    return AnswerStore("structure", shared_answers_dir(),
                       legacy_dirs=[shared_cache_dir(), structure_dir() / "gemini-cache"])


class _Cache:
    """Gemini answers per (file, prompt version), on disk.

    With the shared store on (``semantic_search.shared_store.enabled``), answers
    are kept in the shared folder (:class:`zotero_mcp.answer_store.AnswerStore`:
    a few append-only files per computer), so the other computer labels the same
    PDF the same way without asking Gemini again; answers kept one file each,
    shared or local, are still read.
    """

    def __init__(self, shared: bool = False) -> None:
        self.dir = structure_dir() / "gemini-cache"
        self.store = None
        if shared:
            try:
                self.store = shared_answer_store()
            except Exception as e:
                logger.warning(f"Shared structure answers unavailable ({e}); using this computer's cache.")

    def get(self, key: str) -> str | None:
        if self.store is not None:
            return self.store.get(key)
        try:
            return (self.dir / f"{key}.json").read_text(encoding="utf-8")
        except OSError:
            return None

    def put(self, key: str, value: str) -> None:
        if self.store is not None:
            try:
                self.store.put(key, value)
                return
            except Exception as e:
                logger.warning(f"Could not add to the shared structure answers: {e}")
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            (self.dir / f"{key}.json").write_text(value, encoding="utf-8")
        except OSError:
            pass


def _item_fields(reader, key: str) -> dict:
    if hasattr(reader, "run"):   # a SerialReader: query on its own thread
        return reader.run(lambda r: _item_fields_direct(r, key))
    return _item_fields_direct(reader, key)


def _item_fields_direct(reader, key: str) -> dict:
    out = {"pages": "", "title": "", "itemType": ""}
    try:
        conn = reader._get_connection()
        rows = conn.execute(
            """SELECT f.fieldName, v.value FROM items i
               JOIN itemData d ON d.itemID = i.itemID
               JOIN fieldsCombined f ON f.fieldID = d.fieldID
               JOIN itemDataValues v ON v.valueID = d.valueID
               WHERE i.key = ? AND f.fieldName IN ('pages', 'title')""", (key,)).fetchall()
        for name, value in rows:
            out[name] = value or ""
        row = conn.execute("""SELECT t.typeName FROM items i JOIN itemTypesCombined t ON t.itemTypeID = i.itemTypeID
                              WHERE i.key = ?""", (key,)).fetchone()
        if row:
            out["itemType"] = row[0]
    except Exception as e:
        logger.debug("item fields for %s: %s", key, e)
    return out


def _pdf_for(reader, key: str, attachment_keys: str = "") -> Path | None:
    """The PDF that was indexed (its key is in the passage metadata), else the item's first PDF."""
    import re

    for att in [a for a in re.split(r"[,;\s]+", attachment_keys or "") if a]:
        try:
            path = reader.resolve_attachment_file(att)
        except Exception:
            path = None
        if path and str(path).lower().endswith(".pdf"):
            return Path(path)
    try:
        atts = reader.get_attachment_paths(key)
    except Exception:
        return None
    pdfs = [a["resolved_path"] for a in atts
            if a.get("exists") and a.get("resolved_path") and str(a["resolved_path"]).lower().endswith(".pdf")]
    return Path(pdfs[0]) if pdfs else None


def _passage_collections(index) -> list:
    """The collections that may hold passages: a ChromaClient's (articles, then
    passages once an index keeps them apart, #826), or one collection as given."""
    collections = getattr(index, "collections", None)
    if callable(collections) and hasattr(index, "collection"):
        return list(collections())
    collection = getattr(index, "collection", None)
    return [collection] if collection is not None else [index]


def _chunks(index, key: str) -> list[dict]:
    """Every passage of one record key, in order.

    A file's passages are keyed by its attachment key (#826); passages written
    before that by their parent item, which is then the key. Either way the
    passages carry the key as their own ``item_key``.
    """
    from zotero_mcp.semantic_search import _passage_body

    rows = []
    for collection in _passage_collections(index):
        res = collection.get(where={"$and": [{"item_key": key}, {"chunk_index": {"$gte": 0}}]},
                             include=["metadatas", "documents"])
        for cid, meta, doc in zip(res.get("ids") or [], res.get("metadatas") or [], res.get("documents") or []):
            meta = meta or {}
            rows.append({"id": cid, "meta": meta, "body": _passage_body(doc or "", meta)})
    rows.sort(key=lambda r: int(r["meta"].get("chunk_index", 0)))
    return rows


def items_to_label(index, force: bool = False, retry_gemini: bool = False) -> list[str]:
    """Record keys whose first passage carries no current structure labels (or, with
    ``retry_gemini``, labels made by the rules because Gemini failed).

    A file's key for passages written per file (#826), the parent's for older ones.
    """
    keys = []
    seen = set()
    for collection in _passage_collections(index):
        ids = sorted(collection.get(include=[]).get("ids") or [])
        first = [i for i in ids if i.endswith("#0")]
        for start in range(0, len(first), 2000):
            res = collection.get(ids=first[start:start + 2000], include=["metadatas"])
            for cid, meta in zip(res.get("ids") or [], res.get("metadatas") or []):
                key = cid.split("#", 1)[0]
                if key in seen:
                    continue
                seen.add(key)
                meta = meta or {}
                if force or int(meta.get("structure_v") or 0) < st.STRUCTURE_VERSION \
                        or (retry_gemini and meta.get("structure_gemini") == "failed"):
                    keys.append(key)
    return keys


def _owner_and_pdf(reader, key: str, meta: dict) -> tuple[str, Path | None]:
    """``(item whose fields describe the passages, the PDF they were cut from)``.

    A file's passages (#826) name their parent in ``parent_hint`` ("" for a
    standalone file) and were cut from the attachment ``key`` itself. Older
    passages are keyed by their parent and name the indexed file in
    ``attachment_keys``.
    """
    if "parent_hint" in meta and "title" not in meta:
        owner = meta.get("parent_hint") or key
        try:
            path = reader.resolve_attachment_file(key)
        except Exception:
            path = None
        pdf = Path(path) if path and str(path).lower().endswith(".pdf") else None
        return owner, pdf
    return key, _pdf_for(reader, key, str(meta.get("attachment_keys") or ""))


def run(*, keys: list[str] | None = None, limit: int | None = None, config_path: str | None = None,
        gemini: bool | None = None, dry_run: bool = False, force: bool = False, workers: int = 3,
        log: Callable[[str], None] = print, search=None, reader=None, ask=None) -> dict:
    """Label the passages of ``keys`` (default: every item that needs it)."""
    if search is None:
        from zotero_mcp.semantic_search import create_semantic_search

        search = create_semantic_search(config_path)
    if reader is None:
        from zotero_mcp.local_db import get_serial_reader

        reader = get_serial_reader()
    collection = search.chroma_client
    cfg = structure_config(config_path)
    use_gemini = cfg.get("gemini", False) if gemini is None else gemini
    model = cfg.get("gemini_model") or DEFAULT_MODEL
    thinking = cfg.get("gemini_thinking") or "low"
    from zotero_mcp.embedding_store import enabled_in_config_file

    cache = _Cache(shared=enabled_in_config_file(config_path))
    if use_gemini and ask is None:
        try:
            raw_ask = st.gemini_asker(model, search.chroma_client.embedding_config, thinking=thinking)
        except Exception as e:
            log(f"Gemini unavailable ({type(e).__name__}: {e}); using bookmarks and rules only.")
            raw_ask = None
        ask = raw_ask

    todo = keys or items_to_label(collection, force=force, retry_gemini=bool(ask))
    if limit:
        todo = todo[:limit]
    log(f"{len(todo)} item(s) to label{' (dry run: nothing is written)' if dry_run else ''}"
        f"{'; Gemini: ' + model if ask else '; no Gemini'}.")
    totals: Counter = Counter()
    samples: list[dict] = []
    started = time.monotonic()
    #: Gemini failing many times in a row (a daily limit, a spending cap, no network):
    #: stop asking for the rest of the run; those items are retried next time.
    gemini_state = {"in_a_row": 0, "stopped": ""}
    lock = threading.Lock()

    def one(key: str) -> dict:
        chunks = _chunks(collection, key)
        if not chunks:
            return {"key": key, "skip": "not indexed"}
        owner, pdf = _owner_and_pdf(reader, key, chunks[0]["meta"]) if reader is not None else (key, None)
        fields = _item_fields(reader, owner) if reader else {}
        item_type = fields.get("itemType") or chunks[0]["meta"].get("item_type", "")
        has_pages = any(c["meta"].get("page") is not None for c in chunks)
        structure = None
        if not has_pages:
            pdf = None
        unreadable = False
        if pdf:
            scan = st.read_pdf(pdf)
            unreadable = scan is None
            if scan:
                cached_ask = None
                if ask is not None:
                    sig = st.file_signature(pdf)

                    def cached_ask(prompt, _sig=sig):
                        # Per file and exact prompt: a changed prompt, or the bookmark check and
                        # the candidate list of the same file, are asked separately.
                        tag = hashlib.sha1(prompt.encode("utf-8")).hexdigest()[:12]
                        ck = f"{_sig}-{tag}-{model.replace('/', '_')}"
                        hit = cache.get(ck)
                        if hit is not None:
                            return hit
                        if gemini_state["stopped"]:
                            raise RuntimeError(f"Gemini stopped for this run: {gemini_state['stopped']}")
                        try:
                            answer = ask(prompt)
                        except Exception as e:
                            with lock:
                                gemini_state["in_a_row"] += 1
                                if gemini_state["in_a_row"] >= GEMINI_STOP_AFTER and not gemini_state["stopped"]:
                                    gemini_state["stopped"] = f"{type(e).__name__}: {str(e)[:200]}"
                                    log(f"  Gemini failed {GEMINI_STOP_AFTER} times in a row; not asked again in this "
                                        f"run ({gemini_state['stopped']}). Those items are retried next time.")
                            raise
                        with lock:
                            gemini_state["in_a_row"] = 0
                        cache.put(ck, answer)
                        return answer
                structure = st.analyse(scan, item_type, fields.get("pages", ""), fields.get("title", ""),
                                       ask=cached_ask)
        metas, rep = st.label_passages(chunks, structure, item_type)
        for m in metas:
            # Rules stood in for Gemini: ask again next time.
            if structure is not None and structure.note.startswith("gemini failed"):
                m["structure_gemini"] = "failed"
            else:
                m.pop("structure_gemini", None)
        changed = [(c["id"], m) for c, m in zip(chunks, metas) if m != c["meta"]]
        return {"key": key, "type": item_type, "pdf": str(pdf) if pdf else "", "structure": structure,
                "unreadable": unreadable,
                "report": rep, "changed": changed, "chunks": chunks, "metas": metas}

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for n, res in enumerate(pool.map(one, todo), 1):
            key = res["key"]
            if res.get("skip"):
                totals["skipped"] += 1
                continue
            s = res["structure"]
            rep = res["report"]
            totals["items"] += 1
            why = "PDF unreadable" if res.get("unreadable") else "no PDF"
            totals[f"pages from {s.labels_from if s else why}"] += 1
            totals[f"headings from {s.headings_from if s else why}"] += 1
            totals["reference passages found by shape"] += rep.get("references", 0)
            if s and s.note.startswith("gemini failed"):
                totals["Gemini calls that failed"] += 1
                if totals["Gemini calls that failed"] == 1:
                    log(f"  Gemini failed: {s.note} (model {model}); headings fall back to rules.")
            if rep.get("mismatch"):
                totals["headings not found in the indexed text"] += 1
            if res["changed"] and not dry_run:
                ids = [cid for cid, _m in res["changed"]]
                search.chroma_client.update_metadatas(ids, [m for _c, m in res["changed"]], replace=True)
            totals["passages updated" if not dry_run else "passages that would change"] += len(res["changed"])
            heads = len(s.headings) if s else 0
            if not s:
                log(f"[{n}/{len(todo)}] {key} ({res['type']}): {why}; "
                    f"{len(res['changed'])} passage(s) changed (reference lists only)")
                continue
            log(f"[{n}/{len(todo)}] {key} ({res['type']}): pages {s.labels_from if s else '-'}, "
                f"{heads} headings from {s.headings_from if s else '-'}"
                f"{', ' + s.note if s and s.note else ''}; {len(res['changed'])} passage(s) changed")
            if len(samples) < 60:
                samples.append(res)
    totals["minutes"] = round((time.monotonic() - started) / 60, 1)
    from zotero_mcp.gemini_util import usage_summary

    sync = getattr(search.chroma_client, "index_sync", None)
    if sync is not None and sync.pending and not dry_run:
        try:  # the other computer copies the new labels
            sync.publish()
        except Exception as e:
            logger.warning(f"Publishing the new labels to the shared index log failed: {e}")
    usage = usage_summary()
    report_path = _write_report(totals, samples, dry_run, usage)
    log(f"Done. {dict(totals)}")
    if usage:
        log(f"Gemini: {usage}")
    if report_path:
        log(f"Report: {report_path}")
    return {"totals": dict(totals), "report": report_path}


def _write_report(totals: Counter, samples: list[dict], dry_run: bool, usage: str = "") -> str | None:
    lines = [f"# Passage labels ({_dt.datetime.now():%Y-%m-%d %H:%M}){' — dry run' if dry_run else ''}", ""]
    for k, v in sorted(totals.items()):
        lines.append(f"- {k}: {v}")
    if usage:
        lines.append(f"- Gemini usage: {usage}")
    lines += ["", "## Examples to check", ""]
    for res in samples:
        s = res["structure"]
        lines.append(f"### {res['key']} ({res['type']}) — {Path(res['pdf']).name if res['pdf'] else 'no PDF'}")
        if s:
            labels = s.labels or []
            shown = ", ".join(f"PDF {i + 1} = p. {lab}" for i, lab in enumerate(labels[:3]) if lab)
            lines.append(f"- Printed pages: {s.labels_from}{' (' + shown + ')' if shown else ''}")
            lines.append(f"- Headings from {s.headings_from}{' — ' + s.note if s.note else ''}:")
            for h in s.headings[:40]:
                lines.append(f"  - {'  ' * (h.level - 1)}PDF p. {h.page}: {h.text} → {h.section or '-'}")
        seen = set()
        for c, m in zip(res["chunks"], res["metas"]):
            tag = (m.get("section"), m.get("heading"))
            if tag in seen:
                continue
            seen.add(tag)
            lines.append(f"  - passage {m.get('chunk_index')} (PDF p. {m.get('page')}, printed "
                         f"{m.get('page_label', '-')}): {m.get('section') or '-'} | {m.get('heading') or '-'}")
            if len(seen) > 25:
                break
        lines.append("")
    try:
        runs = structure_dir() / "runs"
        runs.mkdir(parents=True, exist_ok=True)
        path = runs / f"{_dt.datetime.now():%Y%m%d-%H%M%S}.md"
        path.write_text("\n".join(lines), encoding="utf-8")
        return str(path)
    except OSError:
        return None
