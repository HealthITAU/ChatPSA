"""Tests for run_sql — querying as a tool rather than a fenced code block.

Newer models emit a tool_use block when they reach the point of running a
query. With no query tool they grabbed whatever tool existed (store_memory,
list_pins) with placeholder inputs and never produced SQL. run_sql removes
that mismatch. Ported from chatapp (7556f4c, 7866a4b).

Run: python3 -m pytest tests/ -q
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agent  # noqa: E402

ROWS = {"rows": [{"id": 101}, {"id": 102}], "row_count": 2, "truncated": False}


# ── Registration ─────────────────────────────────────────────────────────────

def test_run_sql_is_registered():
    tool = next(t for t in agent.MEMORY_TOOLS if t["name"] == "run_sql")
    assert tool["input_schema"]["required"] == ["sql"]
    assert str(agent.MAX_ROWS) in tool["description"]


def test_prompt_no_longer_asks_for_fenced_sql_or_blanket_limit():
    s = agent.SYSTEM_PROMPT_STATIC
    rules = agent.SQL_DIALECT_SQLITE
    assert "run_sql" in s
    assert "fenced code block tagged `sql`" not in s
    assert "Always LIMIT" not in rules
    assert "{MAX_ROWS}" in rules, "row cap must be templated, not hard-coded"


# ── _run_sql_tool ────────────────────────────────────────────────────────────

def test_returns_rows_and_records_the_query(monkeypatch):
    monkeypatch.setattr(agent, "execute_sql",
                        lambda q: {"rows": [{"id": 1}], "row_count": 1, "truncated": False})
    runs = []
    out, res = agent._run_sql_tool({"sql": "SELECT 1"}, runs, 6)
    assert json.loads(out) == [{"id": 1}]
    assert res["rows"] == [{"id": 1}], "rows return separately, not inside the record"
    assert runs == [{"sql": "SELECT 1", "row_count": 1, "error": None}]


def test_truncation_is_flagged_to_the_model(monkeypatch):
    monkeypatch.setattr(agent, "execute_sql",
                        lambda q: {"rows": [{"id": 1}], "row_count": 1, "truncated": True})
    out, _ = agent._run_sql_tool({"sql": "SELECT 1"}, [], 6)
    assert "more exist" in out


def test_empty_result_says_so(monkeypatch):
    monkeypatch.setattr(agent, "execute_sql",
                        lambda q: {"rows": [], "row_count": 0, "truncated": False})
    runs = []
    assert "No rows matched" in agent._run_sql_tool({"sql": "SELECT 1"}, runs, 6)[0]
    assert runs[0]["row_count"] == 0


def test_error_is_returned_for_the_model_to_fix(monkeypatch):
    monkeypatch.setattr(agent, "execute_sql", lambda q: {"error": "no such column: nope"})
    runs = []
    out, res = agent._run_sql_tool({"sql": "SELECT nope"}, runs, 6)
    assert "no such column" in out and "try again" in out
    assert res is None, "a failed query must not become last_results"
    assert runs[0]["error"] and runs[0]["row_count"] == 0


def test_missing_sql_records_nothing(monkeypatch):
    """Must not append — the caller indexes sql_runs[-1] afterwards."""
    monkeypatch.setattr(agent, "execute_sql", lambda q: pytest.fail("should not execute"))
    runs = []
    out, res = agent._run_sql_tool({}, runs, 6)
    assert "No SQL provided" in out and res is None
    assert runs == []


def test_query_limit_is_enforced(monkeypatch):
    monkeypatch.setattr(agent, "execute_sql", lambda q: pytest.fail("should not execute"))
    runs = [{"sql": f"SELECT {i}", "row_count": 0, "error": None} for i in range(6)]
    out, res = agent._run_sql_tool({"sql": "SELECT 99"}, runs, 6)
    assert "Query limit reached" in out and res is None
    assert runs[-1]["error"] == "query limit reached"


# ── chat() driven with a scripted client ─────────────────────────────────────

class Blk:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class Resp:
    def __init__(self, content, stop="end_turn"):
        self.content, self.stop_reason = content, stop


def text(t):
    return Blk(type="text", text=t)


def tool(name, inp, id="t1"):
    return Blk(type="tool_use", name=name, input=inp, id=id)


@pytest.fixture
def drive(monkeypatch):
    """Return a runner that plays a scripted set of Claude responses."""
    def _run(script, sql_results=()):
        responses, results = iter(script), iter(sql_results)
        monkeypatch.setattr(agent, "_claude_call", lambda *a, **k: next(responses))
        monkeypatch.setattr(agent, "execute_sql", lambda q: next(results))
        monkeypatch.setattr(agent, "get_claude_client", lambda: object())
        monkeypatch.setattr(agent, "save_message", lambda *a, **k: None)
        monkeypatch.setattr(agent, "get_history", lambda *a, **k: [])
        monkeypatch.setattr(agent, "trim_history", lambda *a, **k: None)
        monkeypatch.setattr(agent, "find_similar_examples", lambda *a, **k: [])
        monkeypatch.setattr(agent, "build_system_prompt", lambda *a, **k: "sys")
        monkeypatch.setattr(agent, "get_schema_description", lambda *a, **k: "")
        monkeypatch.setattr(agent, "get_sample_data", lambda *a, **k: "")
        return agent.chat("s1", "completed Help Desk tickets?", user_email="d@x.io")
    return _run


PAYLOAD_KEYS = {"response", "sql", "results", "queries", "examples_used", "pending_memories"}


def test_single_query_populates_the_sql_panel(drive):
    out = drive(
        [Resp([text("Let me look."), tool("run_sql", {"sql": "SELECT id FROM t"})], stop="tool_use"),
         Resp([text("You had 2 completed tickets: #101 and #102.")])],
        [ROWS])
    assert out["queries"] == [{"sql": "SELECT id FROM t", "row_count": 2, "error": None}]
    assert out["sql"] == "SELECT id FROM t"
    assert "#101" in out["response"]
    json.dumps(out["queries"])
    assert PAYLOAD_KEYS <= set(out)


def test_multi_step_investigation_records_every_query(drive):
    out = drive(
        [Resp([tool("run_sql", {"sql": "SELECT id FROM companies WHERE name LIKE '%acme%'"})], stop="tool_use"),
         Resp([tool("run_sql", {"sql": "SELECT * FROM tickets WHERE company_id=7"})], stop="tool_use"),
         Resp([text("Acme has 2 open tickets.")])],
        [ROWS, ROWS])
    assert len(out["queries"]) == 2
    assert out["sql"] == "SELECT * FROM tickets WHERE company_id=7"


def test_failed_query_is_recorded_but_last_sql_is_the_successful_one(drive):
    out = drive(
        [Resp([tool("run_sql", {"sql": "SELECT nope"})], stop="tool_use"),
         Resp([tool("run_sql", {"sql": "SELECT id FROM t"})], stop="tool_use"),
         Resp([text("Fixed — 2 rows.")])],
        [{"error": "no such column: nope"}, ROWS])
    assert out["queries"][0]["error"] and out["queries"][1]["error"] is None
    assert out["sql"] == "SELECT id FROM t"


def test_empty_sql_call_does_not_crash(drive):
    out = drive(
        [Resp([tool("run_sql", {})], stop="tool_use"),
         Resp([tool("run_sql", {"sql": "SELECT id FROM t"})], stop="tool_use"),
         Resp([text("Recovered.")])],
        [ROWS])
    assert out["sql"] == "SELECT id FROM t"
    assert out["response"] == "Recovered."


def test_fenced_block_fallback_still_executes(drive):
    """A model that writes SQL as text instead of calling the tool still works."""
    out = drive(
        [Resp([text("```sql\nSELECT id FROM t\n```")]),
         Resp([text("2 rows found.")])],
        [ROWS])
    assert out["queries"] and out["queries"][0]["sql"] == "SELECT id FROM t"
    assert "2 rows" in out["response"]
    assert PAYLOAD_KEYS <= set(out)


def test_unsolicited_memory_write_alongside_a_query_is_still_blocked(drive):
    out = drive(
        [Resp([tool("store_memory", {}, id="a"),
               tool("run_sql", {"sql": "SELECT 1"}, id="b")], stop="tool_use"),
         Resp([text("Done.")])],
        [ROWS])
    assert out["queries"][0]["row_count"] == 2
    assert out["pending_memories"] == []


def test_conversational_reply_needs_no_query(drive):
    out = drive([Resp([text("Which board — reactive or proactive?")])])
    assert out["sql"] is None and out["queries"] == []
    assert PAYLOAD_KEYS <= set(out)
