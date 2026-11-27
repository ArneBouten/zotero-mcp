"""FastMCP application instance and server lifecycle."""

import asyncio
import logging
import os
import sys
from contextlib import asynccontextmanager

from zotero_mcp import _serverless
from zotero_mcp._context import sync_context
from zotero_mcp._version import __version__

# Configure logging from environment variable
# Set ZOTERO_MCP_LOG_LEVEL=DEBUG in Claude Desktop config to enable debug logs
_log_level = os.environ.get("ZOTERO_MCP_LOG_LEVEL", "WARNING").upper()
logging.basicConfig(
    level=getattr(logging, _log_level, logging.WARNING),
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    stream=sys.stderr,
)


def _sync_semantic_update() -> bool:
    """Run the semantic-search auto-update in this process, if one is due.

    Kept for ``ZOTERO_MCP_UPDATE_IN_PROCESS=1`` and as the fallback when the
    child process cannot be started; see ``zotero_mcp.background_update``.
    """
    from zotero_mcp.background_update import sync_semantic_update

    return sync_semantic_update()


def _start_background_update():
    """Start the startup update; returns the child process, or None.

    None means nothing is running any more: no update was due, or it ran in
    this thread because a child process could not be used.
    """
    from zotero_mcp import background_update

    if os.environ.get(background_update.IN_PROCESS_ENV, "").strip().lower() in {"1", "true", "yes"}:
        _sync_semantic_update()
        return None
    try:
        return background_update.spawn()
    except Exception as e:
        sys.stderr.write(
            f"Warning: could not start the semantic search update process ({e}); "
            "running it inside the server instead.\n"
        )
        _sync_semantic_update()
        return None


@asynccontextmanager
async def server_lifespan(server: "FastMCP"):
    """Manage server startup and shutdown lifecycle.

    The startup update of the semantic index runs in a child process
    (``zotero_mcp.background_update``). In a worker thread it still
    shared the interpreter, and text extraction and OCR of new
    attachments kept the event loop from answering requests until the
    client timed out. The check whether an update is due reads only the
    config file, so a start with nothing to do spawns nothing.

    On shutdown the child is left to finish its update. ChromaDB is
    crash-safe, so an update that is interrupted anyway resumes on the
    next startup.
    """
    sys.stderr.write("Starting Zotero MCP server...\n")
    # Semantic search can run ChromaDB in a worker that exits when idle
    # (semantic_search.idle_unload_minutes; off by default), so a server
    # that searched once does not hold the index's memory for days.
    from zotero_mcp import chroma_worker

    chroma_worker.enable_worker_mode()

    async def _background_update():
        try:
            proc = await asyncio.to_thread(_start_background_update)
            if proc is not None:
                code = await asyncio.to_thread(proc.wait)
                if code:
                    sys.stderr.write(
                        f"Warning: semantic search auto-update exited with code {code}\n"
                    )
        except Exception as e:
            sys.stderr.write(f"Warning: Could not check semantic search auto-update: {e}\n")

    async def _refresh_schema():
        # TTL-gated conditional GET; degrades to the vendored floor on failure.
        try:
            from zotero_mcp import schema
            if await asyncio.to_thread(schema.refresh) == "offline":
                sys.stderr.write(
                    "Warning: could not refresh the Zotero schema; using the "
                    "cached or vendored copy.\n"
                )
        except Exception as e:
            sys.stderr.write(f"Warning: Zotero schema refresh task failed: {e}\n")

    asyncio.create_task(_background_update())
    asyncio.create_task(_refresh_schema())

    yield {}

    sys.stderr.write("Shutting down Zotero MCP server...\n")
    chroma_worker.stop_all()


if _serverless.ENABLED:
    # zotero-cli: the decorators leave the tools as plain functions.
    mcp = _serverless.App()
else:
    from fastmcp import FastMCP

    from zotero_mcp._tool_schema import advertise, drop_null_defaults

    class _ZoteroMCP(FastMCP):
        """FastMCP whose tools get a context they can log to synchronously.

        Tools return markdown strings, and FastMCP would advertise each one with
        an ``{"result": string}`` output schema and send the same text twice, as
        content and as structured content. The schema tells a client nothing the
        text does not, yet costs ~35 tokens per tool on every request, so it is
        off unless a tool asks for one.

        The registered copy of each tool also differs from the module function
        in what it advertises: when the tool has a ``description``, its docstring
        is hidden, because FastMCP would otherwise turn the docstring's Args into
        per-parameter descriptions that repeat the tool description; and its
        parameter schemas are compacted (see :mod:`zotero_mcp._tool_schema`).
        The module function, which the CLI and tests call, keeps its docstring.
        """

        def tool(self, name_or_fn=None, **kwargs):
            kwargs.setdefault("output_schema", None)

            def register(fn, decorator):
                registered = sync_context(fn)
                if kwargs.get("description"):
                    registered.__doc__ = None
                advertise(registered, fn)
                decorator(registered)
                return sync_context(fn)

            if callable(name_or_fn):
                return register(name_or_fn, lambda f: super(_ZoteroMCP, self).tool(f, **kwargs))
            decorator = super().tool(name_or_fn, **kwargs)
            return lambda fn: register(fn, decorator)

        async def list_tools(self, *args, **kwargs):
            # Every listing, the client's included, comes through here on
            # FastMCP 3 and 4. The tools are the registered objects, so after
            # the first listing there is nothing left to drop. Should a
            # release list them some other way, the schemas are merely as
            # FastMCP generated them.
            tools = await super().list_tools(*args, **kwargs)
            try:
                for tool in tools:
                    drop_null_defaults(getattr(tool, "parameters", None))
            except Exception:  # pragma: no cover - defensive
                pass
            return tools

        def resource(self, uri, **kwargs):
            # Resources read the active library too, which on HTTP is the
            # client session's (#739).
            register = super().resource(uri, **kwargs)
            return lambda fn: register(sync_context(fn))

    # Create an MCP server (fastmcp 2.14+ no longer accepts `dependencies`)
    mcp = _ZoteroMCP("Zotero", version=__version__, lifespan=server_lifespan)
