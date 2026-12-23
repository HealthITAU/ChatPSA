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
    monkeypatch.setattr(settings, "_legacy_reconciled", False)
    for var in ("ENV_OVERRIDE", "APP_NAME", "HELPDESK_BOARD", "AZURE_CLIENT_SECRET"):
        monkeypatch.delenv(var, raising=False)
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


def new_process(monkeypatch):
    """Simulate a fresh process (app restart): per-process state reset."""
    monkeypatch.setattr(settings, "_legacy_reconciled", False)
    settings.invalidate_cache()


# ── First boot ───────────────────────────────────────────────────────────────

def test_fresh_install_seeds_defaults_on_first_boot(paths):
    """On main this did nothing: seeding needed cw_data.db, which the sync
    creates later, so defaults only landed on the second boot."""
    legacy, new = paths
    assert not os.path.exists(legacy)
    db.seed_app_settings()
    rows = _settings_rows(new)
    assert rows["app_name"] == "ChatPSA"
    assert "azure_client_secret" not in rows, "empty secrets are not seeded"


def test_first_boot_seeds_from_env(paths, monkeypatch):
    monkeypatch.setenv("APP_NAME", "Health IT PSA")
    db.seed_app_settings()
    assert _settings_rows(paths[1])["app_name"] == "Health IT PSA"


def test_env_change_after_first_boot_does_not_override_saved_value(paths, monkeypatch):
    """Normal mode: env only seeds. Existing, documented behaviour — kept."""
    db.seed_app_settings()
    settings.set_setting("app_name", "Set in UI", "admin@x")
    monkeypatch.setenv("APP_NAME", "Changed in .env")
    db.seed_app_settings()
    assert _settings_rows(paths[1])["app_name"] == "Set in UI"


def test_sync_container_before_app_boot_reads_env(paths, monkeypatch):
    """Sync containers can start first: no files yet, so env/defaults apply."""
    monkeypatch.setenv("HELPDESK_BOARD", "Service Desk")
    assert settings.get_setting("helpdesk_board") == "Service Desk"
    assert settings.get_setting("app_name") == "ChatPSA"


def test_cw_data_without_legacy_table_migrates_nothing(paths):
    """The sync may create cw_data.db before the app; it has no app_settings."""
    legacy, new = paths
    sqlite3.connect(legacy).close()
    settings.connect_settings_db().close()
    assert _settings_rows(new) == {}


def test_seeding_refreshes_this_process_cache(paths, monkeypatch):
    """app.py reads settings during other setup before seeding; the cache must
    be dropped after seeding so this process sees the seeded values at once."""
    calls = []
    monkeypatch.setattr(settings, "invalidate_cache", lambda: calls.append(1))
    db.seed_app_settings()
    assert calls, "seed_app_settings must invalidate the settings cache"


