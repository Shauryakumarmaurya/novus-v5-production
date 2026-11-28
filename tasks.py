
from utils.logger import get_logger
logger = get_logger(__name__)
# tasks.py — Novus FinLLM Multi-Agent Pipeline
"""
Restructured background task pipeline using the V3 MAS architecture.
"""

import json
import time
import hashlib
import asyncio
from rq import get_current_job

# --- Persistent Event Loop for RQ Workers ---
# Prevents macOS fork() + CoreFoundation crashes by reusing the loop footprint
_runner = asyncio.Runner()

from agents.extraction import run_extraction_pipeline
from rag_engine import ingest_documents, get_collection_stats
from structured_data_fetcher import get_structured_data_fetcher
from cio_orchestrator import analyze, OrchestratorState


from utils.formatters import format_dict_as_markdown

# Canonical display order for agents. The orchestrator inserts trails in
# asyncio completion order (non-deterministic across runs), which would
# otherwise reshuffle the radar chart axes and agent cards on every run.
AGENT_ORDER = [
    "forensic_quant",
    "forensic_investigator",
    "narrative_decoder",
    "moat_architect",
    "capital_allocator",
    "management_quality",
    "critic_agent",
    "pm_synthesis",
]


def _ordered_trails(agent_trails: dict) -> list[tuple[str, object]]:
    """Yield (name, trail) pairs in canonical order; unknown agents last."""
    rank = {name: i for i, name in enumerate(AGENT_ORDER)}
    return sorted(agent_trails.items(), key=lambda kv: rank.get(kv[0], len(AGENT_ORDER)))


def build_ui_payloads(st: OrchestratorState) -> tuple[dict, dict, dict | None, dict | None, dict]:
    """Single source of truth for UI payload construction from OrchestratorState (V3)."""
    a_outs = {}
    for name, trail in _ordered_trails(st.agent_trails):
        if trail.findings:
            md_lines = format_dict_as_markdown(trail.findings, indent=0)
            a_outs[name] = "\n".join(md_lines)
        elif trail.data_gaps:
            a_outs[name] = f"**Data Gaps:**\n" + "\n".join(f"- {g}" for g in trail.data_gaps)
        else:
            a_outs[name] = "> **ERROR:** Agent failed to produce valid findings. The LLM may have failed to format its response as JSON."

    kill_reasons = []
    warnings = []
    passed = True

    fi = st.agent_trails.get("forensic_investigator")
    if fi and fi.findings and isinstance(fi.findings, dict):
        fo = fi.findings
        for field in ["related_party_flags", "auditor_flags", "contingent_liabilities"]:
            for issue in fo.get(field, []):
                desc = issue.get("description", "") if isinstance(issue, dict) else str(issue)
                sev = issue.get("severity", "") if isinstance(issue, dict) else ""

                if str(sev).upper() in ("HIGH", "CRITICAL"):
                    passed = False
                    kill_reasons.append(f"{field.upper()}: {desc}")
                else:
                    warnings.append(f"{field.upper()}: {desc}")

    t_res = {"passed": passed, "kill_reasons": kill_reasons, "warnings": warnings}

    f_score = None
    fsa = st.agent_trails.get("forensic_quant")
    if fsa and fsa.findings:
        f_score = fsa.findings

    # ── Compute Real NLP Evasion Score ──
    evasion_data = _compute_evasion_score(st)

    # ── Agent Trails Summary for Charts (canonical order → stable radar) ──
    agent_trails_summary = {}
    for name, trail in _ordered_trails(st.agent_trails):
        agent_trails_summary[name] = {
            "confidence": trail.confidence,
            "confidence_reasons": trail.confidence_reasons or [],
            "findings": trail.findings if trail.findings else None,
            "execution_time_s": trail.execution_time_s,
        }

    return a_outs, t_res, f_score, evasion_data, agent_trails_summary


