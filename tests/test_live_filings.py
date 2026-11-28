"""Live filings fallback: discovery, safe download, chunking, retrieval, caching (no network)."""
import datetime as dt
import json

import fitz
import pytest

import live_filings as lf

SCREENER_HTML = """
<html><body><h1>Acme Industries Ltd</h1>
<section id="documents">
  <div class="documents annual-reports"><ul>
    <li><a href="https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar2026.pdf">Annual Report 2026 from bse</a></li>
    <li><a href="https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar2025.pdf">Annual Report 2025 from bse</a></li>
    <li><a href="/no-year/">Financial Year</a></li>
  </ul></div>
  <div class="documents concalls"><ul>
    <li><div class="nowrap">Oct 2026</div>
      <a href="https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=q2.pdf">Transcript</a>
      <a href="https://acme.example.com/q2-ppt.pdf">PPT</a></li>
    <li><div class="nowrap">Oct 2026</div>
      <a href="https://acme.example.com/q2-dup.pdf">Transcript</a></li>
    <li><div class="nowrap">Jul 2026</div>
      <a href="https://acme.example.com/q1.pdf">Transcript</a></li>
    <li><div class="nowrap">Apr 2026</div>
      <a href="https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=q4.pdf">Transcript</a></li>
  </ul></div>
</section></body></html>
"""


def make_pdf(pages: list[str]) -> bytes:
    doc = fitz.open()
    for text in pages:
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(36, 36, 560, 800), text, fontsize=7)
    data = doc.tobytes()
    doc.close()
    return data


class FakeResp:
    def __init__(self, status=200, body=b"", headers=None):
        self.status_code = status
        self.content = body if isinstance(body, bytes) else body.encode()
        self.text = self.content.decode("utf-8", "ignore")
        self.headers = headers or {}

    def json(self):
        return json.loads(self.text)

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def iter_content(self, size):
        for i in range(0, len(self.content), size):
            yield self.content[i:i + size]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    def get(self, url, **kw):
        self.requested.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp() if callable(resp) else resp
        return FakeResp(404)


# ── Discovery ──────────────────────────────────────────────────────────────

def test_parse_and_select_documents(monkeypatch):
    monkeypatch.setattr(lf, "MAX_ANNUAL_REPORTS", 1)
    monkeypatch.setattr(lf, "MAX_TRANSCRIPTS", 2)
    parsed = lf.parse_screener_documents(SCREENER_HTML)
    assert parsed["company_name"] == "Acme Industries Ltd"
    assert [a["year"] for a in parsed["annual_reports"]] == [2026, 2025]
    assert len(parsed["transcripts"]) == 4  # PPT chip ignored

    docs = lf.select_documents("ACME", parsed)
    assert [(d.doc_type, d.fiscal_period) for d in docs] == [
        ("annual_report", "FY26"),
        ("concall_transcript", "Q2_FY27"),
        ("concall_transcript", "Q1_FY27"),
    ]
    # Two Oct 2026 transcripts: the exchange-hosted copy wins.
    assert "bseindia.com" in docs[1].url


@pytest.mark.parametrize("month,expected", [
    ((2026, 10), "Q2_FY27"), ((2026, 7), "Q1_FY27"), ((2026, 5), "Q4_FY26"),
    ((2026, 1), "Q3_FY26"), ((2026, 3), "Q3_FY26"), ((2026, 4), "Q4_FY26"),
])
def test_quarter_discussed(month, expected):
    assert lf.quarter_discussed(dt.date(*month, 1))[0] == expected


def test_valid_symbol():
    assert lf.valid_symbol("TCS") and lf.valid_symbol("M&M") and lf.valid_symbol("BAJAJ-AUTO")
    assert not lf.valid_symbol("../etc") and not lf.valid_symbol("") and not lf.valid_symbol("A" * 30)


# ── Safe download ──────────────────────────────────────────────────────────

def test_bse_download_candidates():
    c = lf.download_candidates("https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=abc-1.pdf")
    assert c[1:] == [
        "https://www.bseindia.com/xml-data/corpfiling/AttachLive/abc-1.pdf",
        "https://www.bseindia.com/xml-data/corpfiling/AttachHis/abc-1.pdf",
    ]
    assert lf.download_candidates("https://nsearchives.nseindia.com/x.pdf") == ["https://nsearchives.nseindia.com/x.pdf"]


@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "http://127.0.0.1/x.pdf", "http://169.254.169.254/latest", "http://localhost/x.pdf",
    "http://intranet/x.pdf", "http://redis.internal/x",
])
def test_assert_safe_url_rejects(url):
    with pytest.raises(lf.UnsafeUrlError):
        lf.assert_safe_url(url)


