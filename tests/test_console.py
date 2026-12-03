"""The console shows what actually ran: the agent map against real runs, the counts against the
database, Cori's chat tools against the stored data, and the chat loop with a fake Claude client."""
from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from cori.config import get_settings
from cori.console import chat, overview, tools


@pytest.fixture
def world(mock_db, parser, tmp_path):
    """Three test invoices uploaded (mock extraction); the first two sent to Cori, the third left waiting."""
    from cori import service
    from cori.mockdata.invoices import generate

    rows = {r["case"]: r for r in generate(tmp_path / "pdfs")}
    picked = [rows[1], rows[2], rows[3]]
    files = [(r["file"], (tmp_path / "pdfs" / r["file"]).read_bytes()) for r in picked]
    docs = service.ingest(files, firm_id=1, parser=parser)
    assert [d["status"] for d in docs] == ["EXTRACTED"] * 3, docs
    ids = [d["document_id"] for d in docs]
    run = service.run_cori(ids[:2])
    return {"store": mock_db, "ids": ids, "run": run, "settings": get_settings()}


def _agents_logged(store) -> Counter:
    with store.engine().connect() as conn:
        rows = conn.execute(store.sa.select(store.cori_agent_runs.c.agent, store.cori_agent_runs.c.status))
        return Counter((r.agent, r.status) for r in rows)


def test_map_nodes_are_exactly_the_agents_that_run(world):
    m = overview.agent_map(world["settings"])
    logged = {agent for agent, _ in _agents_logged(world["store"])}
    assert {n["id"] for n in m["nodes"]} - {overview.CORI} == logged


def test_map_review_edges_come_from_the_langgraph_graph(world):
    _, graph_edges = overview.review_graph_topology(world["settings"])
    shown = {(e["source"], e["target"]) for e in overview.agent_map(world["settings"])["edges"] if e["kind"] == "flow"}
    assert set(graph_edges) <= shown
    assert shown - set(graph_edges) == {overview.UPLOAD_STEPS}


def test_upload_steps_run_in_the_order_the_map_shows(world):
    store = world["store"]
    for doc_id in world["ids"]:
        upload = [r["agent"] for r in store.agent_runs(doc_id) if r["run_id"].startswith("upload-")]
        assert tuple(upload) == overview.UPLOAD_STEPS


def test_node_run_counts_match_the_audit_table(world):
    logged = _agents_logged(world["store"])
    for node in overview.agent_map(world["settings"])["nodes"]:
        if node["id"] == overview.CORI:
            assert node["runs"] is None
            continue
        assert node["runs"]["ok"] == logged[(node["id"], "OK")]
        assert node["runs"]["error"] == logged[(node["id"], "ERROR")]


def test_flag_counts_match_the_latest_reviews(world):
    store = world["store"]
    expected = Counter()
    for doc_id in world["ids"][:2]:
        for f in store.latest_review(doc_id)["flags"]:
            expected[(f["agent"], f["severity"])] += 1
    shown = Counter()
    for node in overview.agent_map(world["settings"])["nodes"]:
        for severity, n in node["flags_on_current_reviews"].items():
            shown[(node["id"], severity)] += n
    assert shown == expected


def test_status_counts_and_waiting_documents(world):
    status = overview.system_status(world["settings"])
    assert status["documents"] == {"REVIEWED": 2, "EXTRACTED": 1}
    assert [d["id"] for d in status["waiting_for_review"]] == [world["ids"][2]]
    decisions = Counter(r["decision"] for r in world["run"]["results"])
    assert status["decisions"] == dict(decisions)


def test_run_detail_reports_the_saved_reviews(world):
    detail = overview.run_detail(world["run"]["run_id"])
    assert detail["run_kind"] == "review"
    by_doc = {d["document_id"]: d["review"] for d in detail["documents"]}
    for r in world["run"]["results"]:
        assert by_doc[r["document_id"]]["id"] == r["review_id"]
        assert by_doc[r["document_id"]]["decision"] == r["decision"]


def test_warnings_name_a_missing_key(monkeypatch, mock_db):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    warnings = overview.warnings(get_settings())
    assert any("Uploads will fail" in w for w in warnings)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert overview.warnings(get_settings()) == []


# --- Cori's tools ---------------------------------------------------------------------------------------------
def test_get_document_matches_the_store_and_masks_the_iban(world):
    doc_id = world["ids"][0]
    out = tools.get_document(doc_id, world["settings"])
    stored = world["store"].get_document(doc_id)["extracted_json"]
    assert out["fields"]["total"]["value"] == stored["total"]["value"]
    assert out["fields"]["iban"]["value"] != stored["iban"]["value"]
    assert out["fields"]["iban"]["value"].endswith(stored["iban"]["value"][-4:])
    review = world["store"].latest_review(doc_id)
    assert out["latest_review"]["decision"] == review["decision"]
    assert len(out["latest_review"]["flags"]) == len(review["flags"])
    assert out["reviews_so_far"] == 1


def test_list_and_find_documents(world):
    waiting = tools.list_documents(status="EXTRACTED")
    assert [d["document_id"] for d in waiting["documents"]] == [world["ids"][2]]
    number = world["store"].get_document(world["ids"][1])["extracted_json"]["invoice_number"]["value"]
    found = tools.find_documents(number.lower().replace("-", " "))
    assert world["ids"][1] in [d["document_id"] for d in found["documents"]]


def test_lookup_vendor_finds_a_partial_name(mock_db):
    vendor = mock_db.list_vendors(1)[0]
    first_word = vendor["name"].split()[0]
    out = tools.lookup_vendor(first_word)
    assert out["matches"][0]["vendor_id"] == vendor["id"]
    assert all("…" in a["iban"] for a in out["matches"][0]["bank_accounts"])


