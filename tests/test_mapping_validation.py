"""Mapping saves are validated, single or bulk.

The mappings page now saves manual edits (including the Huntress free-text
ID field) through the bulk endpoint, which used to skip validation entirely.

Run: python3 -m pytest tests/ -q
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

H = {"X-Requested-With": "fetch"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    import db
    path = str(tmp_path / "cw_data.db")
    c = sqlite3.connect(path)
    c.executescript("""
        CREATE TABLE companies (id INTEGER PRIMARY KEY, name TEXT);
        INSERT INTO companies VALUES (100, 'Acme'), (200, 'Grow Medical');
        CREATE TABLE cipp_tenants (tenant_id TEXT, default_domain TEXT);
        INSERT INTO cipp_tenants VALUES ('t-1', 'acme.onmicrosoft.com');
        CREATE TABLE duo_accounts (account_id TEXT PRIMARY KEY, name TEXT);
        INSERT INTO duo_accounts VALUES ('D-EMPTY', 'No users yet');
        CREATE TABLE duo_users (user_id TEXT, duo_account_id TEXT);
        CREATE TABLE customer_map (cw_manage_company_id TEXT PRIMARY KEY, cipp_tenant_id TEXT,
            cove_partner_id TEXT, duo_account_id TEXT, huntress_org_id TEXT,
            threatlocker_org_id TEXT, cw_automate_client_id TEXT,
            mapping_ignored INTEGER DEFAULT 0, updated_at TEXT);
    """)
    c.commit()
    c.close()
    monkeypatch.setattr(db, "DB_PATH", path)
    from app import app
    app.config["TESTING"] = True
    yield app.test_client(), path


def mapped(path, company, column):
    c = sqlite3.connect(path)
    try:
        row = c.execute(f"SELECT {column} FROM customer_map WHERE cw_manage_company_id = ?",
                        (str(company),)).fetchone()
        return row[0] if row else None
    finally:
        c.close()


def bulk(cl, items):
    return cl.post("/api/admin/mappings/bulk", json={"mappings": items}, headers=H)


def test_valid_bulk_edits_are_saved(client):
    cl, path = client
    r = bulk(cl, [{"company_id": 100, "service": "cipp", "target_id": "t-1"}])
    assert r.status_code == 200 and r.get_json()["ok"]
    assert mapped(path, 100, "cipp_tenant_id") == "t-1"


def test_one_bad_item_saves_nothing_and_says_which(client):
    cl, path = client
    r = bulk(cl, [{"company_id": 100, "service": "cipp", "target_id": "t-1"},
                  {"company_id": 200, "service": "cipp", "target_id": "typo-tenant"},
                  {"company_id": 999, "service": "duo", "target_id": "D-EMPTY"}])
    body = r.get_json()
    assert r.status_code == 400 and not body["ok"]
    assert {(e["company_id"], e["error"]) for e in body["errors"]} == {
        ("200", "CIPP tenant not found"), ("999", "Company 999 not found")}
    assert mapped(path, 100, "cipp_tenant_id") is None, "nothing saved when any item fails"


def test_clearing_a_mapping_is_always_allowed(client):
    cl, path = client
    assert bulk(cl, [{"company_id": 100, "service": "cipp", "target_id": "t-1"}]).status_code == 200
    r = bulk(cl, [{"company_id": 100, "service": "cipp", "target_id": ""}])
    assert r.status_code == 200 and mapped(path, 100, "cipp_tenant_id") is None


def test_duo_account_without_users_is_valid(client):
    """The old check looked only in duo_users, rejecting real accounts with
    no users; now that bulk validates, accepting those would have broken."""
    cl, path = client
    r = cl.post("/api/admin/mappings", json={"company_id": 100, "service": "duo",
                                             "target_id": "D-EMPTY"}, headers=H)
    assert r.status_code == 200 and mapped(path, 100, "duo_account_id") == "D-EMPTY"


def test_single_save_still_validates(client):
    cl, _ = client
    r = cl.post("/api/admin/mappings", json={"company_id": 100, "service": "duo",
                                             "target_id": "NOPE"}, headers=H)
    assert r.status_code == 400 and r.get_json()["error"] == "Duo account not found"
