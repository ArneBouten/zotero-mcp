"""Regression: item-level metadata lookup must find chunked records.

With passage chunking enabled, items are indexed only under their chunk ids
(``<key>#<n>``). ``get_document_metadata`` looked the item up by its bare key,
which never matched, so the local-fulltext skip-check in ``_get_items_from_local_db``
treated every already-indexed item as new and re-extracted plus re-embedded the
entire library on every update.
"""

import sys

import pytest

if sys.version_info >= (3, 14):
    pytest.skip(
        "chromadb currently relies on pydantic v1 paths that are incompatible with Python 3.14+",
        allow_module_level=True,
    )

from zotero_mcp.chroma_client import ChromaClient


class FakeCollection:
    """Stand-in for a Chroma collection with exact-id `get` semantics."""

    def __init__(self, store):
        self.store = store

    def get(self, ids, include=None):
        found = [i for i in ids if i in self.store]
        return {"ids": found, "metadatas": [self.store[i] for i in found]}


def _client(store):
    client = object.__new__(ChromaClient)
    client.route_passages = False
    client.collection = FakeCollection(store)
    return client


def test_finds_chunked_item_by_bare_key():
    """A chunked item is found by its item key, via chunk 0."""
    client = _client({
        "ABCD1234#0": {"item_key": "ABCD1234", "date_modified": "2025-05-07T09:58:54Z"},
        "ABCD1234#1": {"item_key": "ABCD1234", "date_modified": "2025-05-07T09:58:54Z"},
    })

    metadata = client.get_document_metadata("ABCD1234")

    assert metadata is not None
    assert metadata["date_modified"] == "2025-05-07T09:58:54Z"


def test_finds_unchunked_item_by_bare_key():
    """Item-level (unchunked) records keep working."""
    client = _client({"ABCD1234": {"item_key": "ABCD1234", "date_modified": "2025-05-07T09:58:54Z"}})

    metadata = client.get_document_metadata("ABCD1234")

    assert metadata is not None
    assert metadata["date_modified"] == "2025-05-07T09:58:54Z"


def test_returns_none_for_unindexed_item():
    """An item that is not indexed is still reported as absent."""
    client = _client({"OTHER999#0": {"item_key": "OTHER999"}})

    assert client.get_document_metadata("ABCD1234") is None


def test_a_failing_read_is_an_error_not_an_unindexed_item():
    """A damaged index must stop the update scan, not look empty.

    Treating the error as "not indexed" sent every item back for embedding
    into an index that then hung on the next read.
    """
    import pytest

    from zotero_mcp.chroma_client import IndexReadError

    client = _client({})

    def broken_get(**kwargs):
        raise RuntimeError("Failed to apply logs to the hnsw segment writer")

    client.collection.get = broken_get
    with pytest.raises(IndexReadError, match="db-check"):
        client.get_document_metadata("ABCD1234")


def test_a_failing_bulk_read_is_an_error_not_unindexed_items():
    """The bulk lookup a whole-library scan uses must fail as the single one does.

    It used to log the error and answer with what it had read so far, so an
    unreadable index looked like a library of unindexed items and the scan
    re-embedded them into it.
    """
    import pytest

    from zotero_mcp.chroma_client import IndexReadError

    client = _client({"ABCD1234": {"item_key": "ABCD1234"}})

    def broken_get(**kwargs):
        raise RuntimeError("Failed to apply logs to the hnsw segment writer")

    client.collection.get = broken_get
    with pytest.raises(IndexReadError, match="db-check"):
        client.get_documents_metadata(["ABCD1234", "EFGH5678"])


def test_a_failing_record_read_stops_the_scan_as_an_index_error():
    """``get_metadatas`` (the local scan's stored-state read) fails as IndexReadError.

    A raw ChromaDB error there sent the local scan to the API fallback, which
    then embedded into the index that had just failed to read.
    """
    import pytest

    from zotero_mcp.chroma_client import IndexReadError

    client = _client({"ABCD1234": {"item_key": "ABCD1234"}})

    def broken_get(**kwargs):
        raise RuntimeError("Error executing plan: Internal error: Error finding id")

    client.collection.get = broken_get
    with pytest.raises(IndexReadError, match="db-check"):
        client.get_metadatas(["ABCD1234"])
