"""Tests for the vector-index check and rebuild (zotero_mcp.index_repair).

The damage they model is what two processes writing the same persistent
ChromaDB index leave behind: an hnswlib label stored for two elements, and an
id whose label no element holds any more. It is made here by editing the
saved files directly, which is deterministic, rather than by racing writers.
"""

import random
import struct

import pytest

chromadb = pytest.importorskip("chromadb")

from zotero_mcp.index_repair import (  # noqa: E402
    _HEADER,
    REBUILD_HNSW,
    check_vector_index,
    rebuild_vector_index,
)

COLLECTION = "zotero_library"
DIM = 8


def _build(path, items=300, chunks=4):
    """An index of `items` items with `chunks` passages each, saved to disk."""
    client = chromadb.PersistentClient(path=str(path))
    col = client.create_collection(COLLECTION, embedding_function=None)
    rng = random.Random(7)
    ids = [f"I{i:04d}#{c}" for i in range(items) for c in range(chunks)]
    for start in range(0, len(ids), 200):
        batch = ids[start:start + 200]
        col.add(
            ids=batch,
            embeddings=[[rng.random() for _ in range(DIM)] for _ in batch],
            documents=[f"text of {i}" for i in batch],
            metadatas=[{"item_key": i.split("#")[0]} for i in batch],
        )
    return ids


def _segment(path):
    check = check_vector_index(path)
    return check.segment_dir


def _duplicate_label(segment_dir, src_element, dst_element):
    """Write element src's label over element dst's, as a lost write would."""
    header = (segment_dir / "header.bin").read_bytes()
    fields = _HEADER.unpack_from(header)
    per_element, label_offset = fields[4], fields[5]
    with open(segment_dir / "data_level0.bin", "r+b") as f:
        f.seek(src_element * per_element + label_offset)
        label = f.read(8)
        f.seek(dst_element * per_element + label_offset)
        overwritten = struct.unpack("<Q", f.read(8))[0]
        f.seek(dst_element * per_element + label_offset)
        f.write(label)
    return struct.unpack("<Q", label)[0], overwritten


@pytest.fixture
def index(tmp_path):
    path = tmp_path / "chroma_db"
    ids = _build(path)
    return path, ids


def test_a_healthy_index_checks_clean(index):
    path, ids = index
    check = check_vector_index(path)
    assert check.healthy
    assert check.elements >= 1000  # saved at ChromaDB's 1000-change threshold
    assert check.duplicate_labels == check.missing_labels == 0


def test_check_finds_duplicated_and_missing_labels(index):
    path, ids = index
    seg = _segment(path)
    label, overwritten = _duplicate_label(seg, 10, 11)
    check = check_vector_index(path)
    assert not check.healthy
    assert check.duplicate_labels == 1
    assert check.missing_labels == 1
    # Both the twice-stored label's id and the id whose label vanished.
    assert len(check.untrusted_ids) == 2
    assert all(i.split("#")[0] in check.untrusted_items for i in check.untrusted_ids)


def test_rebuild_leaves_out_damaged_items_and_is_clean(index, tmp_path):
    path, ids = index
    _duplicate_label(_segment(path), 10, 11)
    check = check_vector_index(path)
    bad_items = check.untrusted_items

    result = rebuild_vector_index(
        path, tmp_path / "work", skip_items=bad_items, progress=lambda m: None
    )

    target = result["target"]
    assert check_vector_index(target).healthy
    assert result["left_out_items"] == sorted(bad_items)
    expected = [i for i in ids if i.split("#")[0] not in bad_items]
    assert result["copied"] == len(expected)
    # The source is untouched; the copy is a separate folder.
    assert check_vector_index(path).untrusted_items == bad_items

    from chromadb.config import Settings

    col = chromadb.PersistentClient(
        path=target, settings=Settings(anonymized_telemetry=False, allow_reset=False)
    ).get_collection(COLLECTION)
    got = col.get(ids=expected[:5], include=["documents", "metadatas", "embeddings"])
    docs = dict(zip(got["ids"], got["documents"]))
    metas = dict(zip(got["ids"], got["metadatas"]))
    assert docs == {i: f"text of {i}" for i in expected[:5]}
    assert all(metas[i]["item_key"] == i.split("#")[0] for i in expected[:5])
    # Vectors are copied as stored: each passage still finds itself first.
    src = chromadb.PersistentClient(path=str(path)).get_collection(COLLECTION)
    original = src.get(ids=expected[:5], include=["embeddings"])
    for doc_id, vector in zip(original["ids"], original["embeddings"]):
        hit = col.query(query_embeddings=[list(vector)], n_results=1, include=[])["ids"][0][0]
        assert hit == doc_id
    assert col.configuration["hnsw"]["ef_search"] == REBUILD_HNSW["ef_search"]
    # Removals work again — the operation the damage used to break.
    col.delete(ids=expected[:50])
    assert col.count() == len(expected) - 50


