"""Syncs must not hold the cw_data.db write lock across network calls.

The Duo sync wrote to duo_accounts and then called the Duo API with that
transaction still open, for each of 121 accounts. For the whole ~90s run no
other process could write: app startup crash-looped on
init_timeline_tables() and Admin → Settings saves failed. Huntress, the CW
agreement additions and the per-tenant CIPP loops had the same shape.

Each test stands in for the API with a probe that tries to take the write
lock from a second connection, as the app would, while the "network call"
is in progress.

Run: python3 -m pytest tests/ -q
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def can_write(db_path):
    """True if another connection can take the write lock right now."""
    other = sqlite3.connect(db_path, timeout=0.2, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        other.close()


@pytest.fixture
def db_path(tmp_path):
    """A cw_data.db with the ConnectWise schema (sync_log etc.), in WAL mode."""
    import sync_cw_data as cw
    path = str(tmp_path / "cw_data.db")
    cw.init_db(path).close()
    return path


# ── Duo ──────────────────────────────────────────────────────────────────────

def test_duo_releases_the_lock_during_each_account_fetch(db_path, monkeypatch):
    import sync_duo_data as duo
    probes = []

    def fake_fetch(child_host, account_id, ikey, skey):
        probes.append(can_write(db_path))
        return [{"user_id": f"u-{account_id}", "username": "x", "is_enrolled": True}]

    monkeypatch.setattr(duo, "_load_credentials", lambda: ("ik", "sk", "host"))
    monkeypatch.setattr(duo, "list_child_accounts", lambda *a: [
        {"account_id": f"A{i}", "name": f"Client {i}", "api_hostname": "h"} for i in range(3)])
    monkeypatch.setattr(duo, "fetch_all_users", fake_fetch)
    monkeypatch.setattr(sys, "argv", ["sync_duo_data.py", "--db", db_path])
    duo.main()
    assert probes == [True, True, True]


def test_duo_failed_account_does_not_commit_a_half_replacement(db_path, monkeypatch):
    """Users are deleted then re-inserted per account; if the insert fails, the
    delete must not be committed by the next account's commit."""
    import sync_duo_data as duo
    calls = {"n": 0}

    def fake_fetch(child_host, account_id, ikey, skey):
        calls["n"] += 1
        return [{"user_id": f"u-{account_id}", "username": "x"}]

    def flaky_upsert(conn, users, account_id):
        conn.execute("DELETE FROM duo_users WHERE duo_account_id = ?", (account_id,))
        if account_id == "A0":
            raise RuntimeError("boom")
        return real_upsert(conn, users, account_id)

    real_upsert = duo.upsert_users
    monkeypatch.setattr(duo, "_load_credentials", lambda: ("ik", "sk", "host"))
    monkeypatch.setattr(duo, "list_child_accounts", lambda *a: [
        {"account_id": f"A{i}", "name": f"Client {i}", "api_hostname": "h"} for i in range(2)])
    monkeypatch.setattr(duo, "fetch_all_users", fake_fetch)
    monkeypatch.setattr(sys, "argv", ["sync_duo_data.py", "--db", db_path])

    duo.main()                                          # healthy run
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT OR REPLACE INTO duo_users (user_id, duo_account_id, username) "
                 "VALUES ('keep-me', 'A0', 'existing')")
    conn.commit()
    conn.close()

    monkeypatch.setattr(duo, "upsert_users", flaky_upsert)
    with pytest.raises(SystemExit):                     # main() exits 2 when an account fails
        duo.main()                                      # A0 fails mid-replacement
    conn = sqlite3.connect(db_path)
    kept = conn.execute("SELECT COUNT(*) FROM duo_users WHERE duo_account_id='A0'").fetchone()[0]
    conn.close()
    assert kept >= 1, "A0's existing users were deleted by a failed sync"


# ── Huntress ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fn_name,result_key", [("sync_agents", "agents"),
                                                ("sync_incidents", "incident_reports")])
