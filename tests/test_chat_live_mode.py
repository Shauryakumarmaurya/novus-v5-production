"""/api/v1/chat answers un-ingested tickers from live filings instead of 'ingest first'."""
import json
import os

import pytest

import app as app_mod
import live_filings as lf
from core.agent_base_v3 import AuditTrail

KEY = os.environ["NOVUS_API_KEY"]


@pytest.fixture()
def client():
    app_mod.app.config["TESTING"] = True
    with app_mod.app.test_client() as c:
        yield c


def _sse_events(body: str) -> list:
    out = []
    for line in body.splitlines():
        if line.startswith("data: ") and line != "data: [DONE]":
            out.append(json.loads(line[6:]))
    return out


def _corpus():
    chunk = lf.LiveChunk(
        "live_ACME_abc_p4_0", "Our operating margin for the quarter was 25.2%, up 70 basis points sequentially.",
        "ACME Concall Transcript Q2 FY27", "concall_transcript", "https://www.bseindia.com/q2.pdf", 4, "Q2_FY27", "FY27",
    )
    doc = lf.LiveDocument("ACME Concall Transcript Q2 FY27", "concall_transcript", "https://www.bseindia.com/q2.pdf",
                          "Q2_FY27", status="ready", pages=20, chunks=1)
    return lf.LiveCorpus(ticker="ACME", built_at=1.0, documents=[doc], chunks=[chunk])


@pytest.fixture()
def live_env(monkeypatch):
    import rag_engine

    class EmptyCollection:
        def count(self):
            return 0

    corpus = _corpus()
    monkeypatch.setattr(rag_engine, "get_collection", lambda t: EmptyCollection())
    monkeypatch.setattr(app_mod, "get_collection_stats", lambda t: {"total_chunks": 0})
    monkeypatch.setattr(lf, "get_live_corpus", lambda t: corpus)
    monkeypatch.setattr(lf, "_memory", {"ACME": corpus})

    class Fetcher:
        def fetch(self, ticker):
            return {"sector": "IT Services", "tables": {}}

    import structured_data_fetcher
    monkeypatch.setattr(structured_data_fetcher, "get_structured_data_fetcher", lambda: Fetcher())
    return corpus


def _fake_execute(answer, citations, tool_outputs):
    def execute(self, **kw):
        return AuditTrail(
            agent_name="copilot", ticker=kw["ticker"],
            findings={"answer": answer, "citations": citations, "tools_used": ["search_document"]},
            tool_outputs=tool_outputs,
        )
    return execute


def test_chat_live_mode_grounded_answer(client, live_env, monkeypatch):
    from agents import copilot_agent
    passage = json.dumps([{"passage": live_env.chunks[0].text, "chunk_id": "live_ACME_abc_p4_0"}])
    monkeypatch.setattr(copilot_agent.CopilotAgentV3, "execute", _fake_execute(
        "Q2 FY27 operating margin was 25.2%, up 70 bps QoQ. Net margin hit 40%.",
        [{"chunk_id": "live_ACME_abc_p4_0", "quote": "our operating margin for the quarter was 25.2%"}],
        [passage],
    ))
    r = client.post("/api/v1/chat", json={"ticker": "acme", "question": "What was the operating margin?"},
                    headers={"X-API-Key": KEY})
    assert r.status_code == 200 and r.mimetype == "text/event-stream"
    events = _sse_events(r.get_data(as_text=True))
    meta = next(e for e in events if e["type"] == "meta")
    assert meta["source_mode"] == "live_filings"
    assert meta["sources"][0]["url"] == "https://www.bseindia.com/q2.pdf"
    assert meta["sources"][0]["verified"] is True and meta["sources"][0]["page"] == 4
    assert meta["grounding"]["unsupported_figures"] == ["40%"]

    clear_at = max(i for i, e in enumerate(events) if e["type"] == "clear")
    answer = "".join(e["text"] for e in events[clear_at + 1:] if e["type"] == "content")
    assert answer.startswith("> **Live filings mode:** ACME has no documents")
    assert "25.2%" in answer and "`40%`" in answer and "unverified" in answer
    assert "ingest documents first" not in r.get_data(as_text=True).lower()


def test_chat_rejects_invalid_symbol_without_documents(client, live_env):
    r = client.post("/api/v1/chat", json={"ticker": "../../etc", "question": "hi there friend, what's up?"},
                    headers={"X-API-Key": KEY})
    assert r.status_code == 200
    assert "not a valid NSE symbol" in r.get_json()["answer"]