def test_concurrent_first_boot_workers_both_succeed(paths):
    """gunicorn runs two workers, each seeding at import."""
    import threading
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    errors = []

    def boot():
        try:
            db.seed_app_settings()
            settings.set_setting("helpdesk_board", "Help Desk", "admin@x")
        except Exception as e:      # pragma: no cover - surfaced below
            errors.append(e)
    threads = [threading.Thread(target=boot) for _ in range(4)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert errors == []
    assert _settings_rows(new)["app_name"] == "Acme PSA"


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


# ── ENV_OVERRIDE ─────────────────────────────────────────────────────────────

@pytest.fixture
def env_override(paths, monkeypatch):
    monkeypatch.setenv("ENV_OVERRIDE", "true")
    monkeypatch.setattr(settings, "ENV_OVERRIDE", True)
    return paths


def test_env_override_beats_migrated_admin_value(env_override, monkeypatch):
    legacy, new = env_override
    _make_legacy(legacy, [("app_name", "Set in UI", "admin@x")])
    monkeypatch.setenv("APP_NAME", "From env")
    db.seed_app_settings()
    assert _settings_rows(new)["app_name"] == "From env"
    assert settings.get_setting("app_name") == "From env"


def test_env_override_keeps_db_value_when_var_missing(env_override):
    legacy, new = env_override
    _make_legacy(legacy, [("app_name", "Set in UI", "admin@x")])
    db.seed_app_settings()
    assert settings.get_setting("app_name") == "Set in UI"


def test_env_override_empty_var_clears_the_setting(env_override, monkeypatch):
    legacy, new = env_override
    _make_legacy(legacy, [("helpdesk_board", "Help Desk", "admin@x")])
    monkeypatch.setenv("HELPDESK_BOARD", "")
    db.seed_app_settings()
    assert _settings_rows(new)["helpdesk_board"] == ""


def test_env_override_refuses_ui_saves(env_override):
    assert settings.set_setting("app_name", "Nope", "admin@x") is False


def test_emergency_recovery_secret_survives_removing_env_override(env_override, monkeypatch):
    """docs/authentication.md: set the new secret with ENV_OVERRIDE, restart,
    then remove ENV_OVERRIDE. The secret must still be in the DB afterwards."""
    monkeypatch.setenv("AZURE_CLIENT_SECRET", "new-secret")
    db.seed_app_settings()
    monkeypatch.delenv("AZURE_CLIENT_SECRET")
    monkeypatch.delenv("ENV_OVERRIDE")
    monkeypatch.setattr(settings, "ENV_OVERRIDE", False)
    new_process(monkeypatch)
    db.seed_app_settings()
    assert settings.get_setting("azure_client_secret") == "new-secret"


def test_env_override_seed_failure_is_logged_as_error(env_override, monkeypatch, caplog):
    monkeypatch.setattr(settings, "connect_settings_db",
                        lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")))
    with caplog.at_level("ERROR"):
        db.seed_app_settings()
    assert any("NOT saved" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


# ── Rollback, then upgrade again ─────────────────────────────────────────────

def _legacy_update(path, key, value, when):
    conn = sqlite3.connect(path)
    conn.execute("UPDATE app_settings SET value = ?, updated_at = ? WHERE key = ?",
                 (value, when, key))
    conn.commit()
    conn.close()


def test_setting_changed_while_rolled_back_survives_reupgrade(paths, monkeypatch):
    legacy, new = paths
    _make_legacy(legacy, [("azure_client_secret", "old-secret", "admin@x")])
    settings.connect_settings_db().close()                 # upgrade: migrated
    # rolled back to main; admin rotates the secret there (legacy table)
    _legacy_update(legacy, "azure_client_secret", "rotated-on-main", "2999-01-01 00:00:00")
    new_process(monkeypatch)                               # upgrade again
    db.seed_app_settings()
    assert _settings_rows(new)["azure_client_secret"] == "rotated-on-main"


def test_stale_legacy_value_never_overwrites_a_newer_save(paths, monkeypatch):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Old name", "admin@x")])
    settings.connect_settings_db().close()
    settings.set_setting("app_name", "Saved after upgrade", "admin@x")
    new_process(monkeypatch)
    db.seed_app_settings()
    assert _settings_rows(new)["app_name"] == "Saved after upgrade"


def test_unreadable_legacy_after_migration_does_not_block_saves(paths, monkeypatch):
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    settings.connect_settings_db().close()
    new_process(monkeypatch)
    monkeypatch.setattr(settings, "_read_legacy_rows",
                        lambda: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")))
    assert settings.set_setting("app_name", "Still saves", "admin@x")



def test_first_read_uses_the_db_even_just_after_boot(paths):
    """The cache started at monotonic 0, so a process within 30s of host boot
    skipped the DB on its first reads and silently used env/defaults. Runs a
    fresh interpreter so the module's real starting state is tested."""
    import subprocess
    legacy, new = paths
    _make_legacy(legacy, [("app_name", "Acme PSA", "admin@x")])
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = ("import time; time.monotonic = lambda: 5.0\n"
            "import settings; print(settings.get_setting('app_name'))")
    env = {**os.environ, "CW_DB_PATH": legacy, "SETTINGS_DB_PATH": new}
    env.pop("APP_NAME", None)
    out = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.strip().splitlines()[-1] == "Acme PSA", out.stderr
