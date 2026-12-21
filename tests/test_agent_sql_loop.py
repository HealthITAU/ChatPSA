"""Tests for the agent's fenced-SQL handling.

These cover the extraction/stripping helpers used by the SQL execution loop in
agent.chat()'s fenced-SQL fallback (run_sql is the primary path). Ported from
chatapp, where each of these bugs shipped:

- a follow-up SQL block leaking verbatim into a user-facing reply
- a response truncated before its closing fence being treated as a final answer
- the extraction pattern drifting between copies (now one shared regex)

Run: python3 -m pytest tests/ -q
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from agent import _SQL_BLOCK_RE, _strip_sql_block


def extract(text):
    """Mirror how chat() pulls the query out of a match."""
    m = _SQL_BLOCK_RE.search(text)
    return m.group(1).strip() if m else None


# ── Extraction ───────────────────────────────────────────────────────────────

def test_extracts_tagged_block():
    text = "Here's the query:\n\n```sql\nSELECT 1 FROM t\n```"
    assert extract(text) == "SELECT 1 FROM t"


def test_extracts_untagged_block():
    """The model often omits the language tag; it must still be executed."""
    text = "Broadening the search.\n\n```\nSELECT 1 FROM t\n```"
    assert extract(text) == "SELECT 1 FROM t"


def test_extracts_with_cte():
    text = "```sql\nWITH x AS (SELECT 1) SELECT * FROM x\n```"
    assert extract(text).startswith("WITH x AS")


def test_extracts_past_leading_comments():
    text = "```sql\n-- find the company first\n-- then the tickets\nSELECT 1\n```"
    sql = extract(text)
    assert sql.endswith("SELECT 1")
    assert sql.startswith("-- find the company first")


def test_ignores_non_select_block():
    """A fenced block that isn't a query must not be picked up as SQL."""
    assert extract("```\nnot a query\n```") is None


def test_no_block_returns_none():
    assert extract("Just prose, no query at all.") is None


def test_unclosed_fence_does_not_match():
    """Regression: a truncated response has no closing fence.

    It must NOT match (there is no complete query to run). chat() logs this
    case, because the raw text is then shown to the user and a broken block
    would otherwise leak silently.
    """
    text = "Let me broaden the search.\n\n```sql\nSELECT id FROM data.cw_tickets WHERE"
    assert extract(text) is None
    # the signals chat() logs on
    assert text.count("```") % 2 == 1
    assert re.search(r"\b(?:SELECT|WITH)\b", text, re.IGNORECASE)


def test_first_of_multiple_blocks_wins():
    text = "```sql\nSELECT 1\n```\nand then\n```sql\nSELECT 2\n```"
    assert extract(text) == "SELECT 1"


# ── Stripping ────────────────────────────────────────────────────────────────

def test_strip_removes_block_keeps_prose():
    text = "No exact matches. Broadening the search.\n\n```sql\nSELECT 1\n```"
    stripped = _strip_sql_block(text)
    assert stripped == "No exact matches. Broadening the search."
    assert "SELECT" not in stripped
    assert "```" not in stripped


def test_strip_sql_only_response_is_empty():
    """Caller must fall back to its own text when nothing survives."""
    assert _strip_sql_block("```sql\nSELECT 1\n```") == ""


def test_strip_leaves_prose_untouched():
    text = "You have 12 open tickets."
    assert _strip_sql_block(text) == text


def test_strip_handles_none_and_empty():
    assert _strip_sql_block(None) == ""
    assert _strip_sql_block("") == ""


def test_strip_removes_untagged_block():
    assert _strip_sql_block("Prose.\n\n```\nSELECT 1\n```") == "Prose."


def test_strip_preserves_non_sql_fence():
    """A results/error block quoted back to the user is not a SQL block."""
    text = "The error was:\n\n```\nrelation does not exist\n```"
    assert _strip_sql_block(text) == text


def test_strip_removes_all_blocks():
    text = "First.\n\n```sql\nSELECT 1\n```\n\nSecond.\n\n```sql\nSELECT 2\n```"
    stripped = _strip_sql_block(text)
    assert "SELECT" not in stripped
    assert "First." in stripped and "Second." in stripped


# ── The two must agree ───────────────────────────────────────────────────────

def test_extract_and_strip_agree():
    """Anything extractable must also be strippable, or SQL leaks to the user."""
    cases = [
        "p\n```sql\nSELECT 1\n```",
        "p\n```\nSELECT 1\n```",
        "p\n```sql\n-- note\nSELECT 1\n```",
        "p\n```sql\nWITH x AS (SELECT 1) SELECT * FROM x\n```",
    ]
    for text in cases:
        assert extract(text) is not None, f"should extract: {text!r}"
        assert "SELECT" not in _strip_sql_block(text), f"should strip: {text!r}"
