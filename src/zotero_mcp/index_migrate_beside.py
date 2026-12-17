"""Migrate the index to a new layout beside the one in use, and put it in place at the next start.

``zotero-mcp migrate-index`` converts the index in place. On a 400,000-passage
index that took two hours during which searches had to wait, it needed room to
copy the whole index first, a run that was stopped had to be repaired from that
copy, and ChromaDB's vector index kept every replaced vector: the 0.18
migration left 1,019,192 slots for 416,348 passages (11.8 GB instead of 5).

``migrate-index --beside`` runs the same migration, unchanged, on a copy:

1. **Copy.** ``index_compact`` copies the live index into
   ``chroma_db.migrating``, compacted, while servers keep searching it.
2. **Migrate.** The migration runs on that copy in a child process that sees
   it as its index (``ZOTERO_MCP_CHROMA_DIR``). Nothing is embedded.
3. **Compact.** The migrated copy is compacted into ``chroma_db.next``, so the
   vectors the migration replaced take no room.
4. **Swap.** ``index_compact.adopt_next`` puts it in place at the next server
   start, or right away when no server has the index open.

Every step can be stopped and run again; the state is in
``migrate-beside.json``, which also tells background updates to wait: an update
during steps 1 to 3 would write the old layout into the live index after the
copy was taken. Updates resume when the migrated index is ready; whatever
changed in Zotero meanwhile reaches the new index with the first update after
the swap (from the embedding store, without API calls, for text it has seen).
A marker older than :data:`PAUSE_HOURS` no longer holds updates back.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

from zotero_mcp import index_compact

Progress = Callable[[str], None]

MARKER = index_compact.MIGRATION_MARKER
MIGRATING_DIR = "chroma_db.migrating"
#: Background updates wait at most this long for a migration beside the index.
PAUSE_HOURS = 12
DEFAULT_MIGRATOR = "zotero_mcp.index_migrate_beside:_run_migration"


class BesideError(RuntimeError):
    """The migration beside the index could not finish; the live index is unchanged."""


def _base(base: str | os.PathLike | None) -> Path:
    return Path(base) if base else Path.home() / ".config" / "zotero-mcp"


def _read(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def updates_paused(base: str | os.PathLike | None = None) -> bool:
    """Whether background updates should wait for a migration beside the index."""
    state = _read(_base(base) / MARKER)
    if not state or state.get("stage") == "ready":
        return False
    try:
        return time.time() - float(state.get("updated", 0)) < PAUSE_HOURS * 3600
    except (TypeError, ValueError):
        return False


def _child(base: Path, args: list[str], env: dict | None = None) -> int:
    return subprocess.run(
        [sys.executable, "-m", "zotero_mcp.index_migrate_beside", *args, "--base", str(base)],
        stdin=subprocess.DEVNULL, env=env,
    ).returncode


def migrate_beside(
    base: str | os.PathLike | None = None,
    config_path: str | None = None,
    progress: Progress = print,
    migrator: str = DEFAULT_MIGRATOR,
) -> dict:
    """Run steps 1 to 4 (see the module doc), continuing from wherever an earlier run stopped.

    Returns the state; ``stage`` is ``ready`` when the migrated index waits in
    ``chroma_db.next`` and ``adopted`` tells whether it is already in place.
    """
    base = _base(base)
    marker = base / MARKER
    migrating = base / MIGRATING_DIR
    state = _read(marker)
    if (base / index_compact.NEXT_DIR).exists() and state.get("stage") not in ("compact", "ready"):
        raise BesideError(
            f"{base / index_compact.NEXT_DIR} holds a compacted index that has not been put in place yet; "
            "restart Claude Desktop (or run python -m zotero_mcp.index_compact adopt) first"
        )
    if not state:
        state = {"stage": "copy", "started": _dt.datetime.now().isoformat(timespec="seconds")}

    def advance(stage: str) -> None:
        state["stage"] = stage
        state["updated"] = time.time()
        _write(marker, state)

    advance(state["stage"])  # holds background updates from here on
    if state["stage"] == "copy":
        progress("Step 1 of 4: copying the index beside the one in use (searches keep working) ...")
        if _child(base, ["copy"]) != 0:
            raise BesideError("copying the index failed; run the command again to continue")
        advance("migrate")
    if state["stage"] == "migrate":
        progress("Step 2 of 4: migrating the copy ...")
        env = dict(os.environ, ZOTERO_MCP_CHROMA_DIR=str(migrating))
        args = ["migrate", "--migrator", migrator] + (["--config", config_path] if config_path else [])
        if _child(base, args, env) != 0:
            raise BesideError("the migration of the copy failed; run the command again to continue")
        advance("compact")
    if state["stage"] == "compact":
        progress("Step 3 of 4: compacting the migrated copy ...")
        if _child(base, ["compact"]) != 0:
            raise BesideError("compacting the migrated copy failed; run the command again to continue")
        shutil.rmtree(migrating, ignore_errors=True)
        advance("ready")
    progress("Step 4 of 4: putting the migrated index in place ...")
    state["adopted"] = index_compact._run_child(base, "adopt", "--quiet") == 0
    if not state["adopted"]:
        progress("A server has the index open: the migrated index goes in at the next start of Claude Desktop.")
    return state


def _run_migration(config_path: str | None, progress: Progress) -> None:
    """The migration this build ships, as ``zotero-mcp migrate-index`` runs it, without its own copy."""
    from zotero_mcp.cli import _print_migration_report, _semantic_config_path, setup_zotero_environment
    from zotero_mcp.index_migration import migrate_index
    from zotero_mcp.semantic_search import create_semantic_search
    from zotero_mcp.utils import is_local_mode

    setup_zotero_environment()
    config = str(_semantic_config_path(config_path))
    report = migrate_index(
        config,
        backup=False,
        progress=progress,
        parents_of=None if is_local_mode() else (
            lambda keys: create_semantic_search(config)._attachment_parents(keys)
        ),
    )
    _print_migration_report(report)


def _main(argv: list[str]) -> int:
    import argparse
    import importlib

    parser = argparse.ArgumentParser(prog="python -m zotero_mcp.index_migrate_beside")
    parser.add_argument("step", choices=["copy", "migrate", "compact", "run"])
    parser.add_argument("--base", default=None)
    parser.add_argument("--config", default=None)
    parser.add_argument("--migrator", default=DEFAULT_MIGRATOR, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    base = _base(args.base)
    migrating = base / MIGRATING_DIR

    def progress(message: str) -> None:
        print(message, flush=True)

    try:
        if args.step == "copy":
            index_compact.build_next(base, progress=progress, target=migrating, kind="copy")
        elif args.step == "migrate":
            module, _, name = args.migrator.partition(":")
            getattr(importlib.import_module(module), name)(args.config, progress)
        elif args.step == "compact":
            index_compact.build_next(
                base, progress=progress, source=migrating, target=base / index_compact.NEXT_DIR, kind="migration"
            )
        else:
            state = migrate_beside(base, args.config, progress, args.migrator)
            return 0 if state.get("stage") == "ready" else 1
    except (index_compact.CompactError, BesideError) as e:
        progress(f"Error: {e}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
