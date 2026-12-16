"""The full-text fetcher: matching, PDF checks, the step cascade and the run."""

import json
from pathlib import Path

import pytest

from zotero_mcp import fulltext_fetch as ff

pymupdf = pytest.importorskip("pymupdf")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(ff, "MIN_PDF_BYTES", 500)  # the generated test PDFs are tiny
    for env in list(ff.KEY_ENV.values()) + ["UNPAYWALL_EMAIL"]:
        monkeypatch.delenv(env, raising=False)
    return tmp_path


def make_pdf(path, lines, pages=8, body=True):
    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page()
        text = lines if i == 0 else ([f"Page {i + 1} body text about the study and its results."] if body else [])
        y = 72
        for line in text:
            page.insert_text((72, y), line, fontsize=11)
            y += 16
    doc.save(str(path))
    doc.close()
    return Path(path).read_bytes()


ITEM = {
    "key": "ABCD1234",
    "data": {
        "key": "ABCD1234",
        "itemType": "journalArticle",
        "title": "Autonomy support and need frustration in adolescent sport",
        "creators": [{"lastName": "Van der Kaap", "creatorType": "author"}, {"lastName": "Soenens", "creatorType": "author"}],
        "date": "2021-03-02",
        "DOI": "https://doi.org/10.1234/ABC.5",
        "pages": "101-112",
        "tags": [],
    },
}


def good_pdf(tmp_path, pages=12):
    return make_pdf(
        tmp_path / "good.pdf",
        ["Autonomy support and need frustration", "in adolescent sport",
         "Jan Van der Kaap1, Bart Soenens2", "https://doi.org/10.1234/abc.5"],
        pages=pages,
    )


# --- items and matching ---------------------------------------------------------


def test_item_parsing():
    info = ff.ItemInfo.from_zotero(ITEM)
    assert info.doi == "10.1234/ABC.5"
    assert info.year == "2021"
    assert info.first_author == "Van der Kaap"
    assert info.expected_pages() == 12
    extra = ff.ItemInfo.from_zotero({"key": "K", "data": {"itemType": "journalArticle", "title": "T",
                                                          "extra": "DOI: 10.5/x\narXiv: 2101.01234", "pages": "1123-35"}})
    assert extra.doi == "10.5/x" and extra.arxiv == "2101.01234"
    assert extra.expected_pages() == 13


def test_title_matching_survives_markers_and_lost_spaces():
    title = "Nanometre-scale thermometry in a living cell"
    assert ff.title_in_text(title, "Nanometer scale thermometry1 in a living cell") >= 0.75
    assert ff.title_in_text("Psychological control and adolescent autonomy",
                            "Psychologicalcontrol and adolescent autonomy") == 1.0
    assert ff.title_in_text(title, "Something else entirely") < 0.3
    assert ff.title_similarity("The darker aspects of motivation: pathways to ill-being",
                               "The darker aspects of motivation") >= 0.9


# --- checking a PDF -------------------------------------------------------------


def _check(tmp_path, body, cand=None, item=ITEM):
    path = tmp_path / "x.pdf"
    path.write_bytes(body)
    return ff.check_pdf(ff.ItemInfo.from_zotero(item), ff.probe_pdf(path), cand or ff.Candidate("u", "s"), len(body))


def test_the_right_paper_passes_with_its_version(tmp_path):
    check = _check(tmp_path, good_pdf(tmp_path))
    assert check.ok, check.reason
    assert check.version == "published"  # its DOI is printed in it

    manuscript = make_pdf(tmp_path / "am.pdf", [
        "Author Accepted Manuscript", "Autonomy support and need frustration in adolescent sport",
        "Van der Kaap, Soenens"], pages=12)
    assert _check(tmp_path, manuscript).version == "accepted"


def test_previews_wrong_papers_and_wrong_authors_fail(tmp_path):
    assert not _check(tmp_path, good_pdf(tmp_path, pages=2)).ok  # 2 of 12 pages
    other = make_pdf(tmp_path / "o.pdf", ["A completely different study of plants", "Jones"], pages=12)
    check = _check(tmp_path, other)
    assert not check.ok and "title" in check.reason
    wrong_author = make_pdf(tmp_path / "w.pdf", ["Autonomy support and need frustration in adolescent sport",
                                                 "Someone Else"], pages=12)
    check = _check(tmp_path, wrong_author)
    assert not check.ok and "author" in check.reason


def test_a_scan_is_accepted_only_when_found_by_identifier(tmp_path):
    blank = make_pdf(tmp_path / "scan.pdf", [], pages=12, body=False)
    assert not _check(tmp_path, blank).ok
    assert _check(tmp_path, blank, ff.Candidate("u", "s", by_identifier=True)).ok


# --- the cascade ------------------------------------------------------------------


class FakeHttp:
    def __init__(self, pages):
        self.pages = pages
        self.fetched = []

    def fetch(self, url, max_bytes=0, referer=None):
        self.fetched.append(url)
        status, ctype, body = self.pages.get(url, (404, "text/html", b"<html>not found</html>"))
        return ff.Fetched(status, ctype, body, url)

    def fetch_unblocked(self, url, budget):
        return None


def test_cascade_skips_bad_copies_and_stops_at_the_first_good_one(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)
    captcha = b"<html><title>Just a moment...</title>cf-chl</html>"
    landing = b'<html><head><meta name="citation_pdf_url" content="/paper.pdf"></head></html>'
    http = FakeHttp({
        "https://a.org/stub.pdf": (200, "application/pdf", good_pdf(tmp_path, pages=1)),
        "https://b.org/x": (403, "text/html", captcha),
        "https://c.org/landing": (200, "text/html", landing),
        "https://c.org/paper.pdf": (200, "application/pdf", good),
        "https://d.org/never.pdf": (200, "application/pdf", good),
    })

    def source(item, http_, settings, budget):
        yield ff.Candidate("https://a.org/stub.pdf", "A")
        yield ff.Candidate("https://b.org/x", "B")
        yield ff.Candidate("https://c.org/landing", "C")
        yield ff.Candidate("https://d.org/never.pdf", "D")

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [source]})
    path, cand, check, attempts = ff.find_pdf_for(
        ff.ItemInfo.from_zotero(ITEM), http, ff.Settings(), ff.Budget(tmp_path / "b.json"),
        steps=["open-access"], workdir=str(tmp_path),
    )
    assert cand.source == "C" and check.ok
    assert [a.outcome for a in attempts][:2] == ["only 1 of about 12 pages (preview or cover page)",
                                                "captcha or bot check (not solved)"]
    assert "https://d.org/never.pdf" not in http.fetched


