"""
live_filings.py — On-demand filings corpus for tickers with no ingested documents.

Adapted from FINN's (github.com/Sudarshan50/enam-assignment) document discovery:
Screener's #documents section links each company's annual reports and concall
transcripts on BSE/NSE. When a ticker has zero chunks in ChromaDB we fetch the
latest few of those PDFs plus recent NSE corporate announcements, extract page
text, and serve them through lexical (BM25) retrieval with stable chunk ids,
page numbers and source URLs. No embeddings are needed, so this works without
a Voyage key; with LIVE_DOCS_AUTO_INGEST=1 and a Voyage key the PDFs are also
ingested into the vector store so later runs use full RAG.
"""

import datetime as _dt
import hashlib
import ipaddress
import json
import math
import os
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from typing import Optional
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from utils.logger import get_logger

logger = get_logger(__name__)

SCREENER_BASE = "https://www.screener.in"
NSE_API_BASE = "https://www.nseindia.in/api"
BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}

# Exchange archives where filings live; company IR hosts are added per build
# from Screener's own links (never from user input).
DOCUMENT_HOST_SUFFIXES = ("bseindia.com", "nseindia.com", "nseindia.in")

MAX_PDF_BYTES = 60 * 1024 * 1024
DOWNLOAD_TIMEOUT_S = 120
MAX_REDIRECTS = 5
MAX_PAGES = {"annual_report": 350, "concall_transcript": 80}
# NSE files audio-recording intimations under the same name as transcripts; real calls run 30k+ chars.
MIN_TRANSCRIPT_CHARS = 5000
# search_document shows agents the first 1000 chars of a passage.
CHUNK_CHARS = 1000
CHUNK_OVERLAP = 150
ANNOUNCEMENT_DAYS = 90
MAX_ANNOUNCEMENTS = 40

MAX_ANNUAL_REPORTS = int(os.getenv("LIVE_DOCS_MAX_ANNUAL_REPORTS", "1"))
MAX_TRANSCRIPTS = int(os.getenv("LIVE_DOCS_MAX_TRANSCRIPTS", "2"))
CACHE_TTL_S = float(os.getenv("LIVE_DOCS_TTL_HOURS", "24")) * 3600
CACHE_DIR = os.getenv(
    "LIVE_DOCS_CACHE_DIR",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "live_corpus"),
)

DATA_UNAVAILABLE = "Data Unavailable for this specific fiscal period."

_SYMBOL_RE = re.compile(r"^[A-Z0-9&\-]{1,20}$")
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


class UnsafeUrlError(ValueError):
    pass


# ═══════════════════════════════════════════════════════════════════════════
# Data model
# ═══════════════════════════════════════════════════════════════════════════

@dataclass
class LiveChunk:
    chunk_id: str
    text: str
    label: str
    doc_type: str
    url: str
    page: Optional[int]
    fiscal_period: str = ""
    fiscal_year: str = ""
    date: str = ""


@dataclass
class LiveDocument:
    label: str
    doc_type: str
    url: str
    fiscal_period: str
    date: str = ""
    status: str = "discovered"
    pages: int = 0
    chunks: int = 0
    error: str = ""


