"""Study-context headers on passages, and keeping them out of what is shown.

With ``chunking.context_header`` on, a file's passages are embedded as
``"<header>\\n\\n<passage>"`` so a sentence from the middle of a paper is
matched as part of that paper. Since the item-keyed index (#826) every passage
of a file gets it (passage 0 no longer opens with the item's fields) and the
header's length is stored as ``header_chars``. Passages from 0.17 (the header
on every passage but the first, no ``header_chars``) are still recognised.
``_passage_body`` recovers the passage for display without storing it twice.
"""

import sys

import pytest

if sys.version_info >= (3, 14):
    pytest.skip(
        "chromadb relies on pydantic v1 paths incompatible with Python 3.14+",
        allow_module_level=True,
    )

from zotero_mcp import semantic_search
from zotero_mcp.semantic_search import _passage_body

HEADER = "Learning from experience (2023)\nBion, Wilfred; Hinshelwood, Robert\nAn abstract."


def test_header_is_stripped_from_later_passages():
    body = "full designation of the function is alpha-function."
    doc = f"{HEADER}\n\n{body}"
    meta = {"chunk_index": 3, "char_start": 1000, "char_end": 1000 + len(body), "title": "Learning from experience"}
    assert _passage_body(doc, meta) == body


def test_stripping_tolerates_a_passage_trimmed_by_strip():
    # The splitter strips each window, so the stored span can exceed the text.
    body = "a passage"
    doc = f"{HEADER}\n\n{body}"
    meta = {"chunk_index": 1, "char_start": 0, "char_end": len(body) + 3, "title": "Learning from experience"}
    assert _passage_body(doc, meta) == body


def test_abstract_with_blank_line_does_not_cut_early():
    header = "Title (2020)\nAuthor\nFirst abstract paragraph.\n\nSecond abstract paragraph."
    body = "The passage proper."
    doc = f"{header}\n\n{body}"
    meta = {"chunk_index": 2, "char_start": 10, "char_end": 10 + len(body), "title": "Title"}
    assert _passage_body(doc, meta) == body


def test_first_passage_is_untouched():
    doc = "Title\nAuthor\n\nAbstract text and the opening of the paper."
    meta = {"chunk_index": 0, "char_start": 0, "char_end": len(doc), "title": "Title"}
    assert _passage_body(doc, meta) == doc


def test_passage_with_no_header_is_untouched():
    # An annotation or untitled item is indexed without a header.
    doc = "plain passage text\n\nwith a paragraph break"
    meta = {"chunk_index": 2, "char_start": 0, "char_end": len(doc), "title": ""}
    assert _passage_body(doc, meta) == doc


def test_header_must_start_with_the_title():
    doc = "Something else\n\nshort"
    meta = {"chunk_index": 2, "char_start": 0, "char_end": 5, "title": "Real Title"}
    assert _passage_body(doc, meta) == doc


def test_missing_offsets_leave_text_alone():
    doc = f"{HEADER}\n\nbody"
    assert _passage_body(doc, {"chunk_index": 2}) == doc
    assert _passage_body(doc, None) == doc
    assert _passage_body("", {"chunk_index": 1}) == ""


def test_enrichment_shows_the_passage_not_the_header(monkeypatch):
    monkeypatch.setattr(semantic_search, "get_zotero_client", lambda: object())
    s = semantic_search.ZoteroSemanticSearch(chroma_client=object())
    s._resolve_items = lambda wanted, memo=None: (
        {(lib, k): {"key": k, "data": {"key": k, "itemType": "book"}} for lib, keys in wanted.items() for k in keys},
        {},
    )
    body = "Alpha-function transforms sense impressions into elements usable for thinking."
    doc = f"{HEADER}\n\n{body}"
    meta = {"chunk_index": 5, "char_start": 40, "char_end": 40 + len(body), "title": "Learning from experience"}
    out = s._enrich_search_results(
        {"ids": [["BION#5"]], "distances": [[0.2]], "documents": [[doc]], "metadatas": [[meta]]},
        "Learning from experience alpha-function",
        limit=5,
    )
    assert out[0]["matched_text"] == body
    assert "Hinshelwood" not in out[0]["matched_passage"]


