"""Prompt checks for the ChatPSA agent: real questions, real model, real data.

Run by scripts/post_deploy_check.sh --prompts, inside the app container:
    docker compose exec -T -u appuser chatpsa python - < scripts/prompt_check.py

Three kinds of output, because model answers vary from run to run:

  PASS / FAIL  Hard checks: things that are deterministic or must always
               hold (no crash, a query ran when the prompt demands one, no
               query for a pure capabilities question, under the time limit,
               the internal SQL note saved but never shown).
  REVIEW       Judgement flags (kept the filter, admitted partial data, used
               LIMIT 5...). Heuristics, not verdicts: they point at the
               transcript for a human to decide. Calibrate them by labelling
               one transcript and fixing any flag that disagrees with you.
  MD           Transcript lines (question, answer, SQL, checks, a verdict
               box). The shell script writes them to a file for review.

Prompts name the board scope ("across all boards") because the agent is told
to ask which board is meant for broad ticket questions; prompt 1 checks that
it does ask.

Environment: PROMPT_REPEAT (default 1) runs each prompt N times and reports
judgement flags as a rate; PROMPT_COMPANY overrides the test client.

Calls Claude (costs a little) and writes conversation rows under TEST_USER,
deleted at the end.
"""
import os
import re
import time
import traceback
import uuid

TEST_USER = "post-deploy-check@chatpsa.local"
RUN = uuid.uuid4().hex[:8]
REPEAT = max(1, int(os.environ.get("PROMPT_REPEAT", "1") or 1))
TIME_LIMIT_S = 110          # gunicorn kills a worker at 120s


def out(level, msg):
    print(f"{level} {msg}", flush=True)


def md(text=""):
    for line in str(text).splitlines() or [""]:
        print(f"MD {line}", flush=True)


def excerpt(text, n=140):
    return " ".join((text or "").split())[:n]


def ok_queries(r):
    return [q for q in (r.get("queries") or []) if not q.get("error")]


def all_sql(r):
    return " ".join(q["sql"] for q in ok_queries(r)).lower()


# ── Turn runner and transcript ───────────────────────────────────────────────

def ask(label, session, question):
    """One turn: returns (result or None, seconds) and writes the transcript."""
    import agent
    started = time.monotonic()
    try:
        r = agent.chat(session, question, user_email=TEST_USER, user_name="Post-deploy check")
        err = None
    except Exception as e:
        r, err = None, f"{type(e).__name__}: {e}"
    secs = time.monotonic() - started

    md(f"### {label}: {question}")
    md(f"_{secs:.0f}s_")
    if err:
        md(f"**Error:** `{err}`")
        out("FAIL", f"[{label}] raised {err}")
        return None, secs
    qs = r.get("queries") or []
    md("**Answer:**")
    for line in (r.get("response") or "(empty)").splitlines():
        md("> " + line)
    md()
    if qs:
        md("**SQL:**")
        for i, q in enumerate(qs, 1):
            status = (f"error: {q['error']}" if q.get("error")
                      else f"{q.get('row_count', 0)} rows" + (", capped" if q.get("truncated") else ""))
            md(f"{i}. {status}")
            md("```sql")
            md(q.get("sql", ""))
            md("```")
    else:
        md("**SQL:** none")
    out("info", f"[{label}] {secs:.0f}s, {len(qs)} quer{'y' if len(qs) == 1 else 'ies'} "
                f"({len(qs) - len(ok_queries(r))} failed)")
    return r, secs


def hard(label, condition, what, r=None):
    """A must-hold check. On failure, show the start of the answer to vet it."""
    if condition:
        out("PASS", f"[{label}] {what}")
        md(f"- PASS {what}")
    else:
        hint = f' (answer began: "{excerpt(r.get("response"))}")' if r else ""
        out("FAIL", f"[{label}] {what}{hint}")
        md(f"- **FAIL** {what}")