@dataclass
class LiveCorpus:
    ticker: str
    company_name: str = ""
    built_at: float = 0.0
    documents: list[LiveDocument] = field(default_factory=list)
    chunks: list[LiveChunk] = field(default_factory=list)
    error: str = ""

    def __post_init__(self):
        self.reindex()

    def reindex(self) -> None:
        self._index: Optional[_BM25] = None
        self._by_id = {c.chunk_id: c for c in self.chunks}

    def to_dict(self) -> dict:
        return {
            "ticker": self.ticker,
            "company_name": self.company_name,
            "built_at": self.built_at,
            "documents": [asdict(d) for d in self.documents],
            "chunks": [asdict(c) for c in self.chunks],
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "LiveCorpus":
        return cls(
            ticker=data["ticker"],
            company_name=data.get("company_name", ""),
            built_at=data.get("built_at", 0.0),
            documents=[LiveDocument(**d) for d in data.get("documents", [])],
            chunks=[LiveChunk(**c) for c in data.get("chunks", [])],
            error=data.get("error", ""),
        )

    @property
    def ready_documents(self) -> list[LiveDocument]:
        return [d for d in self.documents if d.status == "ready"]

    def get_chunk(self, chunk_id: str) -> Optional[LiveChunk]:
        return self._by_id.get(chunk_id)

    def page_text(self, chunk_id: str) -> Optional[str]:
        """All windows of the cited chunk's page, so a quote from an adjacent window on that page still verifies."""
        chunk = self.get_chunk(chunk_id)
        if chunk is None or chunk.page is None:
            return chunk.text if chunk else None
        return "\n".join(c.text for c in self.chunks if c.url == chunk.url and c.page == chunk.page)

    def search(
        self,
        query: str,
        top_k: int = 5,
        target_fiscal_period: str | list[str] | None = None,
        target_fiscal_year: str | list[str] | None = None,
        min_year: Optional[int] = None,
        doc_types: Optional[list[str]] = None,
    ) -> list[dict]:
        """BM25 over the corpus, shaped like rag_engine.query results.

        Temporal filters are applied before ranking and never silently dropped:
        an empty filtered set yields the same synthetic 'Data Unavailable' hit
        the vector store returns.
        """
        if self._index is None:
            self._index = _BM25([f"{c.label}\n{c.text}" for c in self.chunks])
        periods = {target_fiscal_period} if isinstance(target_fiscal_period, str) else set(target_fiscal_period or ())
        years = {target_fiscal_year} if isinstance(target_fiscal_year, str) else set(target_fiscal_year or ())

        def allowed(c: LiveChunk) -> bool:
            if doc_types and c.doc_type not in doc_types:
                return False
            if periods:
                return bool(periods & {c.fiscal_period, c.fiscal_year})
            if years:
                return c.fiscal_year in years
            if min_year:
                return not c.fiscal_year or 2000 + int(c.fiscal_year[2:]) >= min_year
            return True

        candidates = [i for i, c in enumerate(self.chunks) if allowed(c)]
        scored = self._index.score(query, candidates)
        hits = [(s, i) for i, s in scored if s > 0][:top_k]
        if not hits:
            return [{"text": DATA_UNAVAILABLE, "metadata": {}, "chunk_id": None, "relevance": 0.0}]
        best = hits[0][0]
        return [
            {
                "text": self.chunks[i].text,
                "metadata": {
                    "filename": self.chunks[i].label,
                    "doc_type": self.chunks[i].doc_type,
                    "page": self.chunks[i].page,
                    "section": self.chunks[i].doc_type,
                    "fiscal_period": self.chunks[i].fiscal_period,
                    "fiscal_year": self.chunks[i].fiscal_year,
                    "url": self.chunks[i].url,
                    "source_mode": "live_fetch",
                },
                "chunk_id": self.chunks[i].chunk_id,
                "relevance": round(s / best, 3),
            }
            for s, i in hits
        ]

    def announcements(self, query: str = "", limit: int = 10) -> list[dict]:
        items = [c for c in self.chunks if c.doc_type == "announcement"]
        if query:
            ranked = {r["chunk_id"] for r in self.search(query, top_k=limit, doc_types=["announcement"])}
            items = [c for c in items if c.chunk_id in ranked]
        items.sort(key=lambda c: c.date, reverse=True)
        return [
            {"date": c.date, "subject": c.label, "text": c.text[:600], "url": c.url, "chunk_id": c.chunk_id}
            for c in items[:limit]
        ]

    def source_note(self) -> str:
        docs = self.ready_documents
        if not docs:
            return "no filings could be fetched" + (f" ({self.error})" if self.error else "")
        n_ann = sum(1 for c in self.chunks if c.doc_type == "announcement")
        parts = [d.label for d in docs if d.doc_type != "announcement"]
        if n_ann:
            parts.append(f"{n_ann} NSE announcements (last {ANNOUNCEMENT_DAYS} days)")
        return ", ".join(parts)


# ═══════════════════════════════════════════════════════════════════════════
# Lexical retrieval
# ═══════════════════════════════════════════════════════════════════════════

_STOPWORDS = frozenset(
    "a an and are as at be by for from has have in is it its of on or that the this to was were what which "
    "with how did does do any about their they our we".split()
)
_TOKEN_RE = re.compile(r"[a-z0-9]+(?:\.[0-9]+)?")


def _stem(t: str) -> str:
    if len(t) > 4 and t.endswith("ies"):
        return t[:-3] + "y"
    if len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
        return t[:-1]
    return t


def _tokens(text: str) -> list[str]:
    return [_stem(t) for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS and len(t) > 1]


class _BM25:
    def __init__(self, docs: list[str], k1: float = 1.5, b: float = 0.75):
        self.k1, self.b = k1, b
        self.tfs = [Counter(_tokens(d)) for d in docs]
        self.lens = [sum(tf.values()) for tf in self.tfs]
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 0.0
        df: Counter = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        n = len(docs)
        self.idf = {t: math.log(1 + (n - f + 0.5) / (f + 0.5)) for t, f in df.items()}

    def score(self, query: str, candidates: list[int]) -> list[tuple[int, float]]:
        terms = set(_tokens(query))
        out = []
        for i in candidates:
            tf, length = self.tfs[i], self.lens[i]
            s, matched = 0.0, 0
            for t in terms:
                f = tf.get(t)
                if f:
                    matched += 1
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * length / (self.avg or 1)))
            # Passages covering more of the query's distinct terms outrank single-term repeats.
            out.append((i, s * matched / len(terms) if terms else 0.0))
        out.sort(key=lambda x: -x[1])
        return out