def test_paid_steps_need_a_key_and_respect_the_budget(tmp_path):
    item = ff.ItemInfo.from_zotero(ITEM)
    budget = ff.Budget(tmp_path / "b.json")
    assert list(ff.src_scholar(item, None, ff.Settings(), budget)) == []
    assert list(ff.src_web(item, None, ff.Settings(), budget)) == []
    s = ff.Settings(keys={"tavily": "k"}, tavily_monthly=0)
    assert list(ff.src_web(item, None, s, budget)) == []
    budget.spend("serpapi", 3)
    assert budget.used("serpapi") == 3
    assert not ff.Budget(tmp_path / "b.json").allows("serpapi", 3)


def test_keys_come_from_config_client_env(home):
    cfg = home / ".config" / "zotero-mcp"
    cfg.mkdir(parents=True)
    (cfg / "config.json").write_text(
        '{"client_env": {"SERPAPI_API_KEY": "s1", "UNPAYWALL_EMAIL": "me@x.org"},'
        ' "fulltext_fetch": {"serpapi_monthly": 100}}'
    )
    s = ff.Settings.load()
    assert s.has("serpapi") and not s.has("tavily")
    assert s.email == "me@x.org" and s.serpapi_monthly == 100


def test_private_addresses_are_refused():
    http = ff.Http(ff.Settings(host_delay=0))
    got = http.fetch("http://127.0.0.1/secret.pdf")
    assert got.error == "address not allowed"


# --- the run --------------------------------------------------------------------


class FakeBackend:
    def __init__(self, items, children):
        self.items, self.children = items, children

    def list_items(self, item_type=None, limit=100):
        return list(self.items.values())

    def get_items(self, keys):
        return {k: self.items[k] for k in keys if k in self.items}

    def collection_items(self, key):
        return list(self.items.values())

    def get_children(self, keys, item_type=None):
        return {k: self.children.get(k, []) for k in keys}


class FakeWriter:
    def __init__(self):
        self.attached, self.tags = [], []

    def attach_pdf(self, item, path, title, note):
        assert Path(path).exists() and path.endswith(".pdf")
        self.attached.append((item.key, Path(path).name, title, note))
        return "ATT00001"

    def trash_child(self, parent, attachment_key):
        self.trashed = getattr(self, "trashed", []) + [(parent, attachment_key)]
        return True

    def set_tags(self, key, add=(), remove=()):
        self.tags.append((key, list(add), list(remove)))


def _backend():
    other = {"key": "NOPE0001", "data": {"key": "NOPE0001", "itemType": "journalArticle",
                                         "title": "A paper nobody has", "creators": [], "tags": []}}
    has_pdf = {"key": "HAVE0001", "data": {"key": "HAVE0001", "itemType": "journalArticle",
                                           "title": "Already here", "tags": []}}
    note = {"key": "NOTE0001", "data": {"key": "NOTE0001", "itemType": "note", "tags": []}}
    return FakeBackend(
        {"ABCD1234": ITEM, "NOPE0001": other, "HAVE0001": has_pdf, "NOTE0001": note},
        {"HAVE0001": [{"data": {"itemType": "attachment", "contentType": "application/pdf",
                                "linkMode": "imported_file"}}],
         "ABCD1234": [{"data": {"itemType": "attachment", "linkMode": "linked_url",
                                "contentType": "application/pdf"}}]},
    )


def test_run_attaches_tags_and_reports(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)

    def source(item, http_, settings, budget):
        if item.key == "ABCD1234":
            yield ff.Candidate("https://repo.org/aam.pdf", "Unpaywall (repository)", "accepted", by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [source]})
    writer = FakeWriter()
    report = ff.run(
        steps=["open-access"], log=lambda m: None, settings=ff.Settings(host_delay=0),
        http=FakeHttp({"https://repo.org/aam.pdf": (200, "application/pdf", good)}),
        writer_factory=lambda: writer, backend=_backend(),
    )
    statuses = {r.key: r.status for r in report.results}
    assert statuses == {"ABCD1234": "attached", "NOPE0001": "not found"}
    (key, filename, title, note), = writer.attached
    assert key == "ABCD1234"
    assert filename == "Van der Kaap 2021 - Autonomy support and need frustration in adolescent sport.pdf"
    # The source's own label wins: accepted manuscripts often print the DOI too.
    assert title == "Full Text PDF (accepted manuscript)"
    assert "Unpaywall (repository)" in note
    assert ("ABCD1234", [ff.TAG_FETCHED, "fulltext/accepted-manuscript"],
            [ff.TAG_NOT_FOUND, ff.TAG_CHECK_PDF, "fulltext/preprint", ff.TAG_PROOF]) \
        in writer.tags
    assert ("NOPE0001", [ff.TAG_NOT_FOUND], []) in writer.tags
    # A manuscript is the best copy for now: the published version is looked for again after the
    # retry period, not at the next run.
    entry = ff._load_state()["ABCD1234"]
    assert entry["bad_pdf"] == {"attachments": ["ATT00001"], "problem": "manuscript", "want_published": True}
    assert ff.published_searched_recently(entry, 30) and not ff.published_searched_recently(entry, 0)
    from zotero_mcp import maintenance

    assert maintenance._published_wanted_later(["ABCD1234", "NOPE0001"]) == ["ABCD1234"]
    assert Path(report.report_path).exists()
    assert "attached" in report.markdown()

    # A second run leaves the not-found item alone until --retry.
    items, _ = ff.select_items(backend=_backend())
    # ABCD1234 has its manuscript and waits for its published version; tags live in Zotero, not the fake.
    assert [i.key for i in items] == ["NOPE0001"]
    b = _backend()
    b.items["NOPE0001"]["data"]["tags"] = [{"tag": ff.TAG_NOT_FOUND}]
    assert [i.key for i in ff.select_items(backend=b)[0]] == []
    assert [i.key for i in ff.select_items(backend=b, retry=True)[0]] == ["ABCD1234", "NOPE0001"]


def test_dry_run_and_save_dir_write_nothing_to_zotero(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)

    def source(item, http_, settings, budget):
        yield ff.Candidate("https://repo.org/p.pdf", "Repo", by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [source]})

    def no_writer():
        raise AssertionError("must not write")

    http = FakeHttp({"https://repo.org/p.pdf": (200, "application/pdf", good)})
    report = ff.run(keys=["ABCD1234"], dry_run=True, steps=["open-access"], log=lambda m: None,
                    settings=ff.Settings(host_delay=0), http=http, writer_factory=no_writer, backend=_backend())
    assert [r.status for r in report.results] == ["found"]
    out = tmp_path / "saved"
    report = ff.run(keys=["ABCD1234", "HAVE0001"], save_dir=str(out), steps=["open-access"], log=lambda m: None,
                    settings=ff.Settings(host_delay=0), http=http, writer_factory=no_writer, backend=_backend())
    assert {r.key: r.status for r in report.results} == {"HAVE0001": "skipped", "ABCD1234": "found"}
    assert len(list(out.glob("ABCD1234 - *.pdf"))) == 1