def test_download_refuses_redirect_off_allowlist():
    session = FakeSession({
        "https://www.bseindia.com/a.pdf": FakeResp(302, headers={"location": "http://169.254.169.254/meta"}),
    })
    with pytest.raises(lf.UnsafeUrlError):
        lf.download_pdf(session, "https://www.bseindia.com/a.pdf", set())
    with pytest.raises(lf.UnsafeUrlError):
        lf.download_pdf(session, "https://evil.example.org/a.pdf", set())


def test_download_rejects_non_pdf_and_follows_allowed_redirect():
    pdf = make_pdf(["hello"])
    session = FakeSession({
        "https://www.bseindia.com/html.pdf": FakeResp(200, b"<html>blocked</html>"),
        "https://www.bseindia.com/r.pdf": FakeResp(301, headers={"location": "https://nsearchives.nseindia.com/f.pdf"}),
        "https://nsearchives.nseindia.com/f.pdf": FakeResp(200, pdf),
    })
    with pytest.raises(ValueError, match="not a PDF"):
        lf.download_pdf(session, "https://www.bseindia.com/html.pdf", set())
    assert lf.download_pdf(session, "https://www.bseindia.com/r.pdf", set()) == pdf


# ── Chunking + retrieval ───────────────────────────────────────────────────

def test_chunk_pages_pins_pages_and_overlaps():
    long = "\n".join(f"line {i} " + "x" * 60 for i in range(40))
    chunks = lf.chunk_pages([(1, "short"), (2, long)], size=500, overlap=100)
    assert all(p == 2 for p, _ in chunks)
    assert len(chunks) > 3
    assert all(len(t) <= 500 for _, t in chunks)


def _corpus():
    chunks = [
        lf.LiveChunk("c_ar", "Revenue from operations grew on strong deal wins and record TCV of $9.6 billion.",
                     "ACME Annual Report FY26", "annual_report", "https://www.bseindia.com/ar.pdf", 12, "FY26", "FY26"),
        lf.LiveChunk("c_q2", "Operating margin was 25.2%, up 70 basis points sequentially.",
                     "ACME Concall Transcript Q2 FY27", "concall_transcript", "https://www.bseindia.com/q2.pdf", 4, "Q2_FY27", "FY27"),
        lf.LiveChunk("c_ann", "Dividend\nBoard declared an interim dividend of Rs 11 per share.",
                     "NSE announcement 2026-10-08: Dividend", "announcement", "", None, "", "FY27", "2026-10-08"),
    ]
    return lf.LiveCorpus(ticker="ACME", built_at=1.0, documents=[], chunks=chunks)


def test_search_ranks_and_filters():
    c = _corpus()
    top = c.search("operating margin", top_k=2)
    assert top[0]["chunk_id"] == "c_q2"
    assert top[0]["metadata"]["source_mode"] == "live_fetch"
    assert top[0]["metadata"]["url"].endswith("q2.pdf")

    assert c.search("deal wins TCV", target_fiscal_year=["FY26"])[0]["chunk_id"] == "c_ar"
    assert c.search("operating margin", target_fiscal_period="Q2_FY27")[0]["chunk_id"] == "c_q2"
    # No silent unfilter: an empty filtered set is reported, not widened.
    miss = c.search("operating margin", target_fiscal_period="FY22")
    assert miss[0]["chunk_id"] is None and miss[0]["text"] == lf.DATA_UNAVAILABLE
    assert c.search("dividend", doc_types=["annual_report"])[0]["chunk_id"] is None
    assert c.search("zzzz nothing")[0]["chunk_id"] is None


def test_page_text_joins_windows_of_one_page():
    c = _corpus()
    c.chunks.append(lf.LiveChunk("c_q2b", "Second window of page four.", "ACME Concall Transcript Q2 FY27",
                                 "concall_transcript", "https://www.bseindia.com/q2.pdf", 4, "Q2_FY27", "FY27"))
    c.reindex()
    assert "Second window" in c.page_text("c_q2") and "Operating margin" in c.page_text("c_q2b")
    assert c.page_text("c_ann") == c.get_chunk("c_ann").text
    assert c.page_text("missing") is None


def test_announcements_and_roundtrip():
    c = _corpus()
    anns = c.announcements("dividend")
    assert anns and anns[0]["chunk_id"] == "c_ann"
    again = lf.LiveCorpus.from_dict(json.loads(json.dumps(c.to_dict())))
    assert again.get_chunk("c_q2").page == 4
    assert again.search("operating margin")[0]["chunk_id"] == "c_q2"


# ── End to end build (fake network) ────────────────────────────────────────

