"""
core/grounding.py — Deterministic post-answer grounding checks.

Adapted from FINN's citation validator (github.com/Sudarshan50/enam-assignment,
packages/ai/src/citations): a cited quote must appear verbatim in the cited
passage, and every figure in an answer must appear in something a tool
returned this turn (within 1%, after Indian unit scaling). Nothing here calls
an LLM; failures are surfaced to the reader, never silently dropped.
"""

import json
import re
from dataclasses import dataclass
from typing import Callable, Iterable, Optional

MIN_QUOTE_CHARS = 12
MIN_FRAGMENT_CHARS = 12
MIN_FRAGMENT_WORDS = 3
MAX_ELISION = 300
TOLERANCE = 0.01


def normalise_for_match(text: str) -> str:
    """Case, whitespace, quote-character and dash insensitive form for substring checks."""
    import unicodedata

    text = unicodedata.normalize("NFKC", text or "").lower().replace("\u00ad", "")
    text = re.sub(r"[\u2018\u2019\u201a\u201b\u2032`\u00b4]", "'", text)
    text = re.sub(r"[\u201c\u201d\u201e\u201f\u2033]", '"', text)
    text = re.sub(r"[\u2010\u2011\u2012\u2013\u2014\u2212]", "-", text)
    return re.sub(r"\s+", " ", text).strip()


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text)


def _fragments(quote: str) -> list[str]:
    parts = re.split(r"\s*(?:\.\.\.|\u2026)\s*", normalise_for_match(quote))
    parts = [p.strip().strip("\"'").strip() for p in parts]
    return [p for p in parts if re.search(r"\w", p)]


def quote_in_text(quote: str, text: str) -> bool:
    """True when the quote occurs in the text; '...'-joined fragments must be substantial, in order and close."""
    frags = _fragments(quote)
    if not frags or len(_squash(" ".join(frags))) < MIN_QUOTE_CHARS:
        return False
    if len(frags) > 1 and any(len(_squash(f)) < MIN_FRAGMENT_CHARS and len(f.split()) < MIN_FRAGMENT_WORDS for f in frags):
        return False
    hay = _squash(normalise_for_match(text))
    needles = [_squash(f) for f in frags]

    def find(i: int, start: int, limit: float) -> bool:
        if i == len(needles):
            return True
        at = hay.find(needles[i], start)
        while at != -1 and at <= limit:
            end = at + len(needles[i])
            if find(i + 1, end, end + MAX_ELISION):
                return True
            at = hay.find(needles[i], at + 1)
        return False

    return find(0, 0, float("inf"))


# ═══════════════════════════════════════════════════════════════════════════
# Numbers
# ═══════════════════════════════════════════════════════════════════════════

_MONEY_SCALE = [
    (re.compile(r"^lakh\s*(crores?|cr\.?)$", re.I), 1e12),
    (re.compile(r"^(crores?|cr\.?|crs\.?)$", re.I), 1e7),
    (re.compile(r"^(lakhs?|lacs?)$", re.I), 1e5),
    (re.compile(r"^(bn|billion)$", re.I), 1e9),
    (re.compile(r"^(mn|million)$", re.I), 1e6),
    (re.compile(r"^thousands?$", re.I), 1e3),
]

_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9.,_])(?:(₹|rs\.?|inr|usd|\$)\s*)?"
    r"(\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?)(?:\s*-\s*(?=basis)|\s*)"
    r"(lakh\s*crores?|lakh\s*cr\.?|crores?|crs?\.?|lakhs?|lacs?|bn|billion|mn|million|thousands?|%|per\s?cent|percent|bps|basis[\s-]+points?|x|times)?"
    r"(?![A-Za-z0-9_])",
    re.I,
)
_CITATION_RE = re.compile(r"\[[^\]\n]{0,200}\]|`[^`\n]{0,120}`")


@dataclass
class Number:
    raw: str
    value: float
    decimals: int
    dimension: str          # money | pct | multiple | plain
    rupees: Optional[float]  # money with a written scale, in absolute units
    bps: Optional[float] = None  # as written, when the unit was basis points