def test_proposals_are_checked_against_the_document_status(world):
    assert tools.check_proposal("send_to_cori", [world["ids"][2]]) == []
    assert tools.check_proposal("retry_document", [world["ids"][2]])
    assert tools.check_proposal("send_to_cori", [99999])


def test_tool_input_is_validated():
    with pytest.raises(tools.ToolInputError):
        tools.validate("get_document", {"document_id": "7"})
    with pytest.raises(tools.ToolInputError):
        tools.validate("list_documents", {"status": "DONE"})
    with pytest.raises(tools.ToolInputError):
        tools.validate("get_status", {"x": 1})
    assert tools.validate("list_documents", {"status": None, "limit": 5}) == {"status": None, "limit": 5}


# --- the chat loop ---------------------------------------------------------------------------------------------
class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        for block in self.message.content:
            if block.type == "text":
                yield SimpleNamespace(type="text", text=block.text)

    def get_final_message(self):
        return self.message


class FakeClient:
    """Plays back scripted assistant turns and records every request."""

    def __init__(self, turns):
        self.turns = list(turns)
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(stream=self.stream))

    def stream(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return FakeStream(self.turns.pop(0))


def tool_use(id_, name, input_):
    return SimpleNamespace(type="tool_use", id=id_, name=name, input=input_)


def text(t):
    return SimpleNamespace(type="text", text=t)


def message(*content, stop_reason="end_turn"):
    return SimpleNamespace(content=list(content), stop_reason=stop_reason)


def test_chat_answers_from_a_tool_result(world):
    client = FakeClient([
        message(tool_use("t1", "get_status", {}), stop_reason="tool_use"),
        message(text("Two documents are reviewed and one is waiting.")),
    ])
    events = list(chat.ask(None, "What is going on?", world["settings"], client_factory=lambda: client))
    types = [e["type"] for e in events]
    assert types == ["start", "thinking", "tool_call", "tool_result", "thinking", "text", "done"]
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"] and result["result"]["documents"] == {"REVIEWED": 2, "EXTRACTED": 1}
    second = client.requests[1]
    tool_result = second["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "t1"
    assert json.loads(tool_result["content"])["documents"] == {"REVIEWED": 2, "EXTRACTED": 1}
    assert second["fallbacks"] == "default" and chat.FALLBACK_BETA in second["betas"]
    assert all(t.get("eager_input_streaming") for t in second["tools"])


def test_chat_reports_bad_tool_input_to_the_model(world):
    client = FakeClient([
        message(tool_use("t1", "get_document", {"document_id": "one"}), stop_reason="tool_use"),
        message(text("Sorry.")),
    ])
    events = list(chat.ask(None, "Show me one", world["settings"], client_factory=lambda: client))
    result = next(e for e in events if e["type"] == "tool_result")
    assert not result["ok"]
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"] is True


def test_chat_never_runs_a_cut_off_tool_call(world):
    client = FakeClient([
        message(tool_use("t1", "propose_action", {"action": "send_to_cori"}), stop_reason="max_tokens"),
        message(text("I was cut off.")),
    ])
    events = list(chat.ask(None, "Review it", world["settings"], client_factory=lambda: client))
    assert "tool_call" not in [e["type"] for e in events]
    assert "proposal" not in [e["type"] for e in events]


def test_a_proposal_runs_only_when_confirmed(world):
    waiting = world["ids"][2]
    client = FakeClient([
        message(tool_use("t1", "propose_action", {"action": "send_to_cori", "document_ids": [waiting],
                                                  "reason": "It is waiting."}), stop_reason="tool_use"),
        message(text("Confirm to review it.")),
        message(text("It went to AP review.")),
    ])
    settings = world["settings"]
    events = list(chat.ask(None, "Review the waiting one", settings, client_factory=lambda: client))
    conv_id = events[0]["conversation_id"]
    proposal = next(e for e in events if e["type"] == "proposal")["proposal"]
    assert proposal["status"] == "pending"
    assert world["store"].get_document(waiting)["status"] == "EXTRACTED"  # nothing ran yet

    done = chat.confirm(conv_id, proposal["id"], settings)
    assert done["status"] == "confirmed"
    assert world["store"].get_document(waiting)["status"] == "REVIEWED"
    with pytest.raises(chat.ChatError):
        chat.confirm(conv_id, proposal["id"], settings)

    list(chat.ask(conv_id, "What happened?", settings, client_factory=lambda: client))
    note = client.requests[-1]["messages"][-1]["content"][0]["text"]
    assert proposal["id"] in note and done["result"]["run_id"] in note


def test_chat_without_a_key_says_so(monkeypatch, mock_db):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    events = list(chat.ask(None, "hello", get_settings()))
    assert events[-1]["type"] == "error" and "ANTHROPIC_API_KEY" in events[-1]["message"]


def test_console_api(world):
    from fastapi.testclient import TestClient

    from cori.api.main import app

    client = TestClient(app)  # no lifespan: the parser is not needed for these reads
    assert client.get("/cori/status").json()["documents"] == {"REVIEWED": 2, "EXTRACTED": 1}
    assert {n["id"] for n in client.get("/cori/agents").json()["nodes"]} >= {"cori", "parser", "decide"}
    activity = client.get("/cori/activity").json()
    assert activity["runs"][0]["run_id"] == world["run"]["run_id"]
    assert client.get(f"/cori/runs/{world['run']['run_id']}").status_code == 200
    assert client.get("/cori/runs/missing").status_code == 404
    assert client.post("/cori/chat/x/proposals/y/confirm").status_code == 404
