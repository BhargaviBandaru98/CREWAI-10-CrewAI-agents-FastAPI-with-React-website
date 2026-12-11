"""Privacy, file access, page downloads, uploads, URL checks, output cleanup and the website routes."""

import io
import os
import time

import pytest
from fastapi import HTTPException, UploadFile


# ---- Lead Scout: one visitor never sees another visitor's leads ---------------------------------

def test_lead_runs_are_private(appmod, monkeypatch):
    class FakeCrew:
        def __init__(self, *a, **k):
            pass

        def kickoff(self, *a, **k):
            return None

    profile = appmod.CompanyProfile(company_name="Acme", industry="x", what_they_do="x", estimated_size="1-10",
                                    target_customers="x", buying_signals=[], likely_needs=[])
    monkeypatch.setattr(appmod, "Crew", FakeCrew)
    monkeypatch.setattr(appmod, "task_pydantic", lambda task, schema: profile)
    monkeypatch.setattr(appmod, "llm_structured", lambda *a, **k: appmod.LeadScore(
        score=55, reasoning="ok", fit_signals=[], concerns=[]))  # warm -> nurture list too

    def run(name, email):
        req = appmod.Agent9Request(name=name, email=email, company_website="https://example.com",
                                   product_description="An invoice tool for shops",
                                   ideal_customer_profile="Small shops with many invoices")
        return appmod.run_lead_flow(req)

    first = run("Alice One", "alice@example.com")
    second = run("Bob Two", "bob@example.com")
    for out, mine, other in ((first, "alice@", "bob@"), (second, "bob@", "alice@")):
        assert set(out["files"]) == {"leads.csv", "nurture_list.csv"}
        for text in out["files"].values():
            assert mine in text and other not in text
    shared = [p for p in (appmod.OUTPUT_DIR / "agent9").iterdir() if p.is_file()]
    assert shared == []  # no server-wide lead list


# ---- Files: agents only read their own run folder -------------------------------------------------

def test_file_reader_is_confined_to_the_run(appmod):
    _, run_a = appmod.new_run_dir("agent3")
    _, run_b = appmod.new_run_dir("agent3")
    (run_a / "transcript.txt").write_text("meeting A", encoding="utf-8")
    (run_b / "secret.txt").write_text("other user's data", encoding="utf-8")
    reader = appmod.run_file_reader(run_a / "transcript.txt")
    assert "meeting A" in reader.run()
    leaked = reader.run(file_path=str(run_b / "secret.txt"))
    assert "other user's data" not in leaked


# ---- Page reader: SSRF stays blocked, size is limited, the page is recorded as read -------------

def test_scraper_blocks_internal_addresses(appmod):
    out = appmod.LimitedScrapeWebsiteTool().run(website_url="http://127.0.0.1:9/")
    assert out.startswith("Could not read")


def test_scraper_refuses_huge_pages(appmod, monkeypatch):
    def too_big(url, **kw):
        raise ValueError(f"Response body from '{url}' exceeds the {kw['max_bytes']} byte limit.")

    monkeypatch.setattr(appmod, "safe_get_bounded", too_big)
    out = appmod.LimitedScrapeWebsiteTool().run(website_url="https://example.com/huge")
    assert "too large" in out


def test_scraper_reads_and_records(appmod, monkeypatch):
    html = b"<html><body><h1>Hello</h1><p>" + b"word " * 5000 + b"</p></body></html>"
    calls = {}

    def fake(url, **kw):
        calls.update(kw)
        return html, "text/html; charset=utf-8", "https://www.example.com/final"

    monkeypatch.setattr(appmod, "safe_get_bounded", fake)
    tok = (appmod._seen_urls.set(set()), appmod._read_urls.set(set()))
    try:
        tool = appmod.LimitedScrapeWebsiteTool()
        tool.max_chars = 500
        out = tool.run(website_url="https://Example.com/start")
        assert "Hello" in out and out.endswith("[content truncated]")
        assert appmod.was_read("https://example.com/start") and appmod.was_read("https://example.com/final")
        assert appmod.was_site_read("https://example.com/other-page")
    finally:
        appmod._seen_urls.reset(tok[0])
        appmod._read_urls.reset(tok[1])
    assert calls["max_bytes"] == appmod.SCRAPE_MAX_BYTES


def test_scraper_refuses_binary_files(appmod, monkeypatch):
    monkeypatch.setattr(appmod, "safe_get_bounded", lambda url, **kw: (b"%PDF", "application/pdf", url))
    assert appmod.LimitedScrapeWebsiteTool().run(website_url="https://example.com/a.pdf").startswith("Could not read")


# ---- Sources: only exact URLs a tool returned count as verified -----------------------------------

def test_verified_only_needs_exact_url(appmod):
    tok = appmod._seen_urls.set({appmod._norm_url("https://www.example.com/news")})
    try:
        items = ["https://example.com/news/", "https://example.com/news/made-up-article", "https://example.com",
                 "HTTPS://WWW.EXAMPLE.COM/news#top"]
        assert appmod.verified_only(items) == ["https://example.com/news/", "HTTPS://WWW.EXAMPLE.COM/news#top"]
    finally:
        appmod._seen_urls.reset(tok)