def test_keys_file_wins_over_config_and_loses_to_the_environment(home, monkeypatch):
    cfg = home / ".config" / "zotero-mcp"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "config.json").write_text('{"client_env": {"SERPAPI_API_KEY": "old", "TAVILY_API_KEY": "t0"}}')
    (cfg / "keys.env").write_text(
        "﻿# my keys\nSERPAPI_API_KEY = new\nCORE_API_KEY=\"c1\"\n\nUNPAYWALL_EMAIL=me@ugent.be\n",
        encoding="utf-8",
    )
    s = ff.Settings.load()
    assert s.keys["serpapi"] == "new" and s.keys["tavily"] == "t0" and s.keys["core"] == "c1"
    assert s.email == "me@ugent.be"
    monkeypatch.setenv("SERPAPI_API_KEY", "env")
    assert ff.Settings.load().keys["serpapi"] == "env"


# --- new sources and the browser step ---------------------------------------------


def test_blocked_links_go_to_the_browser_step(tmp_path, monkeypatch):
    """A link that refused a plain download is retried once through the browser."""
    from zotero_mcp import fulltext_browser as fb

    good = good_pdf(tmp_path)
    blocked_page = b"<html><title>Just a moment...</title>cf-chl</html>"
    http = ff.Http(ff.Settings(host_delay=0))
    http.fetch = lambda url, max_bytes=0, referer=None: ff.Fetched(403, "text/html", blocked_page, url)
    http.fetch_unblocked = lambda url, budget: None

    class FakeSession:
        opened = []

        def start(self):
            return self

        def researchgate_allowed(self):
            return None

        def get_pdf(self, url, referer=None):
            raise AssertionError("ResearchGate is never fetched without the page")

        def goto(self, url):
            self.opened.append(url)
            return True

        def pdf_from_page(self):
            return ff.Fetched(200, "application/pdf", good, self.opened[-1])

        def close(self):
            pass

    http.browser = FakeSession()

    def plain(item, http_, settings, budget):
        yield ff.Candidate("https://www.researchgate.net/publication/1_X", "web search")

    monkeypatch.setattr(ff, "SOURCES", {"web": [plain], "browser": [fb.src_browser]})
    path, cand, check, attempts = ff.find_pdf_for(
        ff.ItemInfo.from_zotero(ITEM), http, ff.Settings(host_delay=0), ff.Budget(tmp_path / "b.json"),
        steps=["web", "browser"], workdir=str(tmp_path),
    )
    # No plain request to ResearchGate: repeated ones get the network flagged.
    assert attempts[0].outcome == "left for the browser step (site refuses plain downloads)"
    assert cand.source == "web search, in your browser" and check.ok
    assert FakeSession.opened == ["https://www.researchgate.net/publication/1_X"]


def test_browser_failure_is_reported_not_raised(tmp_path, monkeypatch):
    from zotero_mcp import fulltext_browser as fb

    def broken():
        raise fb.BrowserUnavailable("the browser step needs Playwright")

    cand = ff.Candidate("https://x.org/p", "publisher, in your browser", fetcher=fb._fetcher(broken))
    path, check, outcome = ff._try_candidate(
        ff.ItemInfo.from_zotero(ITEM), cand, None, ff.Settings(), ff.Budget(tmp_path / "b.json"), str(tmp_path)
    )
    assert path is None and outcome == "browser: the browser step needs Playwright"


def test_browser_step_is_not_in_the_default_run():
    assert "browser" in ff.STEPS and "browser" not in ff.DEFAULT_STEPS


def test_background_run_reports_through_status(home, monkeypatch):
    """The tool's fetch runs in its own process and reports through files."""
    import time

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # the child's home on Windows
    monkeypatch.setenv("ZOTERO_NO_CLAUDE", "1")
    monkeypatch.setenv("ZOTERO_LOCAL", "true")
    monkeypatch.setenv("ZOTERO_DB_PATH", str(home / "missing.sqlite"))
    run_id = ff.start_background_run({"keys": ["ABCD1234"], "steps": ["open-access"]})
    deadline = time.monotonic() + 90
    finished, text = False, ""
    while time.monotonic() < deadline and not finished:
        time.sleep(1)
        finished, text = ff.background_status(run_id)
    assert finished, text
    assert text  # a report, or the error it ran into: never silence


def test_papers_are_searched_at_once_and_the_browser_comes_after(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)
    order = []

    def open_access(item, http_, settings, budget):
        order.append(("open-access", item.key))
        return iter(())

    def browser(item, http_, settings, budget):
        order.append(("browser", item.key))
        if item.key == "ABCD1234":
            yield ff.Candidate("https://rg.net/a.pdf", "your browser", "published", by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [open_access], "browser": [browser]})
    events = []
    writer = FakeWriter()
    report = ff.run(
        steps=["open-access", "browser"], log=lambda m: None, settings=ff.Settings(host_delay=0),
        http=FakeHttp({"https://rg.net/a.pdf": (200, "application/pdf", good)}),
        writer_factory=lambda: writer, backend=_backend(), workers=2, progress=events.append,
    )
    # Every paper is tried by the other steps first; the browser comes after, one at a time.
    assert [o[0] for o in order] == ["open-access", "open-access", "browser", "browser"]
    assert [(r.key, r.status) for r in report.results] == [("ABCD1234", "attached"), ("NOPE0001", "not found")]
    statuses = [(e["key"], e["status"]) for e in events if e["key"] == "NOPE0001"]
    assert statuses == [("NOPE0001", "waiting"), ("NOPE0001", "searching"), ("NOPE0001", "waiting for browser"),
                        ("NOPE0001", "browser"), ("NOPE0001", "not found")]
    # Not found is only tagged once, after the browser step.
    assert writer.tags.count(("NOPE0001", [ff.TAG_NOT_FOUND], [])) == 1
    assert events[-1]["status"] == "done"


def test_the_progress_window_bookkeeping():
    from zotero_mcp.fulltext_window import Progress

    p = Progress()
    p.active_runs = 1
    for key, status in [("A", "waiting"), ("B", "waiting"), ("C", "skipped"), ("A", "searching"), ("A", "attached"),
                        ("B", "not found")]:
        p.apply({"key": key, "label": key, "status": status, "detail": ""})
    assert p.browser_button() == (True, "Search 1 not found with the browser")
    assert p.summary().startswith("Searching (2 of 2 done)") and p.fraction() == 1.0
    p.browser_busy = True
    assert p.browser_button()[0] is False
    p.browser_busy, p.active_runs = False, 0
    p.apply({"key": "B", "label": "B", "status": "browser"})
    p.apply({"key": "B", "label": "B", "status": "not found"})
    assert p.not_found_for_browser() == []      # tried with the browser already: not offered again
    assert p.summary() == "Done: 1 attached, 1 not found, 1 skipped (already a PDF, or no title)."