def build_verdict_payload(st: OrchestratorState) -> dict:
    """Top-level verdict block for the UI: action, story, +/- buckets, price history."""
    pm = st.agent_trails.get("pm_synthesis")
    findings = pm.findings if (pm and isinstance(pm.findings, dict)) else {}

    price_history = None
    price_story = getattr(st, "price_story", None)
    if isinstance(price_story, dict):
        # Everything except the dossier prose (PM-mandate-only)
        price_history = {k: v for k, v in price_story.items() if k != "dossier"}

    return {
        "recommendation": findings.get("recommendation"),
        "recommendation_rationale": findings.get("recommendation_rationale"),
        "stock_story": findings.get("stock_story"),
        "positives": findings.get("bull_case") or [],
        "negatives": findings.get("bear_case") or [],
        "price_history": price_history,
    }


def _persist_report_cache(ticker: str, st: OrchestratorState, payload: dict) -> None:
    """Upsert the completed report into the persistent cache (fail-soft).

    Both task paths store under mode='rag': the cache is keyed by the analysis
    output (what /analyze_rag serves), not the input channel — a PDF-upload run
    simply refreshes the canonical report for that ticker + fiscal period.

    Also persists run artifacts that accumulate across quarters:
      - guidance_track: management promise-vs-delivery from narrative_decoder
      - thesis_ledger: the verdict + price at publication, scored later
    """
    from core.memory import get_memory
    fiscal_period = getattr(st, "fiscal_period", "") or "UNKNOWN"

    try:
        get_memory().store_report(ticker, fiscal_period, "rag", payload)
    except Exception as e:
        logger.warning(f"[Cache] Failed to persist report for {ticker}: {e}")

    # ── Guidance track record (sentiment-discounting memory) ──
    try:
        nd_trail = (st.agent_trails or {}).get("narrative_decoder")
        nd_findings = getattr(nd_trail, "findings", None) or {}
        tracker = nd_findings.get("guidance_tracker")
        if isinstance(tracker, list) and tracker:
            get_memory().store_guidance_records(ticker, fiscal_period, tracker)
            logger.info(f"[Memory] Stored {len(tracker)} guidance records for {ticker} {fiscal_period}.")
    except Exception as e:
        logger.warning(f"[Memory] Failed to persist guidance records for {ticker}: {e}")

    # ── Thesis ledger (verdict outcome tracking) ──
    try:
        pm_trail = (st.agent_trails or {}).get("pm_synthesis")
        pm_findings = getattr(pm_trail, "findings", None) or {}
        recommendation = pm_findings.get("recommendation")
        story = pm_findings.get("stock_story") or {}
        continuation = story.get("continuation_verdict") if isinstance(story, dict) else None
        price = (getattr(st, "price_story", None) or {}).get("current_price")
        if recommendation:
            get_memory().record_thesis(
                ticker, fiscal_period, "rag",
                recommendation=str(recommendation),
                continuation_verdict=str(continuation or ""),
                price_at_publication=price,
            )
    except Exception as e:
        logger.warning(f"[Memory] Failed to record thesis for {ticker}: {e}")


def _compute_evasion_score(st: OrchestratorState) -> dict | None:
    """
    Compute a real 0-100 evasion score from the Narrative Decoder's structured findings.
    
    Scoring methodology:
      - Guidance misses with LOW credibility:   +15 each (max 45)
      - Tone shifts marked HIGH significance:   +10 each (max 30)
      - Analyst dodges (any):                   +8 each  (max 24)
      - Key phrases flagged:                    +3 each  (max 15)
      - Base score starts at 10 (benefit of doubt)
    
    Returns: { "score": int, "breakdown": {...}, "verdict": str }
    """
    nd = st.agent_trails.get("narrative_decoder")
    if not nd or not nd.findings or not isinstance(nd.findings, dict):
        return None

    findings = nd.findings
    score = 10  # base: benefit of the doubt
    breakdown = {
        "guidance_misses": 0,
        "tone_shifts": 0,
        "analyst_dodges": 0,
        "flagged_phrases": 0,
    }

    # 1. Guidance tracker — credibility misses
    for item in findings.get("guidance_tracker", []):
        cred = ""
        if isinstance(item, dict):
            cred = str(item.get("credibility", "")).upper()
        if "LOW" in cred:
            score += 15
            breakdown["guidance_misses"] += 1
        elif "MEDIUM" in cred:
            score += 7
            breakdown["guidance_misses"] += 1

    # 2. Tone shifts — significance
    for item in findings.get("tone_shifts", []):
        sig = ""
        if isinstance(item, dict):
            sig = str(item.get("significance", "")).upper()
        if "HIGH" in sig:
            score += 10
            breakdown["tone_shifts"] += 1
        elif "MEDIUM" in sig:
            score += 5
            breakdown["tone_shifts"] += 1

    # 3. Analyst dodges
    for item in findings.get("analyst_dodges", []):
        score += 8
        breakdown["analyst_dodges"] += 1

    # 4. Key phrases flagged
    for item in findings.get("key_phrases_flagged", []):
        score += 3
        breakdown["flagged_phrases"] += 1

    # Clamp to 0-100
    score = max(0, min(100, score))

    # Verdict
    if score >= 75:
        verdict = "HIGH EVASION — Management is likely deflecting on critical issues"
    elif score >= 45:
        verdict = "MODERATE EVASION — Some hedging detected, selective transparency"
    elif score >= 25:
        verdict = "LOW EVASION — Minor hedging, mostly transparent communication"
    else:
        verdict = "TRANSPARENT — Management communication appears forthcoming"

    return {"score": score, "breakdown": breakdown, "verdict": verdict}