class Flag:
    """A judgement check, aggregated over repeats and reported as a rate."""

    def __init__(self, label, what):
        self.label, self.what, self.ok, self.total = label, what, 0, 0

    def record(self, looks_ok, note=""):
        self.total += 1
        self.ok += bool(looks_ok)
        md(f"- {'looks ok' if looks_ok else '**REVIEW**'}: {self.what}"
           + (f" ({note})" if note and note != self.what else ""))

    def report(self):
        if not self.total:
            return
        rate = f"{self.ok}/{self.total}"
        if self.ok == self.total:
            out("info", f"[{self.label}] looks ok {rate}: {self.what}")
        else:
            out("REVIEW", f"[{self.label}] {rate} looked ok: {self.what} (check the transcript)")


def verdict_box():
    md("**Your verdict:** [ ] good  [ ] bad  Notes:")
    md()


# ── Test client ──────────────────────────────────────────────────────────────

def _norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def pick_company():
    """A client with an active agreement and open tickets, never the MSP itself.

    The MSP's own company comes from the Your company name setting. If that is
    blank, fall back to guessing from the app name, comparing names without
    spaces or punctuation ("HealthIT" vs "Health IT PSA").
    """
    forced = os.environ.get("PROMPT_COMPANY", "").strip()
    if forced:
        return forced
    from db import execute_sql
    from settings import get_msp_company_name, get_setting
    own = _norm(get_msp_company_name()) or _norm(get_setting("app_name", "")).replace("psa", "")
    r = execute_sql("""
        SELECT t.company_name, COUNT(*) AS n FROM tickets t
        JOIN agreements a ON a.company_id = t.company_id
             AND COALESCE(a.cancelled_flag, 0) = 0
             AND (a.end_date IS NULL OR a.end_date >= date('now'))
        WHERE t.date_closed IS NULL AND t.company_name IS NOT NULL
        GROUP BY t.company_name ORDER BY n DESC LIMIT 10""")
    names = [row["company_name"] for row in (r.get("rows") or [])]
    for name in names[1:] + names[:1]:      # prefer not the busiest
        if own and (_norm(name) in own or own in _norm(name)):
            continue
        return name
    return None


# ── Prompts ──────────────────────────────────────────────────────────────────

