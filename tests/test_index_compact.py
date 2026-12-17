"""index_compact: build the compacted index beside the live one, resume it, put it in place."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

chromadb = pytest.importorskip("chromadb")

from zotero_mcp import index_compact  # noqa: E402

DIM = 8

MAKE = """
import random, chromadb
from chromadb.config import Settings
c = chromadb.PersistentClient(path=r"{path}", settings=Settings(anonymized_telemetry=False))
cfg = {{"hnsw": {{"sync_threshold": 10, "batch_size": 10}}}}
arts = c.get_or_create_collection("zotero_library", embedding_function=None, configuration=cfg)
pas = c.get_or_create_collection("zotero_library_passages", embedding_function=None, configuration=cfg)
r = random.Random(1)
def vec(): return [r.random() for _ in range({dim})]
arts.add(ids=[f"IT{{i:03d}}" for i in range(20)], embeddings=[vec() for _ in range(20)],
         documents=[f"article {{i}}" for i in range(20)],
         metadatas=[{{"title": f"T{{i}}", "year": 2000 + i, "score": i / 3, "open": i % 2 == 0}} for i in range(20)])
ids = [f"IT{{i // 10:03d}}#{{i % 10}}" for i in range(200)]
pas.add(ids=ids, embeddings=[vec() for _ in ids], documents=[f"passage {{i}}" for i in ids],
        metadatas=[{{"item": i.split("#")[0], "n": int(i.split("#")[1])}} for i in ids])
# Fragment it as re-keying does: replace some passages, delete others, add them under new ids.
pas.upsert(ids=ids[:100], embeddings=[vec() for _ in range(100)], documents=[f"new {{i}}" for i in ids[:100]],
           metadatas=[{{"item": i.split("#")[0], "n": int(i.split("#")[1]), "v": 2}} for i in ids[:100]])
pas.delete(ids=ids[100:190])
moved = [f"IT{{50 + i // 10:03d}}#{{i % 10}}" for i in range(60)]
pas.add(ids=moved, embeddings=[vec() for _ in moved], documents=[f"moved {{i}}" for i in moved],
        metadatas=[{{"item": i.split("#")[0], "n": int(i.split("#")[1])}} for i in moved])
"""

CHANGE = """
import chromadb
from chromadb.config import Settings
c = chromadb.PersistentClient(path=r"{path}", settings=Settings(anonymized_telemetry=False))
pas = c.get_collection("zotero_library_passages", embedding_function=None)
pas.update(ids=["IT000#1"], metadatas=[{{"item": "IT000", "n": 1, "changed": True}}])
pas.upsert(ids=["IT001#2"], embeddings=[[0.5] * {dim}], documents=["moved"], metadatas=[{{"item": "IT001"}}])
pas.delete(ids=["IT002#3"])
pas.delete(ids=["IT050#4"])
pas.add(ids=["IT099#0"], embeddings=[[0.25] * {dim}], documents=["added"], metadatas=[{{"item": "IT099"}}])
"""

DUMP = """
import json, chromadb
from chromadb.config import Settings
c = chromadb.PersistentClient(path=r"{path}", settings=Settings(anonymized_telemetry=False))
out = {{}}
for name in ("zotero_library", "zotero_library_passages"):
    got = c.get_collection(name, embedding_function=None).get(include=["embeddings", "documents", "metadatas"])
    out[name] = {{i: [d, m, [round(float(x), 5) for x in e]]
                 for i, d, m, e in zip(got["ids"], got["documents"], got["metadatas"], got["embeddings"])}}
