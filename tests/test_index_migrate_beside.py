"""migrate-index --beside: migrate a copy while the index stays in use, compact it, put it in place."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytest.importorskip("chromadb")

from zotero_mcp import index_compact, index_migrate_beside  # noqa: E402

MAKE = """
import random, chromadb
from chromadb.config import Settings
c = chromadb.PersistentClient(path=r"{path}", settings=Settings(anonymized_telemetry=False))
cfg = {{"hnsw": {{"sync_threshold": 10, "batch_size": 10}}}}
arts = c.get_or_create_collection("zotero_library", embedding_function=None, configuration=cfg)
pas = c.get_or_create_collection("zotero_library_passages", embedding_function=None, configuration=cfg)
r = random.Random(2)
def vec(): return [r.random() for _ in range(8)]
arts.add(ids=[f"IT{{i:03d}}" for i in range(10)], embeddings=[vec() for _ in range(10)],
         documents=[f"article {{i}}" for i in range(10)], metadatas=[{{"title": f"T{{i}}"}} for i in range(10)])
ids = [f"IT{{i // 10:03d}}#{{i % 10}}" for i in range(100)]
pas.add(ids=ids, embeddings=[vec() for _ in ids], documents=[f"passage {{i}}" for i in ids],
        metadatas=[{{"title": "old layout", "n": int(i.split("#")[1])}} for i in ids])
"""

# A layout change of the kind 0.18 made: every passage moves to another key and loses a field.
MIGRATOR = '''
import os
from pathlib import Path

def migrate(config_path, progress):
    import chromadb
    from chromadb.config import Settings
    from zotero_mcp.config import resolve_chroma_dir
    flag = Path(os.environ["FAKE_MIGRATOR_FLAG"])
    if not flag.exists():
        flag.write_text("failed once")
        raise RuntimeError("stopped part way")
    c = chromadb.PersistentClient(path=str(resolve_chroma_dir()), settings=Settings(anonymized_telemetry=False))
    pas = c.get_collection("zotero_library_passages", embedding_function=None)
    got = pas.get(include=["embeddings", "documents", "metadatas"])
    old = [i for i in got["ids"] if i.startswith("IT")]
    keep = {i: (e, d, m) for i, e, d, m in zip(got["ids"], got["embeddings"], got["documents"], got["metadatas"])}
    new = ["AT" + i[2:] for i in old]
    pas.add(ids=new, embeddings=[list(keep[i][0]) for i in old], documents=[keep[i][1] for i in old],
            metadatas=[{"n": keep[i][2]["n"]} for i in old])
    pas.delete(ids=old)
    progress(f"re-keyed {len(old)}")
'''

DUMP = """
import json, chromadb
from chromadb.config import Settings
c = chromadb.PersistentClient(path=r"{path}", settings=Settings(anonymized_telemetry=False))
got = c.get_collection("zotero_library_passages", embedding_function=None).get(include=["metadatas"])
arts = c.get_collection("zotero_library", embedding_function=None).count()
print(json.dumps({{"ids": sorted(got["ids"]), "metas": got["metadatas"], "articles": arts}}))
"""


def _py(code: str, **kw) -> str:
    return subprocess.run([sys.executable, "-c", textwrap.dedent(code.format(**kw))],
                          capture_output=True, text=True, check=True).stdout


@pytest.fixture
def setup(tmp_path: Path):
    base = tmp_path / "cfg"
    base.mkdir()
    _py(MAKE, path=base / "chroma_db")
    mods = tmp_path / "mods"
    mods.mkdir()
    (mods / "fakemig.py").write_text(MIGRATOR, encoding="utf-8")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(mods), os.environ.get("PYTHONPATH", "")]),
               FAKE_MIGRATOR_FLAG=str(tmp_path / "flag"))
    return base, env


def _run(base: Path, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "zotero_mcp.index_migrate_beside", "run", "--base", str(base),
         "--migrator", "fakemig:migrate"],
        capture_output=True, text=True, env=env,
    )


def test_a_stopped_migration_leaves_the_index_alone_and_continues(setup):
    base, env = setup
    before = json.loads(_py(DUMP, path=base / "chroma_db"))

    first = _run(base, env)
    assert first.returncode == 2, first.stdout + first.stderr
    assert json.loads(_py(DUMP, path=base / "chroma_db")) == before
    assert json.loads((base / "migrate-beside.json").read_text())["stage"] == "migrate"
    assert index_migrate_beside.updates_paused(base)
    assert not index_compact.maybe_start(base, progress=lambda m: None)

    second = _run(base, env)
    assert second.returncode == 0, second.stdout + second.stderr
    after = json.loads(_py(DUMP, path=base / "chroma_db"))
    assert after["ids"] == sorted("AT" + i[2:] for i in before["ids"])
    assert all("title" not in m for m in after["metas"])
    assert after["articles"] == before["articles"]
    assert index_compact.fragmentation(base / "chroma_db").ratio <= 1.01

    assert not (base / "migrate-beside.json").exists()
    assert not (base / "chroma_db.migrating").exists()
    assert not (base / "chroma_db.next").exists()
    assert len(list(base.glob("chroma_db-before-rebuild-*"))) == 1
    assert not index_migrate_beside.updates_paused(base)


def test_an_old_marker_no_longer_holds_updates(tmp_path: Path):
    marker = tmp_path / "migrate-beside.json"
    marker.write_text(json.dumps({"stage": "migrate", "updated": time.time()}))
    assert index_migrate_beside.updates_paused(tmp_path)
    marker.write_text(json.dumps({"stage": "migrate", "updated": time.time() - 13 * 3600}))
    assert not index_migrate_beside.updates_paused(tmp_path)
    marker.write_text(json.dumps({"stage": "ready", "updated": time.time()}))
    assert not index_migrate_beside.updates_paused(tmp_path)


def test_the_override_points_the_index_elsewhere(monkeypatch, tmp_path: Path):
    from zotero_mcp.config import resolve_chroma_dir

    monkeypatch.setenv("ZOTERO_MCP_CHROMA_DIR", str(tmp_path / "copy"))
    assert resolve_chroma_dir("C:/somewhere/else") == (tmp_path / "copy").absolute()
    monkeypatch.delenv("ZOTERO_MCP_CHROMA_DIR")
    assert resolve_chroma_dir(str(tmp_path / "x")) == (tmp_path / "x").absolute()
