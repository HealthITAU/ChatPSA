"""CIPP scope: configurable, shared by sync and Test Connection, explained on 401.

A recreated CIPP integration used a separate API app (d3ebe90d…) from the
API client (4a1dd5df…). ChatPSA assumed "{client_id}/.default", so every call
got a 401 from CIPP's Azure front door, before CIPP's code ran (nothing in the
Logbook). Test Connection also hard-coded that scope and ignored CIPP_SCOPE,
so it kept failing after the sync's scope was fixed.

Run: python3 -m pytest tests/ -q
"""
import os
import sys
import types

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sync_cipp_data as cipp  # noqa: E402

CLIENT = "4a1dd5df-a36b-4bea-944d-23cc1700f43f"
API_APP = "d3ebe90d-3336-4911-8188-d82bd364e8bb"


def fake_settings(monkeypatch, **values):
    base = {"cipp_api_url": "https://cipp.example/api", "cipp_client_id": CLIENT,
            "cipp_client_secret": "s", "cipp_tenant_id": "tid", "cipp_token_url": "",
            "cipp_scope": ""}
    base.update(values)
    import settings
    monkeypatch.setattr(settings, "get_setting", lambda key, default=None: base.get(key, ""))
    for var in ("CIPP_SCOPE", "CIPP_API_URL", "CIPP_CLIENT_ID", "CIPP_CLIENT_SECRET",
                "CIPP_TENANT_ID", "CIPP_TOKEN_URL"):
        monkeypatch.delenv(var, raising=False)


def resp(status, headers=None, json_body=None, text=""):
    r = types.SimpleNamespace(status_code=status, headers=headers or {}, text=text)
    r.json = lambda: json_body

    def raise_for_status():
        if status >= 400:
            import requests
            raise requests.HTTPError(f"{status} Error")
    r.raise_for_status = raise_for_status
    return r


REJECTED = {"WWW-Authenticate": f'Bearer realm="cipp" resource_id="{API_APP}"'}


# ── Config resolution ────────────────────────────────────────────────────────

def test_scope_defaults_to_client_id(monkeypatch):
    fake_settings(monkeypatch)
    cfg, missing = cipp.resolve_config()
    assert cfg["scope"] == f"{CLIENT}/.default" and missing == []


def test_scope_setting_wins(monkeypatch):
    fake_settings(monkeypatch, cipp_scope=f"{API_APP}/.default")
    assert cipp.resolve_config()[0]["scope"] == f"{API_APP}/.default"


def test_scope_env_var_still_works(monkeypatch):
    fake_settings(monkeypatch)
    monkeypatch.setenv("CIPP_SCOPE", f"{API_APP}/.default")
    assert cipp.resolve_config()[0]["scope"] == f"{API_APP}/.default"


def test_missing_settings_are_reported_not_exited(monkeypatch):
    """The web app must get a message, not a SystemExit."""
    fake_settings(monkeypatch, cipp_client_secret="")
    _, missing = cipp.resolve_config()
    assert missing == ["CIPP_CLIENT_SECRET"]


def test_load_config_still_exits_for_the_sync(monkeypatch):
    fake_settings(monkeypatch, cipp_api_url="")
    with pytest.raises(SystemExit):
        cipp.load_config()


# ── 401 explanation ──────────────────────────────────────────────────────────

def test_auth_hint_names_the_expected_scope():
    hint = cipp.auth_hint(resp(401, REJECTED), {"scope": f"{CLIENT}/.default"})
    assert f"{API_APP}/.default" in hint


def test_no_hint_when_scope_already_targets_that_app():
    assert cipp.auth_hint(resp(401, REJECTED), {"scope": f"{API_APP}/.default"}) == ""


def test_no_hint_without_the_header():
    assert cipp.auth_hint(resp(401), {"scope": f"{CLIENT}/.default"}) == ""


def test_sync_fails_fast_on_401_with_the_hint(monkeypatch):
    calls = []
    monkeypatch.setattr(cipp, "get_token", lambda cfg: "tok")
    monkeypatch.setattr(cipp.requests, "get", lambda *a, **k: calls.append(1) or resp(401, REJECTED))
    monkeypatch.setattr(cipp.time, "sleep", lambda s: None)
    with pytest.raises(RuntimeError, match=API_APP):
        cipp.api_get({"api_url": "https://cipp.example/api", "scope": f"{CLIENT}/.default"},
                     "ListTenants")
    assert len(calls) == 1, "retrying cannot fix an auth rejection"


# ── Test Connection uses the same settings as the sync ───────────────────────

@pytest.fixture
def test_connection(monkeypatch):
    import requests
    import routes
    from app import app
    view = routes.api_admin_test_connection
    while hasattr(view, "__wrapped__"):
        view = view.__wrapped__
    sent = {}

    def run(token_resp, tenants_resp, **settings_values):
        fake_settings(monkeypatch, **settings_values)
        monkeypatch.setattr(requests, "post", lambda url, data=None, **k: sent.update(data) or token_resp)
        monkeypatch.setattr(requests, "get", lambda *a, **k: tenants_resp)
        with app.test_request_context("/api/admin/test-connection", method="POST",
                                      json={"service": "cipp"}):
            out = view()
            return (out[0] if isinstance(out, tuple) else out).get_json(), sent
    return run


def test_test_connection_uses_the_configured_scope(test_connection):
    body, sent = test_connection(resp(200, json_body={"access_token": "t"}),
                                 resp(200, json_body=[{"t": 1}, {"t": 2}]),
                                 cipp_scope=f"{API_APP}/.default")
    assert sent["scope"] == f"{API_APP}/.default"
    assert body["ok"] and "2 tenant" in body["message"]


def test_test_connection_401_says_which_scope_cipp_expects(test_connection):
    body, _ = test_connection(resp(200, json_body={"access_token": "t"}), resp(401, REJECTED))
    assert not body["ok"] and f"{API_APP}/.default" in body["message"]


def test_test_connection_shows_the_entra_error_for_a_bad_scope(test_connection):
    body, _ = test_connection(
        resp(400, json_body={"error": "invalid_resource",
                             "error_description": "AADSTS500011: The resource principal named api://x was not found."}),
        None, cipp_scope="api://x/.default")
    assert not body["ok"] and "AADSTS500011" in body["message"] and "api://x/.default" in body["message"]