PROGRESS_STAGES = [
    "extract_pdfs",
    "ingest_rag",
    "fetch_financials",
    "lead_analyst_planning",
    "investigation",
    "reflection",
    "conflict_check",
    "synthesis",
    "assemble",
    "complete"
]


def _update_progress(stage: str, extra: dict | None = None):
    job = get_current_job()
    if not job:
        return
    job.meta['stage'] = stage
    if 'stages' not in job.meta:
        job.meta['stages'] = PROGRESS_STAGES
    if extra:
        job.meta.update(extra)
    job.save_meta()


def generate_financial_report_from_rag(ticker):
    """
    RAG-Only Mode: Full Novus analysis using ONLY:
      1. Stored documents in ChromaDB (previously ingested)
      2. Screener.in financial data (auto-fetched)

    No PDF upload needed — everything comes from the vector store.
    """
    try:
        from rag_engine import query as rag_query

        # ═══════════════════════════════════════════════════════════════
        # CHECK RAG STORE
        # ═══════════════════════════════════════════════════════════════
        _update_progress('ingest_rag')
        stats = get_collection_stats(ticker)
        live = None
        if stats['total_chunks'] == 0:
            # No ingested documents → fetch the latest filings on demand
            # (Screener-linked BSE/NSE PDFs + NSE announcements).
            from live_filings import get_live_corpus
            live = get_live_corpus(ticker)
            if not live.chunks:
                raise ValueError(
                    f"No documents found for ticker {ticker} in RAG store, and live filings "
                    f"could not be fetched ({live.error or 'none listed on Screener/NSE'}). "
                    f"Please ingest documents via /ingest_local."
                )
            logger.info(f"[RAG-Only] No ingested chunks for {ticker}; using {len(live.chunks)} live filing chunks: {live.source_note()}")
        else:
            logger.info(f"[RAG-Only] Found {stats['total_chunks']} chunks for {ticker}")

        # ═══════════════════════════════════════════════════════════════
        # FETCH FINANCIAL DATA (first — needed to infer the active fiscal
        # period so the transcript build stays on the same fiscal clock)
        # ═══════════════════════════════════════════════════════════════
        _update_progress('fetch_financials')
        fetcher = get_structured_data_fetcher()
        structured_data = fetcher.fetch(ticker)
        financial_tables = structured_data.get("tables", {})

        # Fail loudly rather than produce (and cache) a data-starved report:
        # without tables the fiscal period falls back to a calendar guess and
        # every quant agent runs blind.
        if not financial_tables:
            raise ValueError(
                f"Structured financial data unavailable for {ticker} — live Screener "
                f"fetch failed and no last-known-good snapshot exists "
                f"({structured_data.get('error', 'unknown error')}). "
                "Refusing to run a data-starved analysis; retry once connectivity is restored."
            )
        if structured_data.get("from_snapshot"):
            logger.warning(
                f"[RAG-Only] {ticker}: using Screener snapshot from "
                f"{structured_data.get('snapshot_at')} — live fetch failed."
            )

        from cio_orchestrator import _infer_fiscal_period
        from core.tools import fiscal_year_window
        inferred_period = _infer_fiscal_period(financial_tables or {})
        fiscal_window = fiscal_year_window(inferred_period)
        logger.info(f"[RAG-Only] Inferred fiscal period {inferred_period} | retrieval window {fiscal_window}")

        # ═══════════════════════════════════════════════════════════════
        # BUILD SYNTHETIC TRANSCRIPT FROM RAG STORE
        # ═══════════════════════════════════════════════════════════════
        _update_progress('extract_pdfs')
        logger.info("[RAG-Only] Building synthetic transcript from stored documents...")

        key_queries = [
            "company overview business model revenue segments",
            "financial performance revenue profit growth",
            "management guidance outlook strategy",
            "risks challenges headwinds concerns",
            "competitive advantage moat market position",
            "quarterly results recent performance",
            "capital allocation dividends buyback capex",
            "industry trends market opportunity",
        ]

        def _build_transcript(target_years):
            parts, seen = [], set()
            for q in key_queries:
                if live is not None:
                    results = live.search(q, top_k=5, target_fiscal_year=target_years)
                else:
                    results = rag_query(ticker, q, top_k=5, target_fiscal_year=target_years)
                for r in results:
                    if not r.get('chunk_id'):
                        continue  # synthetic "Data Unavailable" hit — skip
                    chunk_hash = hashlib.md5(r['text'].encode()).hexdigest()
                    if chunk_hash not in seen:
                        seen.add(chunk_hash)
                        meta = r.get('metadata', {})
                        parts.append(
                            f"[Source: {meta.get('filename', '?')} | {meta.get('doc_type', '?')}]\n"
                            f"{r['text']}"
                        )
            return parts

        transcript_parts = _build_transcript(fiscal_window)
        if not transcript_parts and fiscal_window:
            # Explicit, logged widening — chunks ingested before the fiscal
            # metadata refactor may lack fiscal_year tags entirely.
            logger.warning(
                f"[RAG-Only] No chunks matched fiscal window {fiscal_window} for {ticker}. "
                "Rebuilding transcript WITHOUT the temporal window (legacy chunks?)."
            )
            transcript_parts = _build_transcript(None)

        combined_text = "\n\n---\n\n".join(transcript_parts)
        logger.info(f"[RAG-Only] Built transcript: {len(combined_text)} chars from {len(transcript_parts)} chunks")

        if not combined_text:
            raise ValueError("Could not build transcript from RAG store — documents may be empty.")

        # ── Deterministic risk sweeps (regex, pre-LLM) ──
        # High-risk disclosures (RPT, contingent liabilities, audit red flags,
        # pledges) are swept with hard patterns so they can't be missed by
        # embedding distance. Signals activate conditional prompt modules.
        from agents.extraction import build_extraction_signals
        extraction_signals = build_extraction_signals(combined_text)
        if extraction_signals.get("_counts"):
            logger.info(f"[RAG-Only] Risk sweep: {extraction_signals['_counts']}")

        # ═══════════════════════════════════════════════════════════════
        # V3 ORCHESTRATION
        # ═══════════════════════════════════════════════════════════════
        def progress_cb(stage, active, completed, **kwargs):
            extra = {
                "active_agents": active,
                "completed_agents": completed
            }
            if "agent_outputs" in kwargs:
                extra["agent_outputs"] = kwargs["agent_outputs"]
            _update_progress(stage, extra)

        user_query = f"Analyze {ticker} focusing on forensics, competitive moat, narrative shifts, and capital allocation."
        
        # Auto-detected sector from Screener.in (e.g., "Fast Moving Consumer Goods")
        detected_sector = structured_data.get("sector", "General")
        logger.info(f"[Pipeline] Starting V3 Orchestrator for {ticker} | Sector: {detected_sector}")
        state = _runner.run(analyze(
            ticker=ticker,
            document_text=combined_text,
            financial_tables=financial_tables,
            sector=detected_sector,
            extraction_signals=extraction_signals,
            query=user_query,
            progress_callback=progress_cb
        ))

        # ═══════════════════════════════════════════════════════════════
        # ASSEMBLE FINAL REPORT
        # ═══════════════════════════════════════════════════════════════
        _update_progress('assemble')
        logger.info("[Pipeline] Assembling final Novus report...")

        if live is not None and state.final_report:
            state.final_report = (
                f"> **Live filings mode:** {ticker} has no documents in the Novus vector store. "
                f"This report is grounded in Screener.in financial tables and filings fetched on demand "
                f"({live.source_note()}). Ingest documents for full-depth analysis.\n\n"
                + state.final_report
            )

        agent_outputs, triage_result, forensic_scorecard, evasion_data, agent_trails_summary = build_ui_payloads(state)
        verdict_payload = build_verdict_payload(state)

        _update_progress('assemble', {
            "final_report": state.final_report,
            "agent_outputs": agent_outputs,
            "triage_result": triage_result,
            "forensic_scorecard": forensic_scorecard,
            "evasion_data": evasion_data,
            "agent_trails": agent_trails_summary,
            **verdict_payload,
            "active_agents": [],
            "completed_agents": ["planning", "forensic_quant", "forensic_investigator", "narrative_decoder", "moat_architect", "capital_allocator", "management_quality", "synthesis"]
        })

        report_data = {
            "final_report": state.final_report,
            "agent_outputs": agent_outputs,
            "triage_result": triage_result,
            "forensic_scorecard": forensic_scorecard,
            "evasion_data": evasion_data,
            "agent_trails": agent_trails_summary,
            **verdict_payload,
            "fiscal_period": getattr(state, "fiscal_period", None),
            "signal_payload": state.signal_payload.model_dump() if getattr(state, "signal_payload", None) else None,
            "data_ingestion_completeness": getattr(state, "data_ingestion_completeness", 1.0),
            "source_mode": "live_filings" if live is not None else "rag",
            "live_sources": [
                {"label": d.label, "doc_type": d.doc_type, "url": d.url, "status": d.status}
                for d in live.documents
            ] if live is not None else None,
            "status": "completed"
        }
        _persist_report_cache(ticker, state, report_data)
        return report_data

    except Exception as e:
        _update_progress('failed', {"error": str(e)})
        raise


