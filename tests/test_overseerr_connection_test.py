"""Connection testing uses real read-only API checks even when provisioning is off."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services.companions.overseerr import OverseerrClient


@pytest.fixture
def api(monkeypatch):
    connection = SimpleNamespace(
        url="https://seerr.example.test",
        api_key=None,
        provision_plex_users=True,
        media_server=SimpleNamespace(server_type="plex"),
    )
    state = {"version": "3.3.0", "settings": {"newPlexLogin": True}, "failure": False}
    session = Mock(spec=["get", "post", "close", "cookies"])
    session.cookies.get.return_value = None

    def get(url, **kwargs):
        if state["failure"]:
            raise OSError("PRIVATE-SECRET")
        return SimpleNamespace(
            ok=True,
            status_code=200,
            json=lambda: (
                {"version": state["version"]}
                if url.endswith("/status")
                else state["settings"]
            ),
        )

    session.get.side_effect = get
    monkeypatch.setattr("app.services.outbound.guarded_session", lambda: session)
    return connection, state, session


def test_missing_url_requires_configuration_without_calls(api):
    connection, _, session = api
    connection.url = ""
    assert OverseerrClient().test_connection(connection)["status"] == "error"
    assert not session.get.called


@pytest.mark.parametrize("enabled", [True, False])
def test_connection_checked_independently_of_provisioning(api, enabled):
    connection, _, session = api
    connection.provision_plex_users = enabled
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "success" and "3.3.0" in result["message"]
    assert (
        session.get.call_count == 2 and not session.post.called and session.close.called
    )


def test_failed_connection_has_no_raw_exception(api, caplog):
    connection, state, session = api
    state["failure"] = True
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "error"
    assert "PRIVATE" not in str(result) + caplog.text
    assert not session.post.called


def test_malformed_status_does_not_pass(api):
    connection, state, _ = api
    state["version"] = "<html>login form</html>"
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "error" and "not with Seerr" in result["message"]


def test_new_plex_login_off_blocks_enabled_provisioning_only(api):
    connection, state, session = api
    state["settings"]["newPlexLogin"] = False
    assert OverseerrClient().test_connection(connection)["status"] == "error"
    connection.provision_plex_users = False
    assert OverseerrClient().test_connection(connection)["status"] == "success"
    assert not session.post.called


def test_selected_platform_mismatch_is_not_success(api):
    connection, state, _ = api
    state["settings"]["mediaServerType"] = 2
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "error" and "platform" in result["message"]


def test_media_server_signin_disabled_is_actionable(api):
    connection, state, _ = api
    state["settings"]["mediaServerLogin"] = False
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "error" and "media-server sign-in" in result["message"]
    connection.provision_plex_users = False
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "success" and "currently disabled" in result["message"]