# --- indexing ---------------------------------------------------------------


class _Chroma:
    embedding_max_tokens = 8000

    def truncate_text(self, text, max_tokens=None):
        return text


TEXT = "Alpha-function turns sense data into thought. " * 40


def _paper(title="Learning from experience"):
    return {
        "key": "BION0001",
        "data": {
            "title": title,
            "itemType": "journalArticle",
            "date": "2023",
            "abstractNote": "Bion's theory of thinking.",
            "creators": [{"creatorType": "author", "firstName": "Wilfred", "lastName": "Bion"}],
        },
    }


def _search(monkeypatch, **chunking):
    monkeypatch.setattr(semantic_search, "get_zotero_client", lambda: object())
    s = semantic_search.ZoteroSemanticSearch(chroma_client=_Chroma())
    s._chunking_config = {
        "enabled": True, "chunk_size": 200, "overlap": 20, "max_chunks_per_item": 10, **chunking,
    }
    looked_up = []

    def resolve(wanted, memo=None):
        looked_up.append(wanted)
        return {(lib, k): _paper() for lib, keys in wanted.items() for k in keys if k == "BION0001"}, {}

    s._resolve_items = resolve
    return s, looked_up


def _unit(owner="BION0001", **extra):
    unit = semantic_search._attachment_unit("ATTBION1", TEXT, file_stamp="1:1", group_id=0, owner_key=owner)
    unit.update(extra)
    return unit


def _passages(records):
    return [r for r in records if "#" in r["id"]]


def test_header_is_off_by_default(monkeypatch):
    s, looked_up = _search(monkeypatch)
    passages = _passages(s._build_item_records(_unit(), chunking=True))
    assert len(passages) > 2
    assert not any(r["document"].startswith("Learning from experience (2023)") for r in passages)
    assert not any("header_chars" in r["metadata"] for r in passages)
    assert looked_up == []


def test_header_prefixes_every_passage_of_a_file_when_enabled(monkeypatch):
    s, _ = _search(monkeypatch, context_header=True)
    header = s._chunk_context_header(_paper())
    records = s._build_item_records(_unit(context_header=header), chunking=True)
    # The attachment record is the file's text alone.
    assert records[0]["id"] == "ATTBION1" and records[0]["document"] == TEXT
    passages = _passages(records)
    assert len(passages) > 2
    for record in passages:
        doc, meta = record["document"], record["metadata"]
        assert doc.startswith("Learning from experience (2023)\nBion, Wilfred")
        assert meta["header_chars"] == len(header)
        body = _passage_body(doc, meta)
        assert body == doc.split("\n\n", 1)[1]
        # Offsets still address the file's text.
        assert body.strip() == TEXT[meta["char_start"]:meta["char_end"]].strip()


def test_header_is_looked_up_from_the_parent_when_the_unit_has_none(monkeypatch):
    s, looked_up = _search(monkeypatch, context_header=True)
    passages = _passages(s._build_item_records(_unit(), chunking=True))
    assert all(r["document"].startswith("Learning from experience (2023)") for r in passages)
    s._build_item_records(_unit(), chunking=True)
    assert looked_up == [{0: {"BION0001"}}], "the parent is looked up once per run"


def test_standalone_files_and_untitled_parents_get_no_header(monkeypatch):
    s, _ = _search(monkeypatch, context_header=True)
    for unit in (_unit(owner=None), _unit(context_header=s._chunk_context_header(_paper(title="")))):
        passages = _passages(s._build_item_records(unit, chunking=True))
        assert passages and not any("Learning from experience" in r["document"] for r in passages)
        assert not any("header_chars" in r["metadata"] for r in passages)


def test_header_chars_strips_the_header_of_passage_zero():
    body = "The opening of the file."
    doc = f"{HEADER}\n\n{body}"
    meta = {"chunk_index": 0, "char_start": 0, "char_end": len(body), "header_chars": len(HEADER)}
    assert _passage_body(doc, meta) == body
    # A wrong count leaves the text alone rather than cutting it anywhere.
    assert _passage_body(doc, {**meta, "header_chars": 5}) == doc
