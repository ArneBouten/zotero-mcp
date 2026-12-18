"""embedding_budget: a run or a day that would pay too much for embeddings stops before paying."""

from __future__ import annotations

import json
import pickle

import pytest

from zotero_mcp import embedding_budget as eb
from zotero_mcp.embeddings.base import EmbeddingAPIUnreachable


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(eb, "_ledger_path", lambda: tmp_path / "embedding-spend.json")
    monkeypatch.delenv("ZOTERO_MCP_EMBED_BUDGET_RUN", raising=False)
    monkeypatch.delenv("ZOTERO_MCP_EMBED_BUDGET_DAY", raising=False)
    eb.reset_run()
    yield tmp_path
    eb.reset_run()


def test_a_normal_catch_up_fits(fresh):
    # The desktop's catch-up on 17-12-2026: about 12 million tokens.
    for _ in range(12):
        eb.charge("gemini-embedding-001", 1_000_000)
    assert eb.spent_this_run() == pytest.approx(1.8)


def test_a_runaway_run_stops_before_it_pays(fresh):
    with pytest.raises(eb.EmbeddingBudgetExceeded) as stopped:
        for _ in range(100):  # a whole library again: ~200 million tokens, ~$30
            eb.charge("gemini-embedding-001", 2_000_000)
    assert stopped.value.scope == "run"
    assert eb.spent_this_run() <= eb.RUN_LIMIT_USD
    assert isinstance(stopped.value, EmbeddingAPIUnreachable)  # the update stops as when the API is unreachable
    assert "ZOTERO_MCP_EMBED_BUDGET_RUN" in str(stopped.value)


def test_the_day_limit_holds_across_runs(fresh):
    for _ in range(2):
        eb.reset_run()
        for _ in range(19):
            eb.charge("gemini-embedding-001", 1_000_000)  # $2.85 per run
    eb.reset_run()
    with pytest.raises(eb.EmbeddingBudgetExceeded) as stopped:
        eb.charge("gemini-embedding-001", 3_000_000)
    assert stopped.value.scope == "day"
    ledger = json.loads((fresh / "embedding-spend.json").read_text())
    assert list(ledger.values()) == [pytest.approx(5.7)]


def test_limits_can_be_raised_or_turned_off(fresh, monkeypatch):
    monkeypatch.setenv("ZOTERO_MCP_EMBED_BUDGET_RUN", "0")
    monkeypatch.setenv("ZOTERO_MCP_EMBED_BUDGET_DAY", "0")
    for _ in range(50):
        eb.charge("gemini-embedding-001", 2_000_000)
    assert eb.spent_this_run() == pytest.approx(15.0)


def test_an_unknown_model_is_charged_as_the_dearest():
    assert eb.price("some-new-model") == max(eb.PRICES.values())
    assert eb.price("models/gemini-embedding-001") == 0.15


def test_the_error_survives_the_worker_process():
    error = pickle.loads(pickle.dumps(eb.EmbeddingBudgetExceeded("run", 2.9, 3.0)))
    assert error.scope == "run" and "2.90" in str(error)


def test_a_refused_request_is_never_sent(fresh, monkeypatch):
    from zotero_mcp.embeddings.base import RemoteEmbeddingFunction

    sent = []

    class Fake(RemoteEmbeddingFunction):
        def _embed_batch(self, texts, is_query=False):
            sent.append(len(texts))
            return [[0.0] for _ in texts]

    fake = Fake.__new__(Fake)
    fake.model_name = "gemini-embedding-001"
    monkeypatch.setenv("ZOTERO_MCP_EMBED_BUDGET_RUN", "0.001")  # about 6,700 tokens
    fake._embed_with_retry(["word " * 1000])  # ~1,250 tokens: sent
    with pytest.raises(eb.EmbeddingBudgetExceeded):
        fake._embed_with_retry(["word " * 10000])  # ~12,500 tokens: refused
    assert sent == [1]
    fake._embed_with_retry(["a query " * 10000], is_query=True)  # queries are not charged
    assert sent == [1, 1]
