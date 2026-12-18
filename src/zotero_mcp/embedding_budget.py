"""A spending limit for embedding documents through a paid API.

Normal updates embed a few hundred texts. A large catch-up embeds a few
thousand: on 17-12-2026 the desktop's update after the 0.18 migration embedded
8,126 texts, about 12 million tokens or $1.80 with gemini-embedding-001.
Embedding the whole library again costs about $30. A run that heads that way
has gone wrong (a shared store that stopped answering, a changed extractor
that makes every text new), and should stop instead of paying for it.

Every document request is charged here before it is sent, from the same
estimate the rate limiter uses (characters per token). When it would take the
run or the day on this computer past its limit, :class:`EmbeddingBudgetExceeded`
is raised instead and nothing is sent. The update stops the way it does when
the API cannot be reached: what was written stays, the sync position does not
move, and the next run carries on.

Limits in US dollars, from the environment (0 turns one off):
``ZOTERO_MCP_EMBED_BUDGET_RUN`` (default 3) and ``ZOTERO_MCP_EMBED_BUDGET_DAY``
(default 6). Queries are not charged. The day's total per computer is kept in
``~/.config/zotero-mcp/embedding-spend.json``.

Standard library only.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import threading
from pathlib import Path

from .embeddings.base import EmbeddingAPIUnreachable

RUN_LIMIT_USD = 3.0
DAY_LIMIT_USD = 6.0

#: US dollars per million input tokens. A model not listed is charged as the
#: dearest listed one, so an unknown model never slips past the limit.
PRICES = {
    "gemini-embedding-001": 0.15,
    "text-embedding-3-small": 0.02,
    "text-embedding-3-large": 0.13,
    "text-embedding-ada-002": 0.10,
    "voyage-3.5": 0.06,
    "voyage-3.5-lite": 0.02,
    "voyage-3-large": 0.18,
}

_lock = threading.Lock()
_run_spent = 0.0


class EmbeddingBudgetExceeded(EmbeddingAPIUnreachable):
    """Embedding the next documents would pass the run's or the day's spending limit."""

    def __init__(self, scope: str, spent: float, limit: float):
        self.scope = scope
        self.spent = spent
        self.limit = limit
        RuntimeError.__init__(self, str(self))

    def __str__(self) -> str:
        variable = "ZOTERO_MCP_EMBED_BUDGET_RUN" if self.scope == "run" else "ZOTERO_MCP_EMBED_BUDGET_DAY"
        return (
            f"Stopped embedding: this {self.scope} has spent about ${self.spent:.2f} on the embedding API, "
            f"and the next request would pass its limit of ${self.limit:.2f}. That many new texts usually "
            f"means something is wrong (the shared embedding store not answering, or every text read "
            f"differently than before). Look at the update's log; to allow more, set {variable}."
        )

    def __reduce__(self):
        return (type(self), (self.scope, self.spent, self.limit))


def _limit(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def price(model: str | None) -> float:
    if model in PRICES:
        return PRICES[model]
    for name, value in PRICES.items():
        if model and name in model:
            return value
    return max(PRICES.values())


def _ledger_path() -> Path:
    return Path.home() / ".config" / "zotero-mcp" / "embedding-spend.json"


def _read_ledger(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def charge(model: str | None, tokens: int) -> float:
    """Count a document request of about ``tokens`` tokens; raise when it would pass a limit.

    Returns its estimated cost. Charged before the request is sent, so a
    refused request costs nothing.
    """
    global _run_spent
    cost = tokens * price(model) / 1_000_000
    run_limit = _limit("ZOTERO_MCP_EMBED_BUDGET_RUN", RUN_LIMIT_USD)
    day_limit = _limit("ZOTERO_MCP_EMBED_BUDGET_DAY", DAY_LIMIT_USD)
    today = _dt.date.today().isoformat()
    path = _ledger_path()
    with _lock:
        if run_limit > 0 and _run_spent + cost > run_limit:
            raise EmbeddingBudgetExceeded("run", _run_spent, run_limit)
        ledger = _read_ledger(path)
        day_spent = float(ledger.get(today, 0.0))
        if day_limit > 0 and day_spent + cost > day_limit:
            raise EmbeddingBudgetExceeded("day", day_spent, day_limit)
        _run_spent += cost
        # Keep two weeks; older days are of no use to the limit.
        ledger = {day: value for day, value in ledger.items() if day >= (
            _dt.date.today() - _dt.timedelta(days=14)).isoformat()}
        ledger[today] = round(day_spent + cost, 6)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(ledger, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            pass  # the run's own limit still holds
    return cost


def spent_this_run() -> float:
    return _run_spent


def reset_run() -> None:
    """Start counting a new run (an update in a long-lived process)."""
    global _run_spent
    with _lock:
        _run_spent = 0.0