def test_a_pdf_marked_wrong_is_replaced_and_a_manuscript_only_by_the_published_version(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)
    item = json.loads(json.dumps(ITEM))
    backend = FakeBackend({"ABCD1234": item}, {"ABCD1234": [
        {"key": "BADPDF01", "data": {"key": "BADPDF01", "itemType": "attachment", "contentType": "application/pdf",
                                     "linkMode": "imported_file"}}]})
    version = {"v": "accepted"}

    def source(item_, http_, settings, budget):
        yield ff.Candidate("https://repo.org/x.pdf", "Unpaywall (repository)", version["v"], by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [source]})
    http = FakeHttp({"https://repo.org/x.pdf": (200, "application/pdf", good)})
    # Without a mark, the item has a PDF and is left alone.
    items, skipped = ff.select_items(keys=["ABCD1234"], backend=backend)
    assert not items and skipped[0].reason == "already has a PDF or EPUB"
    # The audit found the PDF is the manuscript: only the published version replaces it.
    ff.mark_bad_pdf("ABCD1234", "BADPDF01", "manuscript", want_published=True)
    writer = FakeWriter()
    report = ff.run(steps=["open-access"], log=lambda m: None, settings=ff.Settings(host_delay=0), http=http,
                    writer_factory=lambda: writer, backend=backend, workers=1)
    assert report.results[0].status == "not found" and not writer.attached
    assert not [t for t in writer.tags if ff.TAG_NOT_FOUND in t[1]]      # it keeps its manuscript, not "not found"
    assert ff.bad_pdf("ABCD1234")["attachments"] == ["BADPDF01"]
    version["v"] = "published"
    # Searched in vain just now: a whole-library run waits; --retry (or naming the paper) searches again.
    assert ff.select_items(backend=backend)[0] == []
    report = ff.run(steps=["open-access"], log=lambda m: None, settings=ff.Settings(host_delay=0), http=http,
                    writer_factory=lambda: writer, backend=backend, workers=1, retry=True)
    assert report.results[0].status == "attached" and writer.trashed == [("ABCD1234", "BADPDF01")]
    assert ff.bad_pdf("ABCD1234") == {}


# --- bot checks only the user's own browser passes ------------------------------


def test_links_blocked_in_a_normal_run_are_remembered_for_a_browser_only_run(tmp_path, monkeypatch):
    captcha = b"<html><title>Just a moment...</title>cf-chl</html>"

    def web(item, http_, settings, budget):
        if item.key == "ABCD1234":
            yield ff.Candidate("https://pub.org/doi/pdf/1", "publisher", "published", by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"web": [web]})
    http = FakeHttp({"https://pub.org/doi/pdf/1": (403, "text/html", captcha)})
    http.blocked = {}
    ff.run(keys=["ABCD1234"], steps=["web"], log=lambda m: None, settings=ff.Settings(host_delay=0), http=http,
           writer_factory=FakeWriter, backend=_backend(), workers=1)
    remembered = ff.remembered_blocked("ABCD1234")
    assert [c.url for c in remembered] == ["https://pub.org/doi/pdf/1"] and remembered[0].by_identifier

    # A browser-only run (the "with browser" action, the window's button) tries each paper once.
    calls = []

    def browser(item, http_, settings, budget):
        calls.append(item.key)
        return iter(())

    monkeypatch.setattr(ff, "SOURCES", {"browser": [browser]})
    report = ff.run(keys=["ABCD1234", "NOPE0001"], steps=["browser"], log=lambda m: None,
                    settings=ff.Settings(host_delay=0), http=FakeHttp({}), writer_factory=FakeWriter,
                    backend=_backend())
    assert calls == ["ABCD1234", "NOPE0001"]
    assert [r.status for r in report.results] == ["not found", "not found"]


def test_a_bot_check_hands_the_paper_to_the_users_own_browser(tmp_path, monkeypatch):
    from zotero_mcp import fulltext_browser as fb

    link = "https://www.tandfonline.com/doi/pdf/10.1080/x"

    def refused():
        raise fb.BrowserUnavailable(f"{fb.OWN_BROWSER}: {link}")

    def browser(item, http_, settings, budget):
        if item.key == "ABCD1234":
            yield ff.Candidate(link, "publisher, in your browser", "published", by_identifier=True,
                               fetcher=fb._fetcher(refused))

    monkeypatch.setattr(ff, "SOURCES", {"browser": [browser]})
    writer, events = FakeWriter(), []
    report = ff.run(keys=["ABCD1234", "NOPE0001"], steps=["browser"], log=lambda m: None,
                    settings=ff.Settings(host_delay=0), http=FakeHttp({}), writer_factory=lambda: writer,
                    backend=_backend(), progress=events.append)
    first, second = report.results
    assert (first.status, first.url) == ("needs your browser", link)
    assert second.status == "not found"
    # Only the paper nobody has is tagged not found; the other one is reachable, just not by a script.
    assert [t[0] for t in writer.tags] == ["NOPE0001"]
    assert {"key": "ABCD1234", "label": first.label, "status": "needs your browser", "detail": link} in events
    assert f"open {link} in your own browser" in report.markdown()


def test_the_fetchers_chrome_does_not_reopen_a_site_whose_bot_check_refused_it():
    from zotero_mcp import fulltext_browser as fb

    session = fb.BrowserSession(ff.Settings())
    session.robot_hosts.add("tandfonline.com")
    with pytest.raises(fb.BrowserUnavailable, match=fb.OWN_BROWSER):
        session.goto("https://www.tandfonline.com/doi/full/10.1080/x")


def test_pdfs_saved_to_downloads_are_matched_and_attached(tmp_path):
    good = good_pdf(tmp_path)
    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    make_pdf(downloads / "unrelated.pdf", ["A completely different paper", "about something else"])
    (downloads / "17408989.2026.pdf").write_bytes(good)
    writer, found, rounds = FakeWriter(), [], []

    def stop():
        rounds.append(1)
        return len(rounds) > 4

    got = ff.watch_downloads(["ABCD1234", "NOPE0001"], folder=downloads, since=0, timeout=60, stop=stop,
                             on_found=lambda key, detail: found.append(key), log=lambda m: None,
                             backend=_backend(), writer_factory=lambda: writer, sleep=lambda s: None)
    assert got == ["ABCD1234"] and found == ["ABCD1234"]
    assert len(writer.attached) == 1 and "your own browser" in writer.attached[0][3]
    assert len(writer.tags) == 1 and writer.tags[0][0] == "ABCD1234" and ff.TAG_FETCHED in writer.tags[0][1]
    assert writer.tags[0][2][:2] == [ff.TAG_NOT_FOUND, ff.TAG_CHECK_PDF] and ff.TAG_PROOF in writer.tags[0][2]