def _cut_id_map(segment_dir, fraction):
    """Cut index_metadata.pickle short, as a save that dies part way does."""
    path = segment_dir / "index_metadata.pickle"
    raw = path.read_bytes()
    path.write_bytes(raw[: int(len(raw) * fraction)])
    return raw


def test_a_truncated_id_map_is_read_as_far_as_it_goes(index):
    import pickle

    from zotero_mcp.index_repair import load_index_metadata

    path, ids = index
    seg = _segment(path)
    whole = pickle.loads(_cut_id_map(seg, 0.6))
    meta = load_index_metadata(seg / "index_metadata.pickle")
    assert not meta.complete
    assert 0 < len(meta.id_to_label) <= len(whole["id_to_label"])
    assert all(whole["id_to_label"][i] == label for i, label in meta.id_to_label.items())


def test_check_reports_a_truncated_id_map(index):
    import pickle

    path, ids = index
    whole = pickle.loads(_cut_id_map(_segment(path), 0.9))
    check = check_vector_index(path)
    assert check.metadata_truncated and not check.healthy
    assert check.ids_mapped == len(whole["id_to_label"])  # the cut fell after id_to_label
    assert not check.untrusted_ids


def test_a_truncated_id_map_refuses_anything_but_plain_data(tmp_path):
    import pickle

    from zotero_mcp.index_repair import IndexRepairError, load_index_metadata

    path = tmp_path / "index_metadata.pickle"
    raw = pickle.dumps({"id_to_label": {"a": 1}, "extra": random.Random(1)})
    path.write_bytes(raw[:-3])
    with pytest.raises(IndexRepairError, match="plain data"):
        load_index_metadata(path)


@pytest.mark.parametrize("fraction", [0.9, 0.3])
def test_rebuild_restores_a_truncated_id_map(index, tmp_path, fraction):
    path, ids = index
    _cut_id_map(_segment(path), fraction)
    messages = []
    result = rebuild_vector_index(path, tmp_path / "work", progress=messages.append)

    assert any("cut short" in m for m in messages)
    assert check_vector_index(result["target"]).healthy
    lost = set(result["left_out_items"])
    assert result["copied"] == len([i for i in ids if i.split("#")[0] not in lost])
    if fraction == 0.9:
        assert not lost  # id_to_label came through whole
    else:
        assert lost and len(lost) < len({i.split("#")[0] for i in ids})
    # The damaged source is left as it was.
    assert check_vector_index(path).metadata_truncated


def test_rebuild_refuses_an_occupied_work_dir(index, tmp_path):
    from zotero_mcp.index_repair import IndexRepairError

    path, _ = index
    (tmp_path / "work" / "chroma_db").mkdir(parents=True)
    with pytest.raises(IndexRepairError):
        rebuild_vector_index(path, tmp_path / "work", progress=lambda m: None)


def test_status_reports_integrity_and_caches_it(index, monkeypatch):
    from zotero_mcp.tools import search as search_tools

    path, _ = index
    search_tools._INTEGRITY_CACHE.clear()
    assert search_tools._index_integrity(str(path), COLLECTION).startswith("intact")

    calls = []
    import zotero_mcp.index_repair as repair

    original = repair.check_vector_index

    def counting(*a, **kw):
        calls.append(1)
        return original(*a, **kw)

    monkeypatch.setattr(repair, "check_vector_index", counting)
    search_tools._index_integrity(str(path), COLLECTION)
    assert calls == []  # unchanged files: served from the cache

    _duplicate_label(_segment(path), 10, 11)
    line = search_tools._index_integrity(str(path), COLLECTION)
    assert line.startswith("DAMAGED") and "db-rebuild-vectors" in line


def test_status_integrity_is_silent_without_an_index(tmp_path):
    from zotero_mcp.tools import search as search_tools

    assert search_tools._index_integrity(None) is None
    assert search_tools._index_integrity(str(tmp_path)) is None