# ═══════════════════════════════════════════════════════════════════════════
# Discovery (Screener #documents + NSE announcements)
# ═══════════════════════════════════════════════════════════════════════════

def valid_symbol(ticker: str) -> bool:
    return bool(_SYMBOL_RE.match((ticker or "").upper()))


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _absolute(href: Optional[str]) -> Optional[str]:
    if not href:
        return None
    url = urljoin(SCREENER_BASE, href)
    return url if urlparse(url).scheme in ("http", "https") else None


def quarter_discussed(call_date: _dt.date) -> tuple[str, str]:
    """The Indian fiscal quarter that most recently ended before a call date.

    A call in Oct 2026 discusses Jul-Sep 2026 → ('Q2_FY27', 'FY27').
    """
    ends = [e for e in (3, 6, 9, 12) if e < call_date.month]
    end_month, year = (ends[-1], call_date.year) if ends else (12, call_date.year - 1)
    fy = year if end_month == 3 else year + 1
    q = {6: 1, 9: 2, 12: 3, 3: 4}[end_month]
    return f"Q{q}_FY{fy % 100:02d}", f"FY{fy % 100:02d}"


def parse_screener_documents(html: str) -> dict:
    """Annual reports, concall transcripts and the company name from a Screener company page."""
    soup = BeautifulSoup(html, "html.parser")
    h1 = soup.find("h1")
    out = {"company_name": _clean(h1.get_text()) if h1 else "", "annual_reports": [], "transcripts": []}
    section = soup.find("section", id="documents")
    if not section:
        return out

    for a in section.select(".annual-reports li a"):
        url = _absolute(a.get("href"))
        title = re.sub(r"\s*from\s+\w+$", "", _clean(a.get_text()), flags=re.I)
        year = re.search(r"\b(19|20)\d{2}\b", title)
        if url and year:
            out["annual_reports"].append({"title": title, "url": url, "year": int(year.group(0))})

    for li in section.select(".concalls li"):
        label_el = li.select_one("div.nowrap") or li.find("div")
        m = re.search(r"\b([A-Za-z]{3})[a-z]*\s+(\d{4})\b", _clean(label_el.get_text()) if label_el else "")
        month = _MONTHS.get(m.group(1).lower()) if m else None
        if not month:
            continue
        for a in li.find_all("a"):
            url = _absolute(a.get("href"))
            if url and _clean(a.get_text()).lower() == "transcript":
                out["transcripts"].append({"url": url, "date": _dt.date(int(m.group(2)), month, 1).isoformat()})
    return out