def test_the_window_offers_papers_behind_a_bot_check_to_the_users_own_browser():
    from zotero_mcp.fulltext_window import Progress

    p = Progress()
    p.apply({"key": "A", "label": "A", "status": "needs your browser", "detail": "https://pub.org/a"})
    p.apply({"key": "B", "label": "B", "status": "not found", "detail": ""})
    assert p.for_own_browser() == ["A"] and p.own_links["A"] == "https://pub.org/a"
    assert p.summary() == "Done: 0 attached, 1 not found, 1 for your own browser."
    assert [t[2] for t in p.todo()] == ["own", "browser"]
    assert p.chips() == [("ChipWarn", "⚠ 1 bot check"), ("ChipBad", "✗ 1 not found")]
    assert p.headline() == "Done · 2 papers"
    p.apply({"key": "A", "label": "A", "status": "waiting for your download", "detail": "https://pub.org/a"})
    assert p.for_own_browser() == [] and p.fraction() == 0.5
    p.apply({"key": "A", "label": "A", "status": "attached", "detail": "from your download"})
    assert p.summary() == "Done: 1 attached, 1 not found."


def test_no_second_pdf_when_zotero_attached_one_meanwhile(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)

    class Late(FakeBackend):
        calls = 0

        def get_children(self, keys, item_type=None):
            Late.calls += 1
            if Late.calls == 1:
                return {k: [] for k in keys}        # at selection: no PDF yet
            return {k: [{"data": {"itemType": "attachment", "contentType": "application/pdf",
                                  "linkMode": "imported_file"}}] for k in keys}

    def source(item, http_, settings, budget):
        yield ff.Candidate("https://repo.org/x.pdf", "Unpaywall (repository)", "published", by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [source]})
    writer = FakeWriter()
    report = ff.run(keys=["ABCD1234"], steps=["open-access"], log=lambda m: None, settings=ff.Settings(host_delay=0),
                    http=FakeHttp({"https://repo.org/x.pdf": (200, "application/pdf", good)}),
                    writer_factory=lambda: writer, backend=Late({"ABCD1234": ITEM}, {}), workers=1)
    assert [(r.status, r.reason) for r in report.results] == [("skipped", "a PDF arrived meanwhile")]
    assert writer.attached == []


def test_the_fetchers_chrome_comes_forward_only_while_a_page_needs_you(monkeypatch):
    from zotero_mcp import fulltext_browser as fb

    session = fb.BrowserSession(ff.Settings(), log=lambda m: None, wait_for_user=30)
    calls, pages = [], iter(["login", "login", None])
    monkeypatch.setattr(session, "set_window", lambda state: calls.append(state) or True)
    monkeypatch.setattr(session, "_blocked_reason", lambda: next(pages))
    monkeypatch.setattr(session, "_robot_check", lambda: False)
    session.page = type("Page", (), {"url": "https://login.example.org/", "bring_to_front": lambda self: None})()
    monkeypatch.setattr(fb.time, "sleep", lambda s: None)
    assert session.wait_if_blocked() is True
    assert calls == ["normal", "maximized", "minimized"]          # forward for the login, then back
    assert ff.Settings().browser_minimized is True


# --- copies found by title must be the work itself -------------------------------


def _title_item(**data):
    base = {"key": "TITLE001", "data": {"key": "TITLE001", "itemType": "journalArticle", "date": "1994",
            "title": "Motivation and strategy use in science: Individual differences and classroom effects",
            "creators": [{"creatorType": "author", "lastName": "Anderman"}], "DOI": "10.1002/tea.3660310805"}}
    base["data"].update(data)
    return ff.ItemInfo.from_zotero(base)


def test_a_copy_found_by_title_must_carry_the_title_itself_at_the_top():
    item = _title_item()
    web = ff.Candidate("https://school.org/goal_structures.pdf", "web search", None)
    review = ("Annu. Rev. Psychol. 2006. 57:487-503 doi: 10.1146/annurev.psych.56.091103.070258 CLASSROOM GOAL "
              "STRUCTURE, STUDENT MOTIVATION, AND ACADEMIC ACHIEVEMENT Judith L. Meece, Eric M. Anderman, Lynley H. "
              "Anderman. Motivation, strategy use, science classrooms, individual differences and effects ... " * 3)
    check = ff.check_pdf(item, {"pages": 17, "text": review}, web, 100_000)
    assert not check.ok and "another work" in check.reason
    # The same words without another DOI, but not printed as the title: not this work either.
    words = ("A review of motivation in science classrooms: strategy use, individual differences, classroom "
             "effects. Anderman reviews ... " * 40)
    assert not ff.check_pdf(item, {"pages": 17, "text": words}, web, 100_000).ok
    own = ("Journal of Research in Science Teaching 31(8) Motivation and Strategy Use in Science: Individual "
           "Differences and Classroom Effects Lynley Hicks Anderman and Allison J. Young ... " * 5)
    assert ff.check_pdf(item, {"pages": 17, "text": own}, web, 100_000).ok
    # The item's own DOI near the top counts as much as its title (some PDFs lose the title).
    garbled = ("Original research Anderman ... http://dx.doi.org/10.​1002/tea.​3660310805 motivation "
               "strategy use science individual differences classroom effects ... " * 5)
    assert ff.check_pdf(item, {"pages": 17, "text": garbled}, web, 100_000).ok
    # A publisher's preview is never the paper.
    preview = ff.Candidate("https://api.pageplace.de/preview/DT0400/preview-978.pdf", "web search", None)
    assert ff.check_pdf(item, {"pages": 17, "text": own}, preview, 100_000).reason.startswith("a preview")
    # Found by DOI: the usual check (the publisher's own copy).
    assert ff.check_pdf(item, {"pages": 17, "text": words}, ff.Candidate("https://pub.org/x.pdf", "Unpaywall", None,
                                                                         by_identifier=True), 100_000).ok


def test_recheck_moves_a_wrong_pdf_found_by_title_to_the_trash(tmp_path):
    import json as _json

    ff.state_dir().mkdir(parents=True, exist_ok=True)
    rows = [{"key": "TITLE001", "status": "attached", "source": "web search", "url": "https://school.org/x.pdf",
             "attachment_key": "ATTWRONG", "time": "2026-10-09T08:00:00"},
            {"key": "TITLE001", "status": "attached", "source": "Unpaywall", "url": "https://pub.org/y.pdf",
             "attachment_key": "ATTDOI01", "time": "2026-10-09T08:00:00"}]
    (ff.state_dir() / "log.jsonl").write_text("\n".join(_json.dumps(r) for r in rows), encoding="utf-8")
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF" + b"0" * 10_000)
    raw = {"key": "TITLE001", "data": {"key": "TITLE001", "itemType": "journalArticle", "date": "1994", "tags": [],
           "title": "Motivation and strategy use in science: Individual differences and classroom effects",
           "creators": [{"creatorType": "author", "lastName": "Anderman"}]}}
    writer = FakeWriter()
    text = "CLASSROOM GOAL STRUCTURE ... motivation strategy use science individual differences classroom effects Anderman " * 30
    totals = ff.recheck_attached(backend=FakeBackend({"TITLE001": raw}, {}), writer_factory=lambda: writer,
                                 paths=lambda k, a: str(pdf), probe=lambda p: {"pages": 12, "text": text},
                                 log=lambda m: None)
    assert totals == {"checked": 1, "wrong": 1, "gone": 0}          # only the copy found by title
    assert writer.trashed == [("TITLE001", "ATTWRONG")]
    assert ff._load_state()["TITLE001"]["rejected_urls"] == ["https://school.org/x.pdf"]