def test_build_live_corpus_end_to_end(monkeypatch):
    monkeypatch.setattr(lf, "MAX_ANNUAL_REPORTS", 1)
    monkeypatch.setattr(lf, "MAX_TRANSCRIPTS", 2)
    monkeypatch.setenv("LIVE_DOCS_AUTO_INGEST", "0")
    transcript = make_pdf([("Operating margin improved to 24.1% this quarter on pricing. " * 30) for _ in range(4)])
    annual = make_pdf([("Related party transactions were at arm's length and approved by the audit committee. " * 25)
                       for _ in range(3)])
    nse = json.dumps([{
        "seq_id": "1", "an_dt": dt.date.today().strftime("%d-%b-%Y") + " 10:00:00", "desc": "Outcome of Board Meeting",
        "attchmntText": "Board approved acquisition of Beta Ltd.", "attchmntFile": "https://nsearchives.nseindia.com/a.pdf",
    }])
    session = FakeSession({
        "https://www.screener.in/company/ACME/consolidated/": FakeResp(200, SCREENER_HTML),
        "https://www.nseindia.in/api/corporate-announcements": FakeResp(200, nse),
        "https://www.bseindia.com/xml-data/corpfiling/AttachHis/ar2026.pdf": FakeResp(200, annual),
        "https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=q2.pdf": FakeResp(200, transcript),
        "https://acme.example.com/q1.pdf": FakeResp(200, b"<html>not a pdf</html>"),
    })
    corpus = lf.build_live_corpus("ACME", session=session)

    assert corpus.company_name == "Acme Industries Ltd"
    status = {d.label: d.status for d in corpus.documents}
    assert status["ACME Annual Report FY26"] == "ready"
    assert status["ACME Concall Transcript Q2 FY27"] == "ready"
    assert status["ACME Concall Transcript Q1 FY27"] == "failed"
    assert any(d.doc_type == "announcement" and d.status == "ready" for d in corpus.documents)
    hit = corpus.search("operating margin pricing")[0]
    assert hit["metadata"]["doc_type"] == "concall_transcript" and hit["metadata"]["page"] in (1, 2, 3, 4)
    assert corpus.announcements("acquisition")[0]["text"].startswith("Outcome of Board Meeting")
    # IR host came from Screener's own link, so it was allowed; nothing else was requested.
    assert all(u.startswith(("https://www.screener.in", "https://www.nseindia.in", "https://www.bseindia.com",
                             "https://acme.example.com")) for u in session.requested)


def test_build_live_corpus_fails_soft():
    corpus = lf.build_live_corpus("ACME", session=FakeSession({}))
    assert corpus.chunks == [] and "screener" in corpus.error and "nse" in corpus.error
    assert "no filings could be fetched" in corpus.source_note()
    assert lf.build_live_corpus("../../x").error.startswith("invalid NSE symbol")


def test_get_live_corpus_caches(monkeypatch, tmp_path):
    monkeypatch.setattr(lf, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(lf, "_memory", {})
    builds = []

    def fake_build(ticker, session=None):
        builds.append(ticker)
        c = _corpus()
        c.ticker, c.built_at = ticker, __import__("time").time()
        return c

    monkeypatch.setattr(lf, "build_live_corpus", fake_build)
    first = lf.get_live_corpus("acme")
    assert lf.get_live_corpus("ACME") is first
    lf._memory.clear()
    assert lf.get_live_corpus("ACME").get_chunk("c_q2") is not None  # from disk
    assert builds == ["ACME"]
    assert (tmp_path / "ACME.json").exists()
    assert lf.peek_live_corpus("acme") is not None


def test_rag_query_delegates_to_live_corpus_when_store_empty(monkeypatch):
    import rag_engine

    class EmptyCollection:
        def count(self):
            return 0

        def query(self, **kw):
            raise AssertionError("vector store must not be queried")

    monkeypatch.setattr(rag_engine, "get_collection", lambda t: EmptyCollection())
    monkeypatch.setattr(lf, "_memory", {"ACME": _corpus()})
    hits = rag_engine.query("ACME", "operating margin", top_k=1, target_fiscal_year=["FY27", "FY26"])
    assert hits[0]["chunk_id"] == "c_q2"
    hits = rag_engine.query("ACME", "operating margin", top_k=1, doc_type_filter="annual_report")
    assert hits[0]["chunk_id"] is None

    from core.tools import _search_doc
    res = _search_doc("", "operating margin", 1, "ACME", default_fiscal_period="Q2_FY27")
    assert res[0]["chunk_id"] == "c_q2" and res[0]["position"] == "live_filing" and res[0]["url"]