def test_norm_url_keeps_path_case(appmod):
    assert appmod._norm_url("HTTPS://WWW.Example.COM/Docs/Page/") == "example.com/Docs/Page"


# ---- Uploads ---------------------------------------------------------------------------------------

class CountingIO(io.BytesIO):
    def __init__(self, data):
        super().__init__(data)
        self.max_read = 0

    def read(self, size=-1):
        out = super().read(size)
        self.max_read = max(self.max_read, len(out))
        return out


def test_upload_reads_at_most_limit_plus_one(appmod, monkeypatch):
    monkeypatch.setattr(appmod, "MAX_UPLOAD_MB", 1)
    stream = CountingIO(b"x" * (3 * 1024 * 1024))
    with pytest.raises(HTTPException) as e:
        appmod.read_upload(UploadFile(stream, filename="big.txt"), (".txt",))
    assert e.value.status_code == 413
    assert stream.max_read == 1024 * 1024 + 1


def test_too_many_resumes_rejected_before_reading(client):
    files = [("resumes", (f"r{i}.txt", b"resume text", "text/plain")) for i in range(11)]
    r = client.post("/agent6", data={"job_description": "We need a Python developer with FastAPI skills."},
                    files=files)
    assert r.status_code == 422 and "Maximum 10" in r.json()["detail"]


# ---- Model output cleanup --------------------------------------------------------------------------

@pytest.mark.parametrize("raw,expected", [
    ("```markdown\n# Title\nBody\n```", "# Title\nBody"),
    ("Here is the post:\n```markdown\n# Title\nBody\n```", "# Title\nBody"),
    ("```md\n# T\n```\nLet me know if you want changes.", "# T"),
    ("```\nplain\n```", "plain"),
    ("# Report\nSome text\n```python\nprint(1)\n```", "# Report\nSome text\n```python\nprint(1)\n```"),
    ("# Already clean", "# Already clean"),
])
def test_strip_fences(appmod, raw, expected):
    assert appmod.strip_fences(raw) == expected


def test_review_feedback_never_crashes(appmod):
    assert appmod._parse_feedback('{"decision": "approved"}') == {"decision": "approved", "notes": ""}
    assert appmod._parse_feedback('{"decision": "revise", "notes": "shorter"}')["notes"] == "shorter"
    assert appmod._parse_feedback("not json")["decision"] == "revise"
    assert appmod._parse_feedback(None)["decision"] == "approved"
    assert appmod._parse_feedback("[1, 2]")["decision"] == "revise"


# ---- Old run folders are deleted ------------------------------------------------------------------

def test_cleanup_removes_only_old_runs(appmod, monkeypatch):
    _, old = appmod.new_run_dir("agent6")
    _, new = appmod.new_run_dir("agent6")
    (old / "resume.txt").write_text("personal data", encoding="utf-8")
    past = time.time() - 10 * 3600
    os.utime(old, (past, past))
    db = appmod.OUTPUT_DIR / "flows.db"
    db.touch()
    os.utime(db, (past, past))
    monkeypatch.setattr(appmod, "OUTPUT_RETENTION_HOURS", 6)
    monkeypatch.setattr(appmod, "_last_cleanup", {"at": 0.0})
    appmod._cleanup_old_runs()
    assert not old.exists() and new.exists() and db.exists()


# ---- Website routes -------------------------------------------------------------------------------

def test_website_and_404s(client, appmod):
    if not (appmod.FRONTEND_DIST / "index.html").exists():
        pytest.skip("frontend/dist not built")
    assert "text/html" in client.get("/").headers["content-type"]
    assert "text/html" in client.get("/projects/agent1").headers["content-type"]
    assert client.get("/agent1").status_code == 404
    assert client.get("/missing-file.js").status_code == 404
    assert client.get("/assets/nope.css").status_code == 404
    assert client.get("/api").json()
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/docs").status_code == 200


def test_no_cors_by_default(client):
    r = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in {k.lower() for k in r.headers}


# ---- Web search: only real links are used as sources ----------------------------------------------

def test_search_drops_relative_links_and_falls_back(appmod, monkeypatch):
    import ddgs

    calls = []

    class FakeDDGS:
        def text(self, query, max_results=6, backend="auto"):
            calls.append(backend)
            if backend == "auto":
                return [{"title": "A", "href": "/go/v1/abc", "body": "x"}]
            return [{"title": "B", "href": "https://example.org/b", "body": "y"}]

    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)
    tok = appmod._seen_urls.set(set())
    try:
        out = appmod.duckduckgo_search.run(query="test")
        assert "/go/v1" not in out and "https://example.org/b" in out
        assert appmod.seen_urls() == {"example.org/b"}
    finally:
        appmod._seen_urls.reset(tok)
    assert calls == ["auto", appmod.SEARCH_FALLBACK_BACKENDS]


def test_search_no_results_message(appmod, monkeypatch):
    import ddgs
    from ddgs.exceptions import DDGSException

    class EmptyDDGS:
        def text(self, *a, **k):
            raise DDGSException("No results found.")

    monkeypatch.setattr(ddgs, "DDGS", EmptyDDGS)
    assert appmod.duckduckgo_search.run(query="zzz").startswith("No results found")
