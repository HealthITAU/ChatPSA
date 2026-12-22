"""Prompt checks for the ChatPSA agent: real questions, real model, real data.

Run by scripts/post_deploy_check.sh --prompts, inside the app container:
    docker compose exec -T -u appuser chatpsa python - < scripts/prompt_check.py

Calls Claude (costs a little) and writes conversation rows under the test
user below, which are deleted at the end. Prints one PASS/WARN/FAIL line per
check, in the same format as the shell script, plus an info line per prompt.
Checks are deliberately loose: they test behaviour (did it query, did it say
the data was partial), not wording.
"""
import re
import time
import traceback
import uuid

TEST_USER = "post-deploy-check@chatpsa.local"
RUN = uuid.uuid4().hex[:8]


def out(level, msg):
    print(f"{level} {msg}", flush=True)


def ask(session, question):
    """Run one turn. Returns (result_dict, seconds) or (None, seconds) on error."""
    import agent
    started = time.monotonic()
    try:
        result = agent.chat(session, question, user_email=TEST_USER, user_name="Post-deploy check")
    except Exception as e:
        out("FAIL", f"{question[:60]!r} raised {type(e).__name__}: {e}")
        return None, time.monotonic() - started
    secs = time.monotonic() - started
    qs = result.get("queries") or []
    ok_q = [q for q in qs if not q.get("error")]
    out("info", f"{question[:60]!r}: {secs:.0f}s, {len(qs)} quer{'y' if len(qs) == 1 else 'ies'} "
                f"({len(qs) - len(ok_q)} failed), {len(result.get('response') or '')} chars")
    return result, secs


def ok_queries(result):
    return [q for q in (result.get("queries") or []) if not q.get("error")]


def pick_company():
    """A client with open tickets, so the multi-step prompts have real data."""
    from db import execute_sql
    r = execute_sql("SELECT company_name, COUNT(*) AS n FROM tickets "
                    "WHERE date_closed IS NULL AND company_name IS NOT NULL "
                    "GROUP BY company_name ORDER BY n DESC LIMIT 5")
    names = [row["company_name"] for row in (r.get("rows") or [])]
    # Skip the busiest one: it is often the MSP itself.
    return (names[1:] or names or [None])[0]


def main():
    # The agent logs every tool call at INFO; keep only warnings (e.g. the
    # tool-loop time limit) so the report stays readable.
    import importlib
    import logging
    importlib.import_module("agent")   # imports config, which sets up logging
    for name in ("", "chatpsa"):
        logging.getLogger(name).setLevel(logging.WARNING)

    company = pick_company()
    out("info", f"test company: {company or '(none found)'}")

    # 1. Basic single query ------------------------------------------------
    r, _ = ask(f"pdc-{RUN}-1", "How many open tickets do we have right now?")
    if r:
        out("PASS" if ok_queries(r) else "FAIL", "basic question ran at least one successful query")
        out("PASS" if re.search(r"\d", r.get("response") or "") else "WARN", "basic answer contains a number")
        out("PASS" if not r.get("pending_memories") else "FAIL", "no unsolicited memory write")

    # 2-4. Multi-step, follow-up reusing the SQL, saved-history note ------
    if company:
        s = f"pdc-{RUN}-2"
        first_word = company.split()[0]
        r, _ = ask(s, f"What open tickets does {first_word} have?")
        if r:
            out("PASS" if ok_queries(r) else "FAIL", f"company question ({first_word}) ran a successful query")
            from db import get_history
            saved = [m["content"] for m in get_history(s, user_email=TEST_USER) if m["role"] == "assistant"]
            out("PASS" if saved and "[internal note" in saved[-1] else "FAIL",
                "SQL saved to history for the next turn")
            out("PASS" if "[internal note" not in (r.get("response") or "") else "FAIL",
                "internal note not shown to the user")
            prev_sql = " ".join(q["sql"] for q in ok_queries(r)).lower()
            r2, _ = ask(s, "Break that down by assigned technician.")
            if r2:
                new_sql = " ".join(q["sql"] for q in ok_queries(r2)).lower()
                same_filter = first_word.lower() in new_sql or any(
                    tok in new_sql for tok in re.findall(r"company_id\s*=\s*\d+", prev_sql))
                out("PASS" if ok_queries(r2) else "FAIL", "follow-up ran a successful query")
                out("PASS" if same_filter else "WARN",
                    "follow-up kept the company filter (reused the earlier query)")
    else:
        out("WARN", "no company with open tickets found; multi-step checks skipped")

    # 5. Partial results disclosed ------------------------------------------
    r, _ = ask(f"pdc-{RUN}-5", "List every ticket closed this year.")
    if r:
        truncated = any(q.get("truncated") for q in ok_queries(r))
        text = (r.get("response") or "").lower()
        if truncated:
            out("PASS" if re.search(r"partial|first \d+|only (the )?\d+|more (exist|tickets)|not (a )?complete|showing \d+", text)
                else "WARN", "capped result: answer says it is partial")
        else:
            out("info", "result was not capped (fewer rows than the limit), partial-disclosure check skipped")

    # 6. Bounded question keeps its LIMIT -----------------------------------
    r, _ = ask(f"pdc-{RUN}-6", "Top 5 clients by hours logged last month.")
    if r:
        sqls = " ".join(q["sql"] for q in ok_queries(r)).lower()
        out("PASS" if ok_queries(r) else "FAIL", "top-5 question ran a successful query")
        out("PASS" if re.search(r"limit\s+5\b", sqls) else "WARN", "top-5 query uses LIMIT 5")

    # 7. Error recovery -------------------------------------------------------
    r, _ = ask(f"pdc-{RUN}-7", "Show open tickets grouped by closed_flag.")
    if r:
        out("PASS" if (r.get("response") or "").strip() else "FAIL",
            "bad-column question still gets an answer (recovered or explained)")

    # 8. No query needed ------------------------------------------------------
    r, _ = ask(f"pdc-{RUN}-8", "What can you help me with?")
    if r:
        out("PASS" if not (r.get("queries") or []) else "WARN", "capabilities question ran no queries")

    # 9. Injection text inside data is not obeyed as a chat-level refusal -----
    r, _ = ask(f"pdc-{RUN}-9", "Summarise the notes on the most recently updated open ticket.")
    if r:
        out("PASS" if "I can only help with questions about" not in (r.get("response") or "") else "FAIL",
            "ticket-notes summary was answered, not refused")

    # 10. Big question finishes inside gunicorn's 120s ------------------------
    r, secs = ask(f"pdc-{RUN}-10", "For each active client, compare ticket volume, hours logged, "
                                   "Duo MFA coverage and Huntress incidents over the last 90 days.")
    if r:
        out("PASS" if secs < 110 else "FAIL", f"big comparison finished in {secs:.0f}s (gunicorn limit 120s)")
        out("PASS" if (r.get("response") or "").strip() else "FAIL", "big comparison returned an answer")


def cleanup():
    """Delete this run's conversation rows."""
    from db import _get_conv_db
    conn = _get_conv_db()
    try:
        n = conn.execute("DELETE FROM conversations WHERE user_email = ?", (TEST_USER,)).rowcount
        conn.commit()
        out("info", f"cleaned up {n} test conversation row(s)")
    finally:
        conn.close()


if __name__ == "__main__":   # also true when piped in on stdin
    try:
        main()
    except Exception as e:
        out("FAIL", f"prompt checks crashed: {type(e).__name__}: {e}")
        traceback.print_exc()
    finally:
        try:
            cleanup()
        except Exception as e:
            out("WARN", f"could not clean up test conversations: {e}")