def select_documents(ticker: str, parsed: dict) -> list[LiveDocument]:
    """Latest annual reports and one transcript per fiscal quarter (exchange-hosted copies preferred)."""
    docs: list[LiveDocument] = []
    for ar in sorted(parsed.get("annual_reports", []), key=lambda r: -r["year"])[:MAX_ANNUAL_REPORTS]:
        fy = f"FY{ar['year'] % 100:02d}"
        docs.append(LiveDocument(
            label=f"{ticker} Annual Report {fy}", doc_type="annual_report",
            url=ar["url"], fiscal_period=fy, date=f"{ar['year']}-03-31",
        ))

    def exchange_first(t: dict) -> tuple:
        host = (urlparse(t["url"]).hostname or "").lower()
        return (t["date"], any(host.endswith(s) for s in DOCUMENT_HOST_SUFFIXES))

    seen: set[str] = set()
    for t in sorted(parsed.get("transcripts", []), key=exchange_first, reverse=True):
        period, _ = quarter_discussed(_dt.date.fromisoformat(t["date"]))
        if period in seen:
            continue
        seen.add(period)
        docs.append(LiveDocument(
            label=f"{ticker} Concall Transcript {period.replace('_', ' ')}", doc_type="concall_transcript",
            url=t["url"], fiscal_period=period, date=t["date"],
        ))
        if len(seen) >= MAX_TRANSCRIPTS:
            break
    return docs


def fetch_screener_page(session: requests.Session, ticker: str) -> str:
    url = f"{SCREENER_BASE}/company/{ticker}/consolidated/"
    resp = session.get(url, headers=BROWSER_HEADERS, timeout=15)
    if resp.status_code == 404:
        resp = session.get(f"{SCREENER_BASE}/company/{ticker}/", headers=BROWSER_HEADERS, timeout=15)
    resp.raise_for_status()
    return resp.text


def fetch_nse_announcements(session: requests.Session, ticker: str, days: int = ANNOUNCEMENT_DAYS) -> list[dict]:
    """Recent corporate announcements from NSE's public JSON API (exchange summaries, no PDF download)."""
    today = _dt.date.today()
    params = {
        "index": "equities",
        "symbol": ticker,
        "from_date": (today - _dt.timedelta(days=days)).strftime("%d-%m-%Y"),
        "to_date": today.strftime("%d-%m-%Y"),
    }
    resp = session.get(
        f"{NSE_API_BASE}/corporate-announcements", params=params, timeout=15,
        headers={**BROWSER_HEADERS, "Accept": "application/json", "Referer": "https://www.nseindia.com/"},
    )
    resp.raise_for_status()
    rows = resp.json()
    if not isinstance(rows, list):
        raise ValueError("unexpected NSE announcements payload")
    out, seen = [], set()
    for r in rows:
        seq = str(r.get("seq_id") or "")
        if not seq or seq in seen:
            continue
        seen.add(seq)
        try:
            when = _dt.datetime.strptime(r.get("an_dt", ""), "%d-%b-%Y %H:%M:%S")
        except ValueError:
            continue
        text = "\n".join(_clean(str(r.get(k) or "")) for k in ("desc", "attchmntText", "voiceSummary") if r.get(k))
        out.append({
            "seq_id": seq,
            "date": when.date().isoformat(),
            "subject": _clean(str(r.get("desc") or "Announcement")),
            "text": text,
            "url": r.get("attchmntFile") if str(r.get("attchmntFile") or "").startswith("http") else "",
        })
    out.sort(key=lambda a: a["date"], reverse=True)
    return out[:MAX_ANNOUNCEMENTS]