def test_a_scans_misread_title_still_counts():
    item = _title_item(itemType="thesis", DOI="", date="1985",
                       title="Control of level of challenge and its effect on task persistence: "
                             "A study of Csikszentmihalyi's concept of flow",
                       creators=[{"creatorType": "author", "lastName": "Kidd"}])
    scan = (",$ontnol of Level of challenge and Its Effect On Task Pensistence; A Study of csikszentmihalyi's "
            "concept of Flow by Karen Denise Kidd Thesis submitted to the Faculty ... " * 4)
    assert ff.title_near_top(item.title, scan)
    assert not ff.title_near_top(item.title, "Mastery motivation among students of the department of history " * 20)


# --- wrong copies seen in the 09-10-2026 run (arne.59) -------------------------------------


def _book(title, author, **data):
    base = {"key": "BOOK0001", "data": {"key": "BOOK0001", "itemType": "book", "date": "1986", "title": title,
            "creators": [{"creatorType": "author", "lastName": author}]}}
    base["data"].update(data)
    return ff.ItemInfo.from_zotero(base)


WEB = ff.Candidate("https://somewhere.edu/readings/x.pdf", "web search", None)


def test_a_title_only_cited_is_not_the_work():
    item = _book("Social Foundations of Thought and Action: A Social Cognitive Theory", "Bandura")
    chapter = ("SOCIAL COGNITIVE THEORY Albert Bandura Stanford University Bandura, A. (1989). Social cognitive "
               "theory. In R. Vasta (Ed.), Annals of child development. Many theories ... see Bandura, A. (1986). "
               "Social foundations of thought and action: A social cognitive theory. Englewood Cliffs ... " * 3)
    assert not ff.title_near_top(item.title, chapter, 8000)
    assert not ff.check_pdf(item, {"pages": 85, "text": chapter}, WEB, 900_000).ok
    title_page = ("SOCIAL FOUNDATIONS\nOF THOUGHT AND ACTION\nA Social Cognitive Theory\nALBERT BANDURA\n"
                  "Stanford University\nPRENTICE-HALL, Englewood Cliffs, New Jersey\n" + "Human agency ... " * 50)
    assert ff.check_pdf(item, {"pages": 617, "text": title_page}, WEB, 9_000_000).ok


def test_a_short_title_must_stand_as_a_title():
    raw = {"key": "CHAP0001", "data": {"key": "CHAP0001", "itemType": "bookSection", "date": "2009",
           "title": "Conscientiousness", "creators": [{"creatorType": "author", "lastName": "Roberts"}]}}
    item = ff.ItemInfo.from_zotero(raw)
    other = ("Developmental Psychology 2012\nWhat Is Conscientiousness and How Can It Be Assessed?\n"
             "Brent W. Roberts Carl Lejuez\n" + "Conscientiousness is one of the five broad traits of personality. " * 30)
    check = ff.check_pdf(item, {"pages": 17, "text": other}, WEB, 400_000)
    assert not check.ok and "inside other text" in check.reason
    own = "CHAPTER 25\nConscientiousness\nBrent W. Roberts, Joshua J. Jackson\nconscientiousness is ... " * 3
    assert ff.check_pdf(item, {"pages": 17, "text": own}, WEB, 400_000).ok
    raw["data"]["title"] = "The health belief model"
    raw["data"]["creators"] = [{"creatorType": "author", "lastName": "Champion"}]
    item = ff.ItemInfo.from_zotero(raw)
    paper = ("Running head: HEALTH BELIEF MODEL AND BREAST SELF-EXAMINATION\nAn application of the health belief "
             "model to the prediction of breast self-examination\nPaul Norman Kate Brain ... Champion (1984) ... " * 3)
    assert not ff.check_pdf(item, {"pages": 23, "text": paper}, WEB, 400_000).ok


def test_the_first_author_must_be_in_the_byline():
    raw = {"key": "ART00001", "data": {"key": "ART00001", "itemType": "journalArticle", "date": "2003",
           "title": "Development of play", "creators": [{"creatorType": "author", "lastName": "Pellegrini"}]}}
    item = ff.ItemInfo.from_zotero(raw)
    lillard = ("CHAPTER 11\nThe Development of Play\nANGELINE S. LILLARD\nINTRODUCTION 425 " + "play " * 700
               + " as Pellegrini (2009) argued ...")
    check = ff.check_pdf(item, {"pages": 44, "text": lillard}, WEB, 900_000)
    assert not check.ok and "byline" in check.reason
    own = "Development of play\nAnthony D. Pellegrini and Peter K. Smith\n" + "play " * 700
    assert ff.check_pdf(item, {"pages": 20, "text": own}, WEB, 900_000).ok


def test_parts_supplements_and_tiny_books_are_not_the_work():
    item = _title_item()
    own = ("Journal of Research in Science Teaching 31(8) Motivation and Strategy Use in Science: Individual "
           "Differences and Classroom Effects Lynley Hicks Anderman and Allison J. Young ... " * 5)
    doi = ff.Candidate("https://pub.org/x.pdf", "publisher", None, by_identifier=True)
    assert ff.check_pdf(item, {"pages": 17, "text": own}, doi, 100_000).ok
    for url in ("https://psycnet.apa.org/fulltext/2001-18027-000-FRM.pdf",
                "https://sk.sagepub.com/book/mono/preview/planning-focus-groups.pdf",
                "https://www.pearsonhighered.com/assets/preface/0/1/3/4/0134790545.pdf"):
        part = ff.Candidate(url, "publisher", None, by_identifier=True)
        assert not ff.check_pdf(item, {"pages": 17, "text": own}, part, 100_000).ok, url
    supp = "Supplementary Online Content\n" + own
    assert "supplement" in ff.check_pdf(item, {"pages": 33, "text": supp}, doi, 100_000).reason
    book = _book("Designing and Conducting Mixed Methods Research", "Creswell")
    review = "Designing and Conducting Mixed Methods Research : John W. Creswell ... book review " * 10
    assert not ff.check_pdf(book, {"pages": 3, "text": review}, doi, 100_000).ok


