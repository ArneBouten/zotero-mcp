"""The local scan with the shared index log on (two computers, zotero_mcp.index_sync).

Records are keyed by their own Zotero item (#826): an item's bibliographic
record by its key, a file's record and passages by the attachment's key. A
record the other computer claimed is left to it, and so are the files of an
item whose selected file Zotero has not downloaded here yet and that has no
record either; the rest is claimed before any file is read
(``ZoteroSemanticSearch._leave_to_other_computer``).
"""

import sys

import pytest

if sys.version_info >= (3, 14):
    pytest.skip("chromadb is incompatible with Python 3.14+", allow_module_level=True)

from _scan_fakes import target  # noqa: E402
from test_failed_marker_retry import FakeChromaClient, FakeReader  # noqa: E402

from zotero_mcp import semantic_search  # noqa: E402

PDF_ROW = ("ATTKEY1", "storage:paper.pdf", "application/pdf")
HTML_ROW = ("ATTHTML", "storage:page.html", "text/html")


class FileReader(FakeReader):
    """The item's attachments in Zotero's database (``rows``) and the files on disk (``targets``)."""

    def __init__(self, rows=(PDF_ROW,), on_disk=("ATTKEY1",), categories=None):
        super().__init__(attachments=[])
        categories = categories or {}
        self.rows = {1: [list(r) for r in rows]}
        self.targets = {1: [target(key, category=categories.get(key, "pdf")) for key in on_disk]}


class FakeSync:
    def __init__(self, theirs=(), waiting_files=True):
        self.theirs = set(theirs)
        self.waiting_files = waiting_files
        self.claimed, self.arrived, self.missing = [], [], []
        self.reader = None
        self.read_before_claim = None

    def claimed_elsewhere(self, keys):
        return {k for k in keys if k in self.theirs}

    def claim(self, keys):
        self.claimed += list(keys)
        self.read_before_claim = self.reader.extract_calls

    def files_arrived(self, keys):
        self.arrived += list(keys)

    def still_waiting_for_files(self, keys):
        self.missing += list(keys)
        return set(keys) if self.waiting_files else set()


class Chroma(FakeChromaClient):
    def __init__(self, existing=()):
        super().__init__(None)
        self.existing = set(existing)

    def get_existing_ids(self, ids):
        return {i for i in ids if i in self.existing}


def _scan(monkeypatch, sync, reader=None, existing=()):
    monkeypatch.setattr(semantic_search, "get_zotero_client", lambda: object())
    monkeypatch.setattr(semantic_search, "is_local_mode", lambda: True)
    reader = reader or FileReader()
    sync.reader = reader
    monkeypatch.setattr(semantic_search, "LocalZoteroReader", lambda *a, **kw: reader)
    chroma = Chroma(existing)
    chroma.index_sync = sync
    search = semantic_search.ZoteroSemanticSearch(chroma_client=chroma)
    monkeypatch.setattr(search, "_get_items_from_api", lambda *a, **kw: pytest.fail("API fallback"))
    search._deferred_items = 0
    items = search._get_items_from_source(extract_fulltext=True, chroma_client=chroma, force_rebuild=False)
    return items, reader, search


def _keys(items):
    return [item["key"] for item in items]


def test_new_paper_is_claimed_by_record_key_then_read(monkeypatch):
    sync = FakeSync()
    items, reader, search = _scan(monkeypatch, sync)
    assert _keys(items) == ["ITEMKEY1", "ATTKEY1"]
    assert sync.claimed == ["ATTKEY1", "ITEMKEY1"] and sync.arrived == ["ITEMKEY1"]
    assert sync.read_before_claim == 0, "a file was read before it was claimed"
    assert reader.extract_calls == 1 and search._deferred_items == 0


def test_file_claimed_by_the_other_computer_is_left_to_it(monkeypatch):
    sync = FakeSync(theirs={"ATTKEY1"})
    items, reader, search = _scan(monkeypatch, sync)
    assert _keys(items) == ["ITEMKEY1"] and reader.extract_calls == 0
    assert sync.claimed == ["ITEMKEY1"] and search._deferred_items == 1


def test_paper_claimed_whole_by_the_other_computer_is_left_to_it(monkeypatch):
    sync = FakeSync(theirs={"ITEMKEY1", "ATTKEY1"})
    items, reader, search = _scan(monkeypatch, sync)
    assert items == [] and reader.extract_calls == 0
    assert sync.claimed == [] and search._deferred_items == 1


def test_paper_whose_file_is_not_here_yet_waits(monkeypatch):
    sync = FakeSync()
    items, reader, search = _scan(monkeypatch, sync, FileReader(on_disk=()))
    # Its bibliographic record is the same on both computers; only the file waits.
    assert _keys(items) == ["ITEMKEY1"] and reader.extract_calls == 0
    assert sync.missing == ["ITEMKEY1"] and search._deferred_items == 1


def test_a_lower_priority_file_is_not_indexed_while_the_selected_one_is_missing(monkeypatch):
    """Indexing the HTML snapshot here would publish a record the computer with the PDF deletes."""
    sync = FakeSync()
    reader = FileReader(rows=(PDF_ROW, HTML_ROW), on_disk=("ATTHTML",), categories={"ATTHTML": "html"})
    items, reader, search = _scan(monkeypatch, sync, reader)
    assert _keys(items) == ["ITEMKEY1"] and reader.extract_calls == 0
    assert search._deferred_items == 1


def test_a_missing_file_with_a_record_already_copied_does_not_wait(monkeypatch):
    sync = FakeSync()
    items, reader, search = _scan(monkeypatch, sync, FileReader(on_disk=()), existing={"ATTKEY1"})
    assert sync.missing == [] and search._deferred_items == 0
    assert sync.arrived == ["ITEMKEY1"]


def test_after_the_wait_a_paper_without_its_file_is_indexed_anyway(monkeypatch):
    sync = FakeSync(waiting_files=False)
    items, reader, search = _scan(monkeypatch, sync, FileReader(on_disk=()))
    assert _keys(items) == ["ITEMKEY1"]
    assert sync.claimed == ["ITEMKEY1"] and search._deferred_items == 0