def extract_numbers(text: str) -> list[Number]:
    """Numbers in prose or tables, skipping fiscal labels (FY26, Q2) and ordinals (1st)."""
    out = []
    for m in _NUMBER_RE.finditer(text or ""):
        digits = m.group(2)
        try:
            value = float(digits.replace(",", ""))
        except ValueError:
            continue
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        unit = (m.group(3) or "").strip().lower()
        dimension, rupees, bps = "plain", None, None
        if unit in ("%", "percent") or re.match(r"^per\s?cent$", unit):
            dimension = "pct"
        elif unit in ("bps",) or unit.startswith("basis"):
            dimension, bps, value, decimals = "pct", value, value / 100, decimals + 2
        elif unit in ("x", "times"):
            dimension = "multiple"
        else:
            for rx, scale in _MONEY_SCALE:
                if unit and rx.match(unit):
                    dimension, rupees = "money", value * scale
                    break
            else:
                if m.group(1):
                    dimension = "money"
        out.append(Number(m.group(0).strip(), value, decimals, dimension, rupees, bps))
    return out


def is_exempt(n: Number) -> bool:
    """Calendar years, list markers and small counts need no grounding."""
    if n.dimension != "plain" or n.decimals:
        return False
    return n.value < 32 or (1990 <= n.value <= 2100 and "," not in n.raw)


def _close(a: float, b: float, tol: float = TOLERANCE) -> bool:
    a, b = abs(a), abs(b)
    if a == b:
        return True
    scale = max(a, b)
    return scale > 0 and abs(a - b) / scale <= tol


def _rounds_to(source: float, claimed: float, decimals: int) -> bool:
    return round(abs(source), decimals) == abs(claimed)


def number_supported(claimed: Number, sources: Iterable[Number]) -> bool:
    """Same dimension (an amount never supports a percentage), equal within 1% or rounding to the claimed
    precision. Scaled rupee amounts also match bare figures in ₹ crore tables (₹2.55 lakh crore ≈ 2,55,324)."""
    targets = [claimed.value]
    if claimed.rupees is not None:
        targets.append(claimed.rupees / 1e7)
    for s in sources:
        if claimed.bps is not None and s.bps is not None and _close(claimed.bps, s.bps):
            return True
        if claimed.dimension != "plain" and s.dimension not in (claimed.dimension, "plain"):
            continue
        if claimed.rupees is not None and s.rupees is not None:
            if _close(claimed.rupees, s.rupees):
                return True
            continue
        for t in targets:
            if _close(t, s.value) or (claimed.decimals < s.decimals and t == claimed.value and _rounds_to(s.value, t, claimed.decimals)):
                return True
    return False


def _plain_texts(text: str) -> list[str]:
    """Tool results are JSON; decode them so escapes like '\\n79.00' don't glue letters onto numbers."""
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return [text]
    out: list[str] = []

    def walk(v):
        if isinstance(v, dict):
            for k, x in v.items():
                out.append(str(k))
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif v is not None and not isinstance(v, bool):
            out.append(str(v))

    walk(parsed)
    return out


# Indian annual-report PDFs often extract the ₹ glyph as 'H' or '`' ("H79.00 per share").
_RUPEE_GLYPH_RE = re.compile(r"(?<![A-Za-z0-9])[H`](?=\d)")


def unsupported_numbers(answer: str, evidence: Iterable[str]) -> tuple[list[str], int]:
    """Figures in the answer that no evidence text supports. Returns (unsupported raw strings, figures checked)."""
    pool = [
        n for text in evidence for part in _plain_texts(text)
        for n in extract_numbers(_RUPEE_GLYPH_RE.sub("₹", part))
    ]
    claimed = [n for n in extract_numbers(_CITATION_RE.sub(" ", answer or "")) if not is_exempt(n)]
    missing, seen = [], set()
    for n in claimed:
        if not number_supported(n, pool) and n.raw not in seen:
            seen.add(n.raw)
            missing.append(n.raw)
    return missing, len(claimed)


def verify_citations(citations: list, chunk_text: Callable[[str], Optional[str]]) -> list[dict]:
    """Annotate each citation with verified=True/False when its quote can be checked against the cited chunk."""
    out = []
    for c in citations or []:
        if not isinstance(c, dict):
            continue
        c = dict(c)
        text = chunk_text(c.get("chunk_id") or "")
        quote = (c.get("quote") or "").strip()
        if text is None:
            c["verified"] = False if c.get("chunk_id") else None
        elif quote:
            c["verified"] = quote_in_text(quote, text)
        else:
            c["verified"] = None
        out.append(c)
    return out