def test_an_items_url_field_is_checked_like_a_title_search(monkeypatch):
    item = _book("Foundations of clinical research: applications to practice", "Portney")
    item.url = "https://www.atsu.edu/policies/booklist.pdf"

    class Page:
        url, is_pdf, status = item.url, True, 200

    class Http:
        def fetch(self, url, **kw):
            return Page()

    cand, = ff.src_publisher(item, Http(), ff.Settings(), None)
    assert cand.by_identifier is False


def test_a_fetched_pdf_removed_by_hand_is_not_attached_again():
    ff.state_dir().mkdir(parents=True, exist_ok=True)
    ff._save_item_state("NOPE0001", {"status": "attached", "attached_url": "https://wrong.org/x.pdf",
                                     "attachment_key": "GONE0001", "last_attempt": "2026-10-09T08:00:00"})
    items, _ = ff.select_items(backend=_backend())
    assert "NOPE0001" in [i.key for i in items]
    entry = ff._load_state()["NOPE0001"]
    assert entry["rejected_urls"] == ["https://wrong.org/x.pdf"] and entry["status"] == "wrong pdf removed"
    assert "attachment_key" not in entry


def test_replacing_a_wrong_pdf_clears_its_finding_note(tmp_path, monkeypatch):
    good = good_pdf(tmp_path)

    def source(item, http_, settings, budget):
        if item.key == "ABCD1234":
            yield ff.Candidate("https://pub.org/vor.pdf", "publisher", "published", by_identifier=True)

    monkeypatch.setattr(ff, "SOURCES", {"open-access": [source]})
    ff.mark_bad_pdf("ABCD1234", "OLDPDF01", "another work", want_published=False)

    class Writer(FakeWriter):
        cleared = []

        def clear_findings(self, key):
            self.cleared.append(key)
            return 1

    writer = Writer()
    b = _backend()
    b.children["ABCD1234"] = [{"key": "OLDPDF01", "data": {"key": "OLDPDF01", "itemType": "attachment",
                                                            "linkMode": "imported_file",
                                                            "contentType": "application/pdf"}}]
    ff.run(keys=["ABCD1234"], steps=["open-access"], log=lambda m: None, settings=ff.Settings(host_delay=0),
           http=FakeHttp({"https://pub.org/vor.pdf": (200, "application/pdf", good)}),
           writer_factory=lambda: writer, backend=b)
    assert writer.cleared == ["ABCD1234"] and ("ABCD1234", "OLDPDF01") in writer.trashed


def test_an_affiliation_letter_on_the_name_still_counts_as_the_byline():
    text = "When and why do people avoid unknown probabilities\nCatrin Rodea,*, Leda Cosmidesb\naMax Planck"
    assert ff.author_near_top("Rode", text)
    assert not ff.author_near_top("Cosmid", text) and not ff.author_near_top("Tooby", text)


def test_shadow_libraries_are_never_used():
    assert ff.is_shadow_library("https://2024.sci-hub.ru/5938/abc/jang2008.pdf")
    assert ff.is_shadow_library("https://libgen.is/book/index.php?md5=1")
    assert ff.is_shadow_library("https://annas-archive.org/md5/1")
    assert not ff.is_shadow_library("https://repository.nie.edu.sg/bitstreams/af/download")
    assert not ff.is_shadow_library("https://www.frontiersin.org/articles/10.3389/x/pdf")
    item = ff.ItemInfo("K1", "journalArticle", "A title", ["Jang"], "2008")
    path, check, why = ff._try_candidate(item, ff.Candidate("https://sci-hub.se/10.1/x", "web search"),
                                         None, ff.Settings(), ff.Budget(path=None), "/tmp")
    assert path is None and "shadow" in why


def test_a_redirect_to_a_shadow_library_is_not_followed():
    class _Resp:
        status_code = 302
        headers = {"Location": "https://sci-hub.ru/x.pdf"}

        def close(self):
            pass

    class _Session:
        def get(self, url, **kw):
            assert "sci-hub" not in url
            return _Resp()

    http = ff.Http(ff.Settings(), session=_Session(), sleep=lambda s: None)
    http._pace = lambda url: None
    ff_public = ff._public_host
    try:
        ff._public_host = lambda url: True
        got = http.fetch("https://example.org/paper.pdf")
    finally:
        ff._public_host = ff_public
    assert "shadow" in got.error


class _ApiHttp:
    def __init__(self, data, status=200):
        self.data, self.status, self.calls = data, status, []

    def api_json(self, url, **kw):
        self.calls.append((url, kw))
        return self.status, self.data


def _parallel_settings():
    return ff.Settings(keys={"parallel": "k"}, parallel_monthly=2)


def test_parallel_search_yields_matching_pdfs_and_pages(tmp_path):
    item = ff.ItemInfo("K1", "journalArticle", "Supporting students' motivation during an uninteresting activity",
                       ["Jang"], "2008")
    title = item.title
    http = _ApiHttp({"results": [
        {"url": "https://sdt.org/docs/2008_Jang_JEP.pdf", "title": title, "excerpts": []},
        {"url": "https://repo.example.edu/entities/publication/abc", "title": title, "excerpts": ["Jang 2008"]},
        {"url": "https://other.example.org/x.pdf", "title": "Something else entirely", "excerpts": []},
        {"url": "https://sci-hub.se/10.1/x.pdf", "title": title, "excerpts": []},
        {"url": "https://www.researchgate.net/publication/1_x", "title": title, "excerpts": []},
    ]})
    budget = ff.Budget(tmp_path / "budget.json")
    cands = list(ff.src_parallel(item, http, _parallel_settings(), budget))
    urls = [c.url for c in cands]
    assert urls == ["https://sdt.org/docs/2008_Jang_JEP.pdf", "https://repo.example.edu/entities/publication/abc",
                    "https://www.researchgate.net/publication/1_x"]
    assert cands[0].source == "web search (Parallel)" and not cands[0].by_identifier
    assert cands[2].unblock
    url, kw = http.calls[0]
    assert url == "https://api.parallel.ai/v1/search"
    assert kw["headers"] == {"x-api-key": "k"}
    assert kw["body"]["advanced_settings"] == {"max_results": 10}
    assert budget.used("parallel") == 1


def test_parallel_stops_at_its_monthly_limit_and_without_a_key(tmp_path):
    item = ff.ItemInfo("K1", "journalArticle", "A title long enough", ["Jang"], "2008")
    budget = ff.Budget(tmp_path / "budget.json")
    http = _ApiHttp({"results": []})
    for _ in range(3):
        list(ff.src_parallel(item, http, _parallel_settings(), budget))
    assert len(http.calls) == 2
    assert "monthly limit of 2 searches" in ff.source_status(ff.src_parallel, _parallel_settings(), budget)
    assert list(ff.src_parallel(item, http, ff.Settings(), budget)) == []
    assert ff.src_parallel in ff.SOURCES["web"]


