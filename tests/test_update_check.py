"""Update check: tells admins when a newer release is on GitHub.

Run: python3 -m pytest tests/ -q
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import update_check as uc  # noqa: E402


@pytest.fixture
def github(monkeypatch):
    """Fake GitHub: set .tag / .fail; counts calls."""
    state = types.SimpleNamespace(tag="v1.3", fail=False, calls=0,
                                  url="https://github.com/HealthITAU/ChatPSA/releases/tag/v1.3")

    def fake_get(url, headers=None, timeout=None):
        state.calls += 1
        state.last_url = url
        if state.fail:
            raise uc.requests.ConnectionError("no network")
        r = types.SimpleNamespace(json=lambda: {"tag_name": state.tag, "html_url": state.url})
        r.raise_for_status = lambda: None
        return r
    monkeypatch.setattr(uc.requests, "get", fake_get)
    settings = {"update_check": "true"}
    monkeypatch.setattr(uc, "get_setting", lambda k, d=None: settings.get(k, d))
    state.settings = settings
    uc.clear_cache()
    yield state
    uc.clear_cache()


@pytest.mark.parametrize("latest,current,newer", [
    ("v1.3", "v1.2", True), ("v1.10", "v1.9", True), ("1.2.1", "v1.2", True),
    ("v1.2", "v1.2", False), ("v1.2.0", "v1.2", False), ("v1.1", "v1.2", False),
    ("nightly", "v1.2", False)])
def test_version_comparison(latest, current, newer):
    assert uc.is_newer(latest, current) is newer


def test_newer_release_is_reported(github):
    r = uc.check_for_update("v1.2")
    assert r["available"] and r["latest"] == "v1.3" and r["url"].endswith("/v1.3")
    assert github.last_url == "https://api.github.com/repos/HealthITAU/ChatPSA/releases/latest"


def test_same_version_is_not_reported(github):
    github.tag = "v1.2"
    assert uc.check_for_update("v1.2")["available"] is False


def test_github_is_asked_once_then_cached(github):
    uc.check_for_update("v1.2")
    uc.check_for_update("v1.2")
    assert github.calls == 1


def test_failure_is_quiet_and_cached_briefly(github, monkeypatch):
    github.fail = True
    r = uc.check_for_update("v1.2")
    assert r["available"] is False and r["error"]
    uc.check_for_update("v1.2")
    assert github.calls == 1, "no retry storm while GitHub is unreachable"
    monkeypatch.setattr(uc, "RETRY_AFTER_FAILURE_S", -1)   # retry window over
    uc.clear_cache()
    github.fail = False
    assert uc.check_for_update("v1.2")["available"]


def test_turned_off_means_no_request(github):
    github.settings["update_check"] = "false"
    r = uc.check_for_update("v1.2")
    assert r["enabled"] is False and github.calls == 0


def test_off_by_default(github):
    """Nothing contacts GitHub unless an admin turns the check on."""
    del github.settings["update_check"]
    r = uc.check_for_update("v1.2")
    assert r["enabled"] is False and github.calls == 0
    import db
    assert db.CONFIGURABLE_SETTINGS["update_check"]["default"] == "false"


def test_non_github_release_link_is_not_passed_on(github):
    github.url = "https://evil.example/download"
    assert uc.check_for_update("v1.2")["url"] == "https://github.com/HealthITAU/ChatPSA/releases"


def test_endpoint_reports_against_the_changelog_version(github):
    import json
    from app import app
    app.config["TESTING"] = True
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    current = "v" + json.load(open(os.path.join(root, "changelog.json")))[0]["version"]
    body = app.test_client().get("/api/admin/update-status").get_json()   # turned on by the fixture
    assert body["current"] == current