# ═══════════════════════════════════════════════════════════════════════════
# Download + extraction
# ═══════════════════════════════════════════════════════════════════════════

def assert_safe_url(url: str) -> None:
    """SSRF guard: http(s) only, no IP literals, no local hostnames."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeUrlError(f"scheme not allowed: {url}")
    host = (parsed.hostname or "").lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise UnsafeUrlError(f"IP-literal host not allowed: {url}")
    if not host or "." not in host or host == "localhost" or host.endswith((".local", ".internal")):
        raise UnsafeUrlError(f"local host not allowed: {url}")


def host_allowed(url: str, allowed_hosts: set[str]) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == s or host.endswith("." + s) for s in (*DOCUMENT_HOST_SUFFIXES, *allowed_hosts))


def download_candidates(url: str) -> list[str]:
    """BSE's AnnPdfOpen.aspx sometimes fails; the same file sits at predictable archive paths."""
    parsed = urlparse(url)
    if not (parsed.hostname or "").endswith("bseindia.com") or not parsed.path.lower().endswith("/annpdfopen.aspx"):
        return [url]
    name = (parse_qs(parsed.query).get("Pname") or [""])[0]
    if not re.match(r"^[\w.-]+\.pdf$", name, re.I):
        return [url]
    return [url] + [f"https://www.bseindia.com/xml-data/corpfiling/{d}/{name}" for d in ("AttachLive", "AttachHis")]


def _get_allowlisted(session: requests.Session, url: str, allowed_hosts: set[str]) -> bytes:
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        assert_safe_url(current)
        if not host_allowed(current, allowed_hosts):
            raise UnsafeUrlError(f"host not in allowlist: {current}")
        referer = {"Referer": "https://www.bseindia.com/"} if "bseindia.com" in current else {}
        with session.get(current, headers={**BROWSER_HEADERS, **referer}, timeout=DOWNLOAD_TIMEOUT_S,
                         allow_redirects=False, stream=True) as resp:
            if 300 <= resp.status_code < 400 and resp.headers.get("location"):
                current = urljoin(current, resp.headers["location"])
                continue
            resp.raise_for_status()
            if int(resp.headers.get("content-length") or 0) > MAX_PDF_BYTES:
                raise ValueError("PDF too large")
            buf = bytearray()
            for block in resp.iter_content(1 << 16):
                buf.extend(block)
                if len(buf) > MAX_PDF_BYTES:
                    raise ValueError("PDF too large")
            return bytes(buf)
    raise ValueError(f"too many redirects for {url}")


def download_pdf(session: requests.Session, url: str, allowed_hosts: set[str]) -> bytes:
    first_error: Optional[Exception] = None
    for candidate in download_candidates(url):
        try:
            data = _get_allowlisted(session, candidate, allowed_hosts)
            if not data.startswith(b"%PDF-"):
                raise ValueError(f"not a PDF (starts with {data[:5]!r})")
            return data
        except UnsafeUrlError:
            raise
        except Exception as e:
            first_error = first_error or e
    raise first_error or ValueError(f"download failed: {url}")