def test_huntress_releases_the_lock_during_each_org_fetch(db_path, monkeypatch, fn_name, result_key):
    import sync_huntress_data as hun
    conn = sqlite3.connect(db_path, timeout=30)
    hun.init_huntress_tables(conn)
    probes = []

    def fake_fetch(path, auth, key, extra_params=None, **kw):
        probes.append(can_write(db_path))
        return [{"id": len(probes)}]

    monkeypatch.setattr(hun, "fetch_paginated", fake_fetch)
    getattr(hun, fn_name)(conn, "auth", [{"id": 1, "name": "A"}, {"id": 2, "name": "B"},
                                         {"id": 3, "name": "C"}])
    conn.close()
    assert probes == [True, True, True]


# ── ConnectWise agreement additions ──────────────────────────────────────────

def test_cw_agreements_release_the_lock_before_each_additions_fetch(db_path, monkeypatch):
    import sync_cw_data as cw
    conn = cw.init_db(db_path)
    probes = []

    def fake_api_get(config, endpoint, params=None, **kw):
        if endpoint == "finance/agreements":
            return [{"id": i, "name": f"Agreement {i}", "company": {"id": 1, "name": "Acme"}}
                    for i in range(1, 4)]
        probes.append(can_write(db_path))      # an additions call
        return []

    monkeypatch.setattr(cw, "api_get", fake_api_get)
    cw.sync_agreements({}, conn)
    conn.close()
    assert probes == [True, True, True]



def test_cw_ticket_notes_release_the_lock_before_each_ticket_fetch(db_path, monkeypatch):
    """One API call per ticket from the last 90 days, every hourly sync: the
    largest source of long lock holds. Notes must still all be stored."""
    from datetime import datetime, timezone
    import sync_cw_data as cw
    conn = cw.init_db(db_path)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    conn.executemany("INSERT INTO tickets (id, date_entered) VALUES (?, ?)",
                     [(i, today) for i in (101, 102, 103)])
    conn.commit()
    probes = []

    def fake_api_get(config, endpoint, params=None, **kw):
        probes.append(can_write(db_path))
        tid = int(endpoint.split("/")[2])
        return [{"id": tid * 10 + k, "text": "note", "dateCreated": today} for k in range(2)]

    monkeypatch.setattr(cw, "api_get", fake_api_get)
    total, synced = cw.sync_ticket_notes({}, conn)
    stored = conn.execute("SELECT COUNT(*) FROM ticket_notes").fetchone()[0]
    conn.close()
    assert probes == [True, True, True]
    assert synced and total == 6 and stored == 6

# ── CIPP licenses ────────────────────────────────────────────────────────────

def test_cipp_licenses_release_the_lock_during_each_tenant_fetch(db_path, monkeypatch):
    import sync_cipp_data as cipp
    conn = cipp.get_db(db_path)
    conn.executemany("INSERT INTO cipp_tenants (tenant_id, display_name) VALUES (?, ?)",
                     [(f"t{i}", f"Tenant {i}") for i in range(3)])
    conn.commit()
    probes = []

    def fake_api_get(config, endpoint, params=None, **kw):
        probes.append(can_write(db_path))
        return [{"skuId": f"sku-{len(probes)}", "License": "E3",
                 "CountUsed": "1", "TotalLicenses": "2"}]

    monkeypatch.setattr(cipp, "api_get", fake_api_get)
    cipp.sync_licenses({}, conn)
    conn.close()
    assert probes == [True, True, True]


# ── App startup ──────────────────────────────────────────────────────────────

def test_startup_table_check_gives_up_quickly_when_locked(db_path, monkeypatch):
    """app.py calls this with a bounded wait so a locked DB can't push worker
    boot past gunicorn's 120s timeout; it raises, and app.py logs and goes on."""
    import time
    import db
    monkeypatch.setattr(db, "DB_PATH", db_path)
    holder = sqlite3.connect(db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    try:
        started = time.monotonic()
        with pytest.raises(sqlite3.OperationalError):
            db.init_timeline_tables(attempts=2, lock_timeout=0.2)
        assert time.monotonic() - started < 10
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    db.init_timeline_tables(attempts=2, lock_timeout=0.2)   # free again: succeeds