print(json.dumps(out))
"""


def _py(code: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code.format(dim=DIM, **kw))],
                          capture_output=True, text=True, check=True)


def _compact(base: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "zotero_mcp.index_compact", *args, "--base", str(base)],
                          capture_output=True, text=True)


def _dump(path: Path) -> dict:
    return json.loads(_py(DUMP, path=path).stdout)


@pytest.fixture
def base(tmp_path: Path) -> Path:
    _py(MAKE, path=tmp_path / "chroma_db")
    return tmp_path


def test_build_copies_every_live_record_into_fewer_slots(base: Path):
    before = index_compact.fragmentation(base / "chroma_db")
    assert before.ratio > 1.3

    run = _compact(base, "build")
    assert run.returncode == 0, run.stdout + run.stderr
    assert (base / "chroma_db.next" / "READY.json").exists()

    assert _dump(base / "chroma_db.next") == _dump(base / "chroma_db")
    assert index_compact.fragmentation(base / "chroma_db.next").ratio <= 1.01


def test_a_stopped_build_continues_and_catches_up_with_changes(base: Path):
    first = _compact(base, "build", "--stop-after", "60")
    assert first.returncode == 3, first.stdout + first.stderr
    assert not (base / "chroma_db.next" / "READY.json").exists()

    _py(CHANGE, path=base / "chroma_db")
    again = _compact(base, "build")
    assert again.returncode == 0, again.stdout + again.stderr
    assert _dump(base / "chroma_db.next") == _dump(base / "chroma_db")


def test_a_finished_build_catches_up_and_goes_in_place(base: Path):
    assert _compact(base, "build").returncode == 0
    _py(CHANGE, path=base / "chroma_db")
    live = _dump(base / "chroma_db")

    run = _compact(base, "adopt")
    assert run.returncode == 0, run.stdout + run.stderr
    assert not (base / "chroma_db.next").exists()
    assert len(list(base.glob("chroma_db-before-rebuild-*"))) == 1
    assert not (base / "chroma_db" / "READY.json").exists()
    assert _dump(base / "chroma_db") == live
    assert index_compact.fragmentation(base / "chroma_db").ratio <= 1.01


def test_adopt_without_a_finished_build_changes_nothing(base: Path):
    assert _compact(base, "adopt").returncode == 1
    assert not list(base.glob("chroma_db-before-rebuild-*"))


def test_maybe_start_respects_the_switch_and_the_interval(base: Path, monkeypatch):
    started = []
    monkeypatch.setattr(index_compact.subprocess, "Popen", lambda *a, **k: started.append(a))
    monkeypatch.setenv("ZOTERO_MCP_AUTO_COMPACT", "0")
    assert not index_compact.maybe_start(base, progress=lambda m: None)
    monkeypatch.setenv("ZOTERO_MCP_AUTO_COMPACT", "1")
    monkeypatch.setattr(index_compact, "needs_room", lambda frag, b: (0, 0))
    monkeypatch.setattr(index_compact, "FRAGMENTATION_LIMIT", 1.1)
    assert index_compact.maybe_start(base, progress=lambda m: None)
    assert not index_compact.maybe_start(base, progress=lambda m: None)  # once a day
    assert len(started) == 1


def test_a_finished_index_that_lost_records_is_not_put_in_place(base: Path):
    assert _compact(base, "build").returncode == 0
    ready = base / "chroma_db.next" / "READY.json"
    assert index_compact.verify_next(base / "chroma_db.next") is None

    data = json.loads(ready.read_text())
    data["counts"]["zotero_library_passages"] += 1  # as if a record went missing after the build
    data["kind"] = "migration"  # no catch-up run that would rewrite the counts
    ready.write_text(json.dumps(data))
    assert "holds" in index_compact.verify_next(base / "chroma_db.next")

    run = _compact(base, "adopt")
    assert run.returncode == 1, run.stdout + run.stderr
    assert "failed its last check" in run.stdout
    assert (base / "chroma_db.next").exists()
    assert not list(base.glob("chroma_db-before-rebuild-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows affinity")
def test_background_mode_keeps_to_two_cores():
    code = (
        "import ctypes, os; from zotero_mcp import index_compact as ic; ic.background_mode();"
        "k = ctypes.WinDLL('kernel32'); k.GetCurrentProcess.restype = ctypes.c_void_p;"
        "P = ctypes.POINTER(ctypes.c_size_t);"
        "k.GetProcessAffinityMask.argtypes = [ctypes.c_void_p, P, P];"
        "p, s = ctypes.c_size_t(), ctypes.c_size_t();"
        "k.GetProcessAffinityMask(k.GetCurrentProcess(), ctypes.byref(p), ctypes.byref(s));"
        "print(bin(p.value).count('1'), os.cpu_count())"
    )
    used, total = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                 check=True).stdout.split()
    assert int(used) == min(2, int(total))