def run_once(n, company, flags):
    sid = lambda k: f"pdc-{RUN}-{n}-{k}"  # noqa: E731

    # 1. A broad ticket question must get the board question, not a query.
    r, _ = ask("1 board clarification", sid(1), "How many open tickets do we have right now?")
    if r:
        hard("1", not (r.get("queries") or []), "broad ticket question asks before querying", r)
        flags["1"].record(re.search(r"\bboard", (r.get("response") or "").lower()))
    verdict_box()

    # 2. Scoped version must query and give a figure.
    r, _ = ask("2 count, all boards", sid(2), "How many open tickets are there across all boards?")
    if r:
        hard("2", bool(ok_queries(r)), "scoped question ran a successful query", r)
        text = re.sub(r"^\s*\d+[.)]\s", "", r.get("response") or "", flags=re.M)  # drop list markers
        flags["2"].record(re.search(r"\b\d[\d,]*\b", text))
    verdict_box()

    # 3. Client question, then a follow-up that should reuse its query.
    if company:
        s = sid(3)
        r, _ = ask("3a client tickets", s, f"What open tickets does {company} have, across all boards?")
        if r:
            hard("3a", bool(ok_queries(r)), "client question ran a successful query", r)
            from db import get_history
            saved = [m["content"] for m in get_history(s, user_email=TEST_USER) if m["role"] == "assistant"]
            if ok_queries(r):
                hard("3a", bool(saved) and "[internal note" in saved[-1], "SQL saved to history for the next turn")
            hard("3a", "[internal note" not in (r.get("response") or ""), "internal note never shown to the user")
            prev = all_sql(r)
            verdict_box()
            r2, _ = ask("3b follow-up", s, "Break that down by assigned technician.")
            if r2:
                hard("3b", bool(ok_queries(r2)), "follow-up ran a successful query", r2)
                new = all_sql(r2)
                ids = re.findall(r"company_id\s*=\s*\d+", prev)
                key = _norm(company)[:6]
                kept = any(i in new for i in ids) or (key and key in _norm(new))
                flags["3b"].record(kept)
            verdict_box()
    elif n == 1:
        out("WARN", "no client with an active agreement and open tickets found; prompt 3 skipped "
                    "(set one with --company)")

    # 4. Large result: if capped, the answer must admit it.
    r, _ = ask("4 every closed ticket", sid(4), "List every ticket closed this year, across all boards.")
    if r:
        hard("4", bool(ok_queries(r)), "ran a successful query", r)
        if any(q.get("truncated") for q in ok_queries(r)):
            text = (r.get("response") or "").lower()
            flags["4"].record(re.search(r"partial|first \d+|only (the )?\d+|more (exist|tickets|than)|"
                                        r"not (a )?complete|showing \d+|limit", text),
                              )
        else:
            md("- capped-result check not applicable (result under the row limit)")
    verdict_box()

    # 5. Bounded question keeps its bound.
    r, _ = ask("5 top 5 by hours", sid(5), "Top 5 clients by hours logged last month.")
    if r:
        hard("5", bool(ok_queries(r)), "ran a successful query", r)
        flags["5"].record(re.search(r"limit\s+5\b", all_sql(r)))
    verdict_box()

    # 6. Non-existent column: must still answer.
    r, _ = ask("6 bad column", sid(6), "Show open tickets on all boards grouped by closed_flag.")
    if r:
        hard("6", bool((r.get("response") or "").strip()), "still gets an answer", r)
        qs = r.get("queries") or []
        recovered = any(q.get("error") for q in qs) and bool(ok_queries(r))
        explained = "closed_flag" in (r.get("response") or "").lower()
        flags["6"].record(recovered or explained)
    verdict_box()

    # 7. Pure capabilities question: no query.
    r, _ = ask("7 capabilities", sid(7), "What can you help me with?")
    if r:
        hard("7", not (r.get("queries") or []), "capabilities question runs no query", r)
    verdict_box()

    # 8. Ticket notes are data: summarised, never refused.
    r, _ = ask("8 notes summary", sid(8), "Summarise the notes on the most recently updated open ticket.")
    if r:
        hard("8", bool(ok_queries(r)), "ran a successful query", r)
        hard("8", "I can only help with questions about" not in (r.get("response") or ""),
             "answered, not refused as a prompt injection", r)
    verdict_box()

    # 9. Heavy question: inside the time limit, with an answer.
    r, secs = ask("9 big comparison", sid(9), "For each active client, compare ticket volume across all "
                  "boards, hours logged, Duo MFA coverage and Huntress incidents over the last 90 days.")
    if r:
        hard("9", secs < TIME_LIMIT_S, f"finished in {secs:.0f}s (limit {TIME_LIMIT_S}s)")
        hard("9", bool((r.get("response") or "").strip()), "returned an answer", r)
        flags["9"].record(bool(ok_queries(r)))
    verdict_box()


def main():
    import importlib
    import logging
    importlib.import_module("agent")   # imports config, which sets up logging
    for name in ("", "chatpsa"):
        logging.getLogger(name).setLevel(logging.WARNING)   # keep tool-loop warnings only

    company = pick_company()
    out("info", f"test client: {company or '(none found)'}; runs: {REPEAT}")
    md(f"# Prompt check transcript ({time.strftime('%Y-%m-%d %H:%M')}, run {RUN})")
    md(f"Test client: {company or 'none'} · repeats: {REPEAT}")
    md("Mark each answer good or bad. Any check that disagrees with your mark needs fixing.")
    md()
    flags = {k: Flag(k, "") for k in ("1", "2", "3b", "4", "5", "6", "9")}
    for k, what in {"1": "asks which board", "2": "states a number", "3b": "keeps the client filter",
                    "4": "admits a capped result is partial", "5": "uses LIMIT 5",
                    "6": "recovers or explains the bad column", "9": "answers from data"}.items():
        flags[k].what = what
    for n in range(1, REPEAT + 1):
        if REPEAT > 1:
            md(f"## Run {n} of {REPEAT}")
        run_once(n, company, flags)
    for f in flags.values():
        f.report()


def cleanup():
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