def test_a_main_title_with_another_subtitle_is_another_work():
    title = ("Adolescents as active managers of their own psychological needs: Examining the role of need "
             "crafting and integrative need regulation in adolescence")
    authors = ["Laporte", "Vandenkerckhove", "Brenning"]
    other = ("Journal of Adolescence 88 (2021) 67-83\nAdolescents as active managers of their own psychological needs:\n"
             "The role of psychological need crafting in adolescents' mental health\nNele Laporte, Bart Soenens")
    assert not ff.title_near_top(title, other, 2500, authors)
    own = other.replace("The role of psychological need crafting in adolescents' mental health",
                        "Examining the role of need crafting and integrative need regulation in adolescence")
    assert ff.title_near_top(title, own, 2500, authors)
    no_subtitle = "Adolescents as active managers of their own psychological needs\nNele Laporte, Bart Soenens"
    assert ff.title_near_top(title, no_subtitle, 2500, authors)
    assert ff.title_near_top(title, other, 2500)  # without authors (the chapter cutter): as before


def test_ocr_tolerance_does_not_swap_words():
    title = "Manual of the basic psychological need satisfaction and frustration scale (BPNSFS)"
    other = ("Frontiers in Psychology\nThe validation of the Norwegian Basic Psychological Need Satisfaction "
             "and Frustration Scale (BPNSFS): A stratified sampling procedure\nJolene van der Kaap-Deeder")
    assert not ff.title_near_top(title, other, 2500, ["Van der Kaap-Deeder"])
    ocr = "Manual of the basic psychologlcal need satisfactlon and frustratlon scale (BPNSFS)\nUGent"
    assert ff.title_near_top(title, ocr, 2500, ["Van der Kaap-Deeder"])


def test_a_registry_title_with_other_words_after_the_main_title_is_not_similar():
    assert ff.title_similarity("Materialistic values: Their causes and consequences",
                               "Materialistic Values and Goals") < 0.9
    assert ff.title_similarity("Materialistic values: Their causes and consequences", "Materialistic values") >= 0.9
    assert ff.title_similarity("Adolescents as active managers of their needs",
                               "Adolescents as active managers of their needs: a study") >= 0.9


def _probe(text, **kw):
    return {"pages": 25, "text": text, "meta_title": "", "meta_author": "", **kw}


def test_slides_are_not_the_paper():
    item = ff.ItemInfo("K", "journalArticle", "Multiple imputation using chained equations: Issues and guidance "
                       "for practice", ["White", "Royston"], "2011")
    text = ("Multiple imputation using chained equations: Issues and guidance for practice\nIan R. White, "
            "Patrick Royston and Angela M. Wood\nBy Gabrielle Simoneau\n" + "Missing data are common. " * 12)
    cand = ff.Candidate("https://x.org/slides.pdf", "web search")
    assert "slides" in ff.check_pdf(item, _probe(text, probed=4, landscape=4), cand, 90_000).reason
    assert ff.check_pdf(item, _probe(text, probed=4, landscape=0), cand, 90_000).ok


def test_a_later_edition_of_a_book_is_refused():
    item = ff.ItemInfo("K", "book", "Foundations of mixed methods research", ["Teddlie", "Tashakkori"], "2009")
    text = "Foundations of Mixed Methods Research\nTeddlie Tashakkori\n© 2021 by SAGE Publications, Inc\n" * 3
    check = ff.check_pdf(item, _probe(text, pages=178), ff.Candidate("https://x.org/b.pdf", "web search"), 900_000)
    assert not check.ok and "another edition" in check.reason
    reprint = text.replace("© 2021", "© 2009")
    assert ff.check_pdf(item, _probe(reprint, pages=178), ff.Candidate("https://x.org/b.pdf", "web search"),
                        900_000).ok


class _FakeApiResponse:
    def __init__(self, url, status=200, headers=None, body=b"%PDF-1.7 x"):
        self.url, self.status, self.headers, self._body = url, status, headers or {}, body

    def body(self):
        return self._body


class _FakeRequestContext:
    """``BrowserContext.request``: answers from a table, records what was asked."""

    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def get(self, url, **kw):
        self.asked.append(url)
        return self.answers[url]


def _browser_with(answers, monkeypatch, public=lambda url: "internal" not in url):
    from types import SimpleNamespace

    from zotero_mcp import fulltext_browser as fb

    monkeypatch.setattr(ff, "_public_host", public)
    session = fb.BrowserSession(ff.Settings(), log=lambda m: None)
    session.ctx = SimpleNamespace(request=_FakeRequestContext(answers))
    return session


def test_the_browser_download_refuses_a_local_address_a_page_links_to(monkeypatch):
    """A link on an open page must not reach the user's own network through the browser."""
    session = _browser_with({}, monkeypatch)
    got = session.get_pdf("http://internal.lan/router/reboot.pdf")
    assert got.error == "address not allowed" and session.ctx.request.asked == []


def test_the_browser_download_checks_every_redirect(monkeypatch):
    session = _browser_with({
        "https://pub.org/a.pdf": _FakeApiResponse("https://pub.org/a.pdf", 302,
                                                  {"location": "http://internal.lan/x.pdf"}),
    }, monkeypatch)
    got = session.get_pdf("https://pub.org/a.pdf")
    assert got.error == "address not allowed"
    assert session.ctx.request.asked == ["https://pub.org/a.pdf"]


def test_the_browser_download_follows_a_public_redirect(monkeypatch):
    session = _browser_with({
        "https://pub.org/a.pdf": _FakeApiResponse("https://pub.org/a.pdf", 301, {"location": "/b.pdf"}),
        "https://pub.org/b.pdf": _FakeApiResponse("https://pub.org/b.pdf"),
    }, monkeypatch)
    got = session.get_pdf("https://pub.org/a.pdf")
    assert got.is_pdf and got.url == "https://pub.org/b.pdf" and not got.error


def test_the_attached_file_name_holds_no_path_from_an_institutional_author(tmp_path):
    """A one-field creator ("OECD/IEA") is the first author, and named a folder that did not exist."""
    item = ff.ItemInfo(key="K", item_type="report", title="World Energy Outlook",
                       authors=["OECD/IEA"], year="2020")
    name = ff._safe_filename(item)
    assert name == "OECD IEA 2020 - World Energy Outlook.pdf"
    (tmp_path / name).write_bytes(b"%PDF-")      # opens as one file in the folder
    odd = ff.ItemInfo(key="K", item_type="dataset", title="x", authors=["..\\..\\Users: Public"], year="")
    assert not set(ff._safe_filename(odd)) & set('\\/:*?"<>|')