def test_rebuild_keeps_clustered_passages_findable(tmp_path):
    """Papers whose passages are near-duplicates must not trap the search.

    Copied paper by paper with ChromaDB's default graph settings, an index
    like this answered some queries with passages from the wrong papers
    only (recall@200 as low as 0). The rebuild shuffles and uses
    REBUILD_HNSW; recall of the exact top 50 must stay high for every query.
    """
    import numpy as np

    rng = np.random.default_rng(0)
    dim, papers, per = 256, 300, 60
    centers = rng.normal(size=(papers, dim))
    vectors = np.vstack([c + 0.25 * rng.normal(size=(per, dim)) for c in centers])
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    ids = [f"P{p:04d}#{i}" for p in range(papers) for i in range(per)]

    path = tmp_path / "chroma_db"
    col = chromadb.PersistentClient(path=str(path)).create_collection(
        COLLECTION, embedding_function=None
    )
    for start in range(0, len(ids), 1000):  # paper by paper, as updates write
        col.add(
            ids=ids[start:start + 1000],
            embeddings=vectors[start:start + 1000].tolist(),
            documents=["x"] * len(ids[start:start + 1000]),
        )

    result = rebuild_vector_index(path, tmp_path / "work", progress=lambda m: None)
    from chromadb.config import Settings

    rebuilt = chromadb.PersistentClient(
        path=result["target"], settings=Settings(anonymized_telemetry=False, allow_reset=False)
    ).get_collection(COLLECTION)

    queries = centers[rng.choice(papers, 20)] + 0.9 * rng.normal(size=(20, dim))
    queries /= np.linalg.norm(queries, axis=1, keepdims=True)
    recalls = []
    for q in queries:
        exact = {ids[i] for i in np.argsort(((vectors - q) ** 2).sum(1))[:50]}
        got = set(rebuilt.query(query_embeddings=[q.tolist()], n_results=50, include=[])["ids"][0])
        recalls.append(len(exact & got) / 50)
    # Built paper by paper with ChromaDB's defaults, data like this gave
    # min 0.00 over repeated runs (scripts in the PR description).
    assert min(recalls) >= 0.9, recalls


def test_check_and_rebuild_cover_the_passage_collection(tmp_path):
    """A migrated index keeps passages in their own collection (#826): both are checked and copied."""
    from chromadb.config import Settings

    from zotero_mcp.index_repair import check_index, index_collections

    path = tmp_path / "chroma_db"
    client = chromadb.PersistentClient(path=str(path))
    articles = client.create_collection(COLLECTION, embedding_function=None)
    passages = client.create_collection(f"{COLLECTION}_passages", embedding_function=None)
    rng = random.Random(3)
    # Over ChromaDB's 1000-change threshold, so both collections are saved to disk.
    article_ids = [f"A{i:04d}" for i in range(1100)]
    passage_ids = [f"A{i:04d}#{c}" for i in range(1100) for c in range(2)]
    for col, ids in ((articles, article_ids), (passages, passage_ids)):
        for start in range(0, len(ids), 200):
            batch = ids[start:start + 200]
            col.add(
                ids=batch,
                embeddings=[[rng.random() for _ in range(DIM)] for _ in batch],
                documents=[f"text of {i}" for i in batch],
                metadatas=[{"item_key": i.split("#")[0]} for i in batch],
            )
    assert index_collections(path) == [COLLECTION, f"{COLLECTION}_passages"]
    assert check_index(path).healthy

    passage_segment = check_vector_index(path, f"{COLLECTION}_passages").segment_dir
    _duplicate_label(passage_segment, 10, 11)
    check = check_index(path)
    assert not check.healthy
    bad = check.untrusted_items

    result = rebuild_vector_index(path, tmp_path / "work", skip_items=bad, progress=lambda m: None)

    assert result["collections"] == [COLLECTION, f"{COLLECTION}_passages"]
    assert check_index(result["target"]).healthy
    rebuilt = chromadb.PersistentClient(
        path=result["target"], settings=Settings(anonymized_telemetry=False, allow_reset=False)
    )
    # A damaged item is left out of both collections, so the next update indexes it whole.
    assert rebuilt.get_collection(COLLECTION).count() == len(article_ids) - len(bad)
    assert rebuilt.get_collection(f"{COLLECTION}_passages").count() == 2 * (1100 - len(bad))
