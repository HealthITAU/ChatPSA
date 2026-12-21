"""Settings in their own SQLite file (app_settings.db).

Saving a setting failed with "database is locked" while a sync held the
cw_data.db write lock. Settings now live in SETTINGS_DB_PATH, migrated once
from the legacy app_settings table in cw_data.db.

Run: python3 -m pytest tests/ -q
"""
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import db  # noqa: E402
import settings  # noqa: E402


def _make_legacy(path, rows):
    conn = sqlite3.connect(path)
    conn.execute("""CREATE TABLE app_settings (
        key TEXT PRIMARY KEY, value TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT (datetime('now')), updated_by TEXT)""")
    conn.executemany("INSERT INTO app_settings (key, value, updated_by) VALUES (?, ?, ?)", rows)
    conn.commit()
    conn.close()


def _settings_rows(path):
    conn = sqlite3.connect(path)
    try:
        return dict(conn.execute("SELECT key, value FROM app_settings").fetchall())
    finally:
        conn.close()


@pytest.fixture
def paths(tmp_path, monkeypatch):
    legacy = str(tmp_path / "cw_data.db")
    new = str(tmp_path / "app_settings.db")
    monkeypatch.setattr(settings, "DB_PATH", legacy)
    monkeypatch.setattr(settings, "SETTINGS_DB_PATH", new)
    monkeypatch.setattr(settings, "ENV_OVERRIDE", False)
    settings.invalidate_cache()
    yield legacy, new
    settings.invalidate_cache()


# ── Migration ────────────────────────────────────────────────────────────────

def test_migration_copies_every_legacy_row(paths):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x"),
                          ("duo_secret_key", "s3cret", "admin@x")])
    settings.connect_settings_db().close()
    assert _settings_rows(new) == {"app_name": "Acme PSA", "duo_secret_key": "s3cret"}


def test_migration_runs_once_and_never_overwrites_later_saves(paths):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Old name", "admin@x")])
    assert settings.set_setting("app_name", "New name", "admin@x")
    settings.connect_settings_db().close()          # reconnect: must not re-migrate
    assert _settings_rows(new)["app_name"] == "New name"


def test_fresh_install_migrates_nothing_and_seeds_defaults(paths):
    legacy, new = paths
    assert not os.path.exists(legacy)
    db.seed_app_settings()
    rows = _settings_rows(new)
    assert rows["app_name"] == db.CONFIGURABLE_SETTINGS["app_name"]["default"] \
        or rows["app_name"] == os.environ.get("APP_NAME")


def test_seeding_keeps_migrated_admin_values(paths):
    legacy, new = paths
    _make_legacy(legacy, [("claude_max_tokens", "8192", "admin@x")])
    db.seed_app_settings()
    assert _settings_rows(new)["claude_max_tokens"] == "8192"


def test_unreadable_legacy_db_does_not_mark_migration_done(paths, monkeypatch):
    """A transient error must not be read as 'no settings' — that would drop
    every admin-saved value in favour of env defaults."""
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    real = settings._read_legacy_rows
    monkeypatch.setattr(settings, "_read_legacy_rows",
                        lambda: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    with pytest.raises(sqlite3.OperationalError):
        settings.connect_settings_db()
    monkeypatch.setattr(settings, "_read_legacy_rows", real)
    settings.connect_settings_db().close()
    assert _settings_rows(new)["app_name"] == "Acme PSA"


# ── Reading ──────────────────────────────────────────────────────────────────

def test_readers_use_legacy_table_until_migrated(paths):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    assert settings.get_setting("app_name") == "Acme PSA"


def test_readers_never_create_the_settings_file(paths):
    """Sync containers run as root and only read; a root-owned file would
    stop the app (appuser) writing."""
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    settings.get_setting("app_name")
    assert not os.path.exists(new)


def test_readers_switch_to_settings_db_after_migration(paths):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Old name", "admin@x")])
    settings.set_setting("app_name", "New name", "admin@x")
    settings.invalidate_cache()
    assert settings.get_setting("app_name") == "New name"


def test_settings_db_uses_rollback_journal_not_wal(paths):
    settings.connect_settings_db().close()
    conn = sqlite3.connect(paths[1])
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        conn.close()
    assert not os.path.exists(paths[1] + "-wal")


# ── The original bug ─────────────────────────────────────────────────────────

def test_save_succeeds_while_a_sync_holds_the_cw_data_write_lock(paths):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    settings.connect_settings_db().close()           # migrate first
    sync = sqlite3.connect(legacy, isolation_level=None)
    sync.execute("PRAGMA journal_mode=WAL")
    sync.execute("BEGIN IMMEDIATE")                  # a sync mid-write
    try:
        assert settings.set_setting("helpdesk_board", "Help Desk", "admin@x")
    finally:
        sync.execute("ROLLBACK")
        sync.close()
    assert _settings_rows(new)["helpdesk_board"] == "Help Desk"


def test_rotating_azure_secret_keeps_the_previous_value(paths):
    settings.set_setting("azure_client_secret", "old-secret", "admin@x")
    settings.set_setting("azure_client_secret", "new-secret", "admin@x")
    rows = _settings_rows(paths[1])
    assert rows["azure_client_secret"] == "new-secret"
    assert rows["azure_client_secret_previous"] == "old-secret"