def generate_financial_report(ticker, files_data):
    """
    Background task: Full Novus FinLLM Multi-Agent Report Generation.
    """
    try:
        # ═══════════════════════════════════════════════════════════════
        # AGENT 2: EXTRACTION PIPELINE (runs first — needs PDFs)
        # ═══════════════════════════════════════════════════════════════
        _update_progress('extract_pdfs')
        logger.info(f"[Agent 2: Extraction] Processing PDFs...")

        extraction_result = run_extraction_pipeline(ticker, files_data)
        combined_text = extraction_result.raw_text

        if not combined_text:
            raise ValueError("Could not extract text from the provided PDF files. This usually happens if the PDF is a scanned image without an OCR (text) layer.")

        # ═══════════════════════════════════════════════════════════════
        # RAG INGESTION
        # ═══════════════════════════════════════════════════════════════
        _update_progress('ingest_rag')
        logger.info("[RAG Engine] Ingesting documents into vector store...")

        rag_warning = None
        try:
            rag_files = [(f"doc_{i+1}.pdf", fb) for i, fb in enumerate(files_data)]
            rag_stats = ingest_documents(ticker, rag_files)
            logger.info(f"[RAG Engine] ✅ Ingested {rag_stats['total_chunks']} chunks, types={rag_stats['doc_types']}")
            if rag_stats.get("failed_chunks"):
                rag_warning = (
                    f"{rag_stats['failed_chunks']} document chunks could not be embedded "
                    "and were skipped; document search coverage is incomplete."
                )
            if rag_stats.get("total_chunks", 0) == 0:
                # Uploaded PDFs produced zero searchable chunks: agents would run
                # blind on documents. Fail the job rather than silently produce
                # a report with no document grounding.
                raise ValueError(
                    "RAG ingestion produced 0 chunks from the uploaded files — "
                    "documents may be scanned images or unsupported formats."
                )
        except ValueError:
            raise
        except Exception as e:
            logger.error(f"[RAG Engine] 🚨 RAG ingestion failed: {e}")
            rag_stats = {"total_chunks": 0, "doc_types": [], "error": str(e)}
            rag_warning = f"RAG ingestion failed ({e}); the report is based on extracted text and financial tables only."

        if rag_warning:
            # Surface the degradation in job meta so the UI can show it.
            _update_progress('ingest_rag', {"warning": rag_warning})

        # ═══════════════════════════════════════════════════════════════
        # FETCH FINANCIAL DATA
        # ═══════════════════════════════════════════════════════════════
        _update_progress('fetch_financials')
        fetcher = get_structured_data_fetcher()
        structured_data = fetcher.fetch(ticker)
        financial_tables = structured_data.get("tables", {})

        # PDF path tolerates missing tables (document text is the primary
        # source and the ticker may not be Screener-listed), but the
        # degradation is surfaced rather than silent.
        if not financial_tables:
            logger.warning(
                f"[Pipeline] {ticker}: no structured financial tables available "
                f"({structured_data.get('error', 'unknown')}). Quant agents will run degraded."
            )
            _update_progress('fetch_financials', {
                "warning": "Structured financial data unavailable — quant metrics will be limited."
            })
        elif structured_data.get("from_snapshot"):
            logger.warning(
                f"[Pipeline] {ticker}: using Screener snapshot from "
                f"{structured_data.get('snapshot_at')} — live fetch failed."
            )

        # ═══════════════════════════════════════════════════════════════
        # V3 ORCHESTRATION
        # ═══════════════════════════════════════════════════════════════
        def progress_cb(stage, active, completed, **kwargs):
            extra = {
                "active_agents": active,
                "completed_agents": completed
            }
            if "agent_outputs" in kwargs:
                extra["agent_outputs"] = kwargs["agent_outputs"]
            _update_progress(stage, extra)

        user_query = f"Analyze {ticker} focusing on forensics, competitive moat, narrative shifts, and capital allocation."

        # ── Deterministic risk sweeps over the extracted PDF text ──
        from agents.extraction import build_extraction_signals
        extraction_signals = build_extraction_signals(combined_text)
        if extraction_signals.get("_counts"):
            logger.info(f"[Pipeline] Risk sweep: {extraction_signals['_counts']}")

        logger.info(f"[Pipeline] Starting V3 Orchestrator for {ticker}")
        state = _runner.run(analyze(
            ticker=ticker,
            document_text=combined_text,
            financial_tables=financial_tables,
            sector="General / Diversified",
            extraction_signals=extraction_signals,
            query=user_query,
            progress_callback=progress_cb
        ))

        # ═══════════════════════════════════════════════════════════════
        # ASSEMBLE FINAL REPORT
        # ═══════════════════════════════════════════════════════════════
        _update_progress('assemble')
        logger.info("[Pipeline] Assembling final Novus report...")

        agent_outputs, triage_result, forensic_scorecard, evasion_data, agent_trails_summary = build_ui_payloads(state)
        verdict_payload = build_verdict_payload(state)

        _update_progress('assemble', {
            "final_report": state.final_report,
            "agent_outputs": agent_outputs,
            "triage_result": triage_result,
            "forensic_scorecard": forensic_scorecard,
            "evasion_data": evasion_data,
            "agent_trails": agent_trails_summary,
            **verdict_payload,
            "active_agents": [],
            "completed_agents": ["planning", "forensic_quant", "forensic_investigator", "narrative_decoder", "moat_architect", "capital_allocator", "management_quality", "synthesis"]
        })

        report_data = {
            "final_report": state.final_report,
            "agent_outputs": agent_outputs,
            "triage_result": triage_result,
            "forensic_scorecard": forensic_scorecard,
            "evasion_data": evasion_data,
            "agent_trails": agent_trails_summary,
            **verdict_payload,
            "rag_stats": rag_stats,
            "fiscal_period": getattr(state, "fiscal_period", None),
            "signal_payload": state.signal_payload.model_dump() if getattr(state, "signal_payload", None) else None,
            "data_ingestion_completeness": getattr(state, "data_ingestion_completeness", 1.0),
            "status": "completed",
        }
        _persist_report_cache(ticker, state, report_data)

        logger.info(f"[Pipeline] ✅ Report generation complete for {ticker}")
        return report_data

    except Exception as e:
        _update_progress('failed', {"error": str(e)})
        raise