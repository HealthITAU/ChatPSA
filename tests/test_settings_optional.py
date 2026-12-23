"""Optional secrets must not make an integration card show "Not configured"."""
import db


def test_previous_client_secret_is_optional():
    assert db.CONFIGURABLE_SETTINGS["azure_client_secret_previous"].get("optional") is True


def test_required_auth_secret_is_not_optional():
    assert not db.CONFIGURABLE_SETTINGS["azure_client_secret"].get("optional")