def normalise_pdf_text(text: str) -> str:
    text = text.replace("\x00", "")
    text = re.sub(r"[ \t\f\v]+", " ", text)
    text = re.sub(r" *\n *", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def extract_pages(data: bytes, max_pages: int) -> list[tuple[int, str]]:
    import fitz  # PyMuPDF

    with fitz.open(stream=data, filetype="pdf") as pdf:
        return [(i + 1, normalise_pdf_text(pdf[i].get_text())) for i in range(min(pdf.page_count, max_pages))]


def looks_scanned(pages: list[tuple[int, str]]) -> bool:
    """Scanned PDFs extract to almost nothing; flag them instead of indexing empty pages."""
    return not pages or sum(len(t) for _, t in pages) / len(pages) < 200


def chunk_pages(pages: list[tuple[int, str]], size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[tuple[int, str]]:
    """Page-pinned windows so every citation resolves to one page."""
    out = []
    for page, text in pages:
        if len(text) < 80:
            continue
        start = 0
        while start < len(text):
            end = min(len(text), start + size)
            if end < len(text):
                cut = text.rfind("\n", start + size // 2, end)
                end = cut if cut > start else end
            out.append((page, text[start:end].strip()))
            if end >= len(text):
                break
            start = max(end - overlap, start + 1)
    return out


def _doc_key(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()[:10]


def _process_document(session: requests.Session, ticker: str, doc: LiveDocument, allowed_hosts: set[str]):
    try:
        data = download_pdf(session, doc.url, allowed_hosts)
        pages = extract_pages(data, MAX_PAGES.get(doc.doc_type, 200))
        doc.pages = len(pages)
        if looks_scanned(pages):
            doc.status, doc.error = "scanned", "scanned PDF (no text layer); skipped"
            return [], None
        if doc.doc_type == "concall_transcript" and sum(len(t) for _, t in pages) < MIN_TRANSCRIPT_CHARS:
            doc.status, doc.error = "failed", "too short to be a call transcript"
            return [], None
        fiscal_year = doc.fiscal_period.split("_")[-1]
        key = _doc_key(doc.url)
        chunks = [
            LiveChunk(
                chunk_id=f"live_{ticker}_{key}_p{page}_{i}", text=text, label=doc.label,
                doc_type=doc.doc_type, url=doc.url, page=page,
                fiscal_period=doc.fiscal_period, fiscal_year=fiscal_year, date=doc.date,
            )
            for i, (page, text) in enumerate(chunk_pages(pages))
        ]
        doc.status, doc.chunks = "ready", len(chunks)
        return chunks, data
    except Exception as e:
        doc.status, doc.error = "failed", str(e)[:300]
        logger.warning(f"[LiveFilings] {doc.label} failed: {e}")
        return [], None


def _announcement_chunks(ticker: str, announcements: list[dict]) -> list[LiveChunk]:
    out = []
    for a in announcements:
        if not a["text"]:
            continue
        fy_year = int(a["date"][:4]) + (1 if int(a["date"][5:7]) >= 4 else 0)
        out.append(LiveChunk(
            chunk_id=f"live_{ticker}_ann_{a['seq_id']}", text=a["text"],
            label=f"NSE announcement {a['date']}: {a['subject']}", doc_type="announcement",
            url=a["url"], page=None, fiscal_year=f"FY{fy_year % 100:02d}", date=a["date"],
        ))
    return out


def _voyage_configured() -> bool:
    key = os.getenv("VOYAGE_API_KEY", "").strip("\"' ")
    return bool(key) and key not in ("replace_me", "test-dummy")


def _auto_ingest(ticker: str, files: list[tuple[str, bytes]]) -> None:
    try:
        from rag_engine import ingest_documents
        stats = ingest_documents(ticker, files)
        logger.info(f"[LiveFilings] Auto-ingested {stats.get('total_chunks', 0)} chunks for {ticker}")
    except Exception as e:
        logger.warning(f"[LiveFilings] Auto-ingest failed for {ticker}: {e}")


def build_live_corpus(ticker: str, session: Optional[requests.Session] = None) -> LiveCorpus:
    """Discover, download and index the latest filings for a ticker. Fail-soft per source."""
    ticker = ticker.upper().strip()
    corpus = LiveCorpus(ticker=ticker, built_at=time.time())
    if not valid_symbol(ticker):
        corpus.error = f"invalid NSE symbol: {ticker!r}"
        return corpus
    session = session or requests.Session()
    errors = []

    docs: list[LiveDocument] = []
    try:
        parsed = parse_screener_documents(fetch_screener_page(session, ticker))
        corpus.company_name = parsed["company_name"]
        docs = select_documents(ticker, parsed)
    except Exception as e:
        errors.append(f"screener: {e}")
        logger.warning(f"[LiveFilings] Screener document discovery failed for {ticker}: {e}")

    try:
        announcements = fetch_nse_announcements(session, ticker)
    except Exception as e:
        announcements = []
        errors.append(f"nse: {e}")
        logger.warning(f"[LiveFilings] NSE announcements failed for {ticker}: {e}")

    allowed_hosts = {(urlparse(d.url).hostname or "").lower() for d in docs}
    with ThreadPoolExecutor(max_workers=3) as pool:
        results = list(pool.map(lambda d: _process_document(session, ticker, d, allowed_hosts), docs))

    for chunks, _ in results:
        corpus.chunks.extend(chunks)
    ann_chunks = _announcement_chunks(ticker, announcements)
    corpus.chunks.extend(ann_chunks)
    corpus.documents = docs
    if ann_chunks:
        corpus.documents.append(LiveDocument(
            label=f"NSE corporate announcements (last {ANNOUNCEMENT_DAYS} days)", doc_type="announcement",
            url=f"https://www.nseindia.com/get-quotes/equity?symbol={ticker}", fiscal_period="",
            status="ready", chunks=len(ann_chunks),
        ))
    corpus.error = "; ".join(errors)
    corpus.reindex()

    if os.getenv("LIVE_DOCS_AUTO_INGEST", "").lower() in ("1", "true", "yes") and _voyage_configured():
        files = [
            (f"{ticker}_{d.fiscal_period}_{d.doc_type}.pdf", data)
            for d, (_, data) in zip(docs, results) if data
        ]
        if files:
            threading.Thread(target=_auto_ingest, args=(ticker, files), daemon=True).start()

    logger.info(
        f"[LiveFilings] {ticker}: {len(corpus.chunks)} chunks from "
        f"{len(corpus.ready_documents)}/{len(corpus.documents)} sources in {time.time() - corpus.built_at:.1f}s"
    )
    return corpus


# ═══════════════════════════════════════════════════════════════════════════
# Cache
# ═══════════════════════════════════════════════════════════════════════════

_memory: dict[str, LiveCorpus] = {}
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _cache_path(ticker: str) -> str:
    return os.path.join(CACHE_DIR, f"{ticker}.json")


def _fresh(corpus: Optional[LiveCorpus]) -> bool:
    return corpus is not None and time.time() - corpus.built_at < CACHE_TTL_S


def _load_disk(ticker: str) -> Optional[LiveCorpus]:
    try:
        with open(_cache_path(ticker), encoding="utf-8") as f:
            return LiveCorpus.from_dict(json.load(f))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _save_disk(corpus: LiveCorpus) -> None:
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = _cache_path(corpus.ticker) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(corpus.to_dict(), f, ensure_ascii=False)
        os.replace(tmp, _cache_path(corpus.ticker))
    except OSError as e:
        logger.warning(f"[LiveFilings] could not cache corpus for {corpus.ticker}: {e}")


def get_live_corpus(ticker: str, refresh: bool = False) -> LiveCorpus:
    """Cached corpus for a ticker (memory → disk → build). One build per ticker at a time."""
    ticker = ticker.upper().strip()
    with _locks_guard:
        lock = _locks.setdefault(ticker, threading.Lock())
    with lock:
        if not refresh:
            corpus = _memory.get(ticker)
            if not _fresh(corpus):
                corpus = _load_disk(ticker)
            if _fresh(corpus) and corpus.chunks:
                _memory[ticker] = corpus
                return corpus
        corpus = build_live_corpus(ticker)
        _memory[ticker] = corpus
        if corpus.chunks:
            _save_disk(corpus)
        return corpus


def peek_live_corpus(ticker: str) -> Optional[LiveCorpus]:
    """The corpus already loaded in this process, if any. Never touches the network."""
    return _memory.get((ticker or "").upper().strip())


def active_live_corpus(ticker: str) -> Optional[LiveCorpus]:
    """The loaded live corpus, but only while the vector store has nothing for the ticker."""
    corpus = peek_live_corpus(ticker)
    if corpus is None or not corpus.chunks:
        return None
    try:
        from rag_engine import get_collection
        if get_collection(ticker).count() > 0:
            return None
    except Exception:
        pass
    return corpus
