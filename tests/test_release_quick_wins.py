"""Small release fixes: secure cookie default (#5), POST logout (#13), chat-loop
hardening, schema cache, interrupted-sync sweep, notes sync skipping a bad ticket.

Run: python3 -m pytest tests/ -q
"""
import os
import sqlite3
import subprocess
import sys
import types

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


# ── #5 secure cookie by default ──────────────────────────────────────────────

def _cookie_secure(tmp_path, value=None):
    env = {**os.environ, "CW_DB_PATH": str(tmp_path / "cw.db"), "ANTHROPIC_API_KEY": "x"}
    env.pop("SESSION_COOKIE_SECURE", None)
    for var in ("AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "AZURE_TENANT_ID"):
        env.pop(var, None)
    if value is not None:
        env["SESSION_COOKIE_SECURE"] = value
    out = subprocess.run([sys.executable, "-c",
                          "from app import app; print(app.config['SESSION_COOKIE_SECURE'])"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    return out.stdout.strip().splitlines()[-1]


def test_cookie_is_secure_by_default_even_without_azure_in_env(tmp_path):
    """It followed AZURE_ENABLED (.env only), so credentials set in the Admin
    UI left the cookie insecure."""
    assert _cookie_secure(tmp_path) == "True"


def test_cookie_can_be_relaxed_for_local_http(tmp_path):
    assert _cookie_secure(tmp_path, "false") == "False"


# ── #13 logout is a POST behind the CSRF header check ────────────────────────

@pytest.fixture
def client():
    from app import app
    app.config["TESTING"] = True
    return app.test_client()


def test_get_logout_no_longer_logs_out(client):
    with client.session_transaction() as s:
        s["user"] = {"email": "a@b"}
    r = client.get("/logout")
    assert r.status_code == 302
    with client.session_transaction() as s:
        assert "user" in s, "a GET (e.g. an <img> on another site) must not log users out"


def test_post_logout_without_the_csrf_header_is_refused(client):
    assert client.post("/api/logout").status_code == 403


def test_post_logout_clears_the_session(client):
    with client.session_transaction() as s:
        s["user"] = {"email": "a@b"}
    r = client.post("/api/logout", headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200 and r.get_json()["redirect"]
    with client.session_transaction() as s:
        assert "user" not in s


# ── Chat-loop hardening ──────────────────────────────────────────────────────

def test_empty_message_content_is_replaced_not_sent(monkeypatch):
    import agent
    sent = {}

    class Client:
        class messages:
            @staticmethod
            def create(**kw):
                sent.update(kw)
                return "ok"
    agent._claude_call(Client, "sys", [{"role": "user", "content": "hi"},
                                       {"role": "assistant", "content": ""},
                                       {"role": "user", "content": []}])
    assert [m["content"] for m in sent["messages"]] == ["hi", "(no content)", "(no content)"]


def test_usage_logging_failure_does_not_break_the_answer(client, monkeypatch):
    import db
    import routes
    monkeypatch.setattr(routes, "chat", lambda *a, **k: {"response": "42 open tickets", "queries": []})
    monkeypatch.setattr(db, "log_usage", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    r = client.post("/api/chat", json={"message": "how many?"}, headers={"X-Requested-With": "fetch"})
    assert r.status_code == 200 and r.get_json()["response"] == "42 open tickets"


# ── Schema cache ─────────────────────────────────────────────────────────────

def test_schema_and_samples_are_cached(tmp_path, monkeypatch):
    import db
    path = str(tmp_path / "cw.db")
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE tickets (id INTEGER, status_name TEXT)")
    c.commit()
    c.close()
    monkeypatch.setattr(db, "DB_PATH", path)
    db.get_schema_description.cache_clear()
    db.get_sample_data.cache_clear()
    calls = []
    real = db.get_db
    monkeypatch.setattr(db, "get_db", lambda: calls.append(1) or real())
    first = db.get_schema_description()
    assert "tickets" in first
    assert db.get_schema_description() == first and len(calls) == 1, "second call served from cache"
    db.get_schema_description.cache_clear()
    db.get_schema_description()
    assert len(calls) == 2


def test_missing_database_is_not_cached(tmp_path, monkeypatch):
    import db
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "missing.db"))
    db.get_schema_description.cache_clear()
    assert db.get_schema_description().startswith("No database found")
    c = sqlite3.connect(str(tmp_path / "missing.db"))
    c.execute("CREATE TABLE tickets (id INTEGER)")
    c.commit()
    c.close()
    assert "tickets" in db.get_schema_description(), "appears as soon as the DB exists"
    db.get_schema_description.cache_clear()


# ── Interrupted-sync sweep ───────────────────────────────────────────────────

def test_new_run_closes_out_rows_left_running_by_a_crashed_run(monkeypatch):
    import sync_state
    monkeypatch.setattr(sync_state, "_swept_sources", set())
    conn = sqlite3.connect(":memory:")
    sync_state.init_sync_state(conn)
    conn.executemany("INSERT INTO sync_state (source, entity, last_status) VALUES (?,?,?)",
                     [("cipp", "cipp_policies", "running"), ("cipp", "cipp_tenants", "ok"),
                      ("cw", "tickets", "running")])
    sync_state.record_started(conn, "cipp", "cipp_tenants")
    rows = dict(((s, e), st) for s, e, st in conn.execute("SELECT source, entity, last_status FROM sync_state"))
    assert rows[("cipp", "cipp_policies")] == "interrupted", "stuck row closed out, not as a failure"
    assert rows[("cipp", "cipp_tenants")] == "running", "this run's own entity"
    assert rows[("cw", "tickets")] == "running", "other sources untouched"



def test_rows_marked_error_by_the_first_sweep_become_interrupted(monkeypatch):
    """The first version marked them 'error', leaving CIPP permanently red
    while policy sync is switched off."""
    import sync_state
    monkeypatch.setattr(sync_state, "_swept_sources", set())
    conn = sqlite3.connect(":memory:")
    sync_state.init_sync_state(conn)
    conn.executemany("INSERT INTO sync_state (source, entity, last_status, last_error) VALUES (?,?,?,?)",
                     [("cipp", "cipp_policies", "error", "Interrupted: an earlier run did not finish"),
                      ("cipp", "cipp_tenants", "error", "ListTenants failed: 401")])
    sync_state.record_started(conn, "cipp", "cipp_licenses")
    rows = dict(conn.execute("SELECT entity, last_status FROM sync_state WHERE source='cipp'"))
    assert rows["cipp_policies"] == "interrupted"
    assert rows["cipp_tenants"] == "error", "real failures are left alone"

def test_sweep_runs_once_per_process(monkeypatch):
    """Later entities in the same run must not mark this run's own rows."""
    import sync_state
    monkeypatch.setattr(sync_state, "_swept_sources", set())
    conn = sqlite3.connect(":memory:")
    sync_state.init_sync_state(conn)
    sync_state.record_started(conn, "cipp", "cipp_tenants")
    sync_state.record_started(conn, "cipp", "cipp_licenses")
    statuses = [r[0] for r in conn.execute("SELECT last_status FROM sync_state")]
    assert statuses == ["running", "running"]


# ── Notes sync skips a failing ticket ────────────────────────────────────────

def _notes_db(tmp_path, n):
    from datetime import datetime, timezone
    import sync_cw_data as cw
    conn = cw.init_db(str(tmp_path / "cw.db"))
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn.executemany("INSERT INTO tickets (id, date_entered) VALUES (?, ?)",
                     [(i, today) for i in range(1, n + 1)])
    conn.commit()
    return cw, conn, today


def test_one_failing_ticket_is_skipped(tmp_path, monkeypatch):
    cw, conn, today = _notes_db(tmp_path, 3)

    def fake(config, endpoint, params=None, **kw):
        tid = int(endpoint.split("/")[2])
        if tid == 2:
            raise RuntimeError("404 Not Found")
        return [{"id": tid, "text": "n", "dateCreated": today}]
    monkeypatch.setattr(cw, "api_get", fake)
    total, synced = cw.sync_ticket_notes({}, conn)
    assert synced and total == 2


def test_repeated_failures_stop_the_run(tmp_path, monkeypatch):
    tickets = 15
    cw, conn, _ = _notes_db(tmp_path, tickets)
    calls = []
    monkeypatch.setattr(cw, "api_get", lambda *a, **k: calls.append(1) or (_ for _ in ()).throw(RuntimeError("503")))
    with pytest.raises(RuntimeError, match="in a row"):
        cw.sync_ticket_notes({}, conn)
    assert len(calls) == cw.NOTES_MAX_CONSECUTIVE_FAILURES < tickets
