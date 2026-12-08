"""Administrator diagnostics are safe, read-only, and isolated to one server."""

import re
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest

from app.models import EmbyConnectOnboarding, Invitation, MediaServer
from app.services.emby_connect import ConnectAPIError
from app.services.emby_diagnostics import (
    probe_server,
    safe_description,
    stage_description,
)


@pytest.fixture
def diagnostic_setup(admin_client, session, monkeypatch):
    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="http://PRIVATE-HOST.invalid",
        api_key="PRIVATE-API-KEY",
    )
    invite = Invitation(code="DIAG1", server=server, emby_account_mode="connect")
    session.add(invite)
    session.flush()
    attempt = EmbyConnectOnboarding(
        invitation_id=invite.id,
        server_id=server.id,
        slot="single",
        owner_hash="owner",
        username="family",
        email="family@example.com",
        connect_email="connect@example.com",
        state="preflight_failed",
        diagnostic_stage="preflight",
        diagnostic_code="http",
        diagnostic_http_status=401,
        diagnostic_at=datetime(2026, 12, 8, 10, tzinfo=UTC),
        last_checked_at=datetime(2026, 12, 8, 10, tzinfo=UTC),
    )
    session.add(attempt)
    session.commit()
    fake = Mock()
    factory = Mock(return_value=fake)
    transport = Mock(return_value=[{"Id": "ADMIN-ID", "SECRET": "PRIVATE-RESPONSE"}])
    monkeypatch.setattr("app.services.emby_diagnostics.EmbyClient", factory)
    monkeypatch.setattr("app.services.emby_diagnostics.connect_request", transport)
    return invite, attempt, fake, factory, transport


def path(invite):
    return f"/invitation/{invite.id}/emby-diagnostics"


def snapshot(row):
    return {col.name: getattr(row, col.name) for col in row.__table__.columns}


def test_panel_is_local_only_and_shows_safe_saved_failure(
    admin_client, diagnostic_setup
):
    invite, attempt, _fake, factory, transport = diagnostic_setup
    response = admin_client.get(path(invite))
    assert response.status_code == 200
    assert f"EC-{attempt.id}" in response.text
    assert "preflight_failed" in response.text and "HTTP 401" in response.text
    assert "Checking the Emby connection" in response.text
    assert "Emby denied access" in response.text
    assert (
        "Last setup check" in response.text and "Check Emby connection" in response.text
    )
    assert "PRIVATE" not in response.text
    factory.assert_not_called()
    transport.assert_not_called()


def test_probe_only_gets_users_on_current_target_and_preserves_every_field(
    admin_client, diagnostic_setup, session
):
    invite, attempt, fake, factory, transport = diagnostic_setup
    before = snapshot(attempt), snapshot(invite)
    response = admin_client.post(path(invite))
    assert response.status_code == 200
    assert "Emby connection confirmed" in response.text
    assert "does not retry setup or verify a Connect link" in response.text
    assert "HTTP 401" in response.text  # Last failure survives a successful probe.
    factory.assert_called_once_with(media_server=invite.server)
    transport.assert_called_once_with(fake, "GET", "/Users")
    session.expire_all()
    assert (snapshot(attempt), snapshot(invite)) == before
    assert "PRIVATE" not in response.text and "ADMIN-ID" not in response.text


@pytest.mark.parametrize(
    "payload",
    [{}, None, "html", [{"Name": "family"}], [{"Id": ""}], [{"Id": 42}], [None]],
)
def test_unexpected_probe_response_is_not_success(
    admin_client, diagnostic_setup, payload
):
    invite, _attempt, _fake, _factory, transport = diagnostic_setup
    transport.return_value = payload
    response = admin_client.post(path(invite))
    assert "unexpected response" in response.text
    assert "Emby connection confirmed" not in response.text
    assert "Check Emby connection" in response.text


@pytest.mark.parametrize(
    "code,status",
    [
        ("http", 403),
        ("http", 500),
        ("timeout", None),
        ("tls", None),
        ("connection", None),
    ],
)
def test_probe_failure_is_safe_and_retryable(
    admin_client, diagnostic_setup, code, status
):
    invite, attempt, _fake, _factory, transport = diagnostic_setup
    before = snapshot(attempt)
    transport.side_effect = ConnectAPIError(status=status, code=code)
    response = admin_client.post(path(invite))
    assert safe_description(code, status) in response.text
    assert "Emby connection confirmed" not in response.text
    assert "Check Emby connection" in response.text
    assert "PRIVATE" not in response.text
    assert snapshot(attempt) == before


def test_unexpected_exception_is_not_rendered(admin_client, diagnostic_setup):
    invite, _attempt, _fake, _factory, transport = diagnostic_setup
    transport.side_effect = RuntimeError("PRIVATE-PASSWORD PRIVATE-RESPONSE")
    response = admin_client.post(path(invite))
    assert "Setup could not be confirmed" in response.text
    assert "PRIVATE" not in response.text


@pytest.mark.parametrize("method", ["get", "post"])
def test_diagnostics_requires_admin(app, diagnostic_setup, method):
    invite, _attempt, _fake, factory, transport = diagnostic_setup
    response = getattr(app.test_client(), method)(path(invite))
    assert response.status_code in (302, 401)
    factory.assert_not_called()
    transport.assert_not_called()


def test_probe_requires_csrf(admin_client, diagnostic_setup, app, monkeypatch):
    invite, _attempt, _fake, factory, transport = diagnostic_setup
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    response = admin_client.post(path(invite))
    assert response.status_code == 400
    factory.assert_not_called()
    transport.assert_not_called()


@pytest.mark.parametrize(
    "wrong_target", ["plex", "jellyfin", "other_emby", "multi", "ldap"]
)
def test_wrong_server_never_probed(
    admin_client, diagnostic_setup, session, wrong_target
):
    invite, _attempt, _fake, factory, transport = diagnostic_setup
    if wrong_target == "ldap":
        invite.create_ldap_user = True
    else:
        other = MediaServer(
            name="Other",
            server_type="emby"
            if wrong_target in ("multi", "other_emby")
            else wrong_target,
            url="http://other.invalid",
            api_key="secret",
        )
        session.add(other)
        if wrong_target == "multi":
            invite.servers = [invite.server, other]
        else:
            invite.server = other
    session.commit()
    response = admin_client.post(path(invite))
    assert response.status_code == 200
    assert "Emby connection confirmed" not in response.text
    assert "Check Emby connection</button>" not in response.text
    factory.assert_not_called()
    transport.assert_not_called()


def test_legacy_journal_has_no_recorded_failure(
    admin_client, diagnostic_setup, session
):
    invite, attempt, _fake, _factory, _transport = diagnostic_setup
    attempt.diagnostic_code = attempt.diagnostic_stage = (
        attempt.diagnostic_http_status
    ) = None
    attempt.diagnostic_at = attempt.last_checked_at = None
    session.commit()
    response = admin_client.get(path(invite))
    assert "No recorded failure" in response.text and "Not recorded" in response.text
    assert "HTTP 401" not in response.text


def test_unknown_diagnostic_strings_are_never_echoed(
    admin_client, diagnostic_setup, session
):
    invite, attempt, _fake, _factory, _transport = diagnostic_setup
    attempt.diagnostic_stage = "PRIVATE-STAGE"
    attempt.diagnostic_code = "PRIVATE-EXCEPTION"
    attempt.diagnostic_http_status = 9999
    session.commit()
    response = admin_client.get(path(invite))
    assert "PRIVATE" not in response.text and "HTTP 9999" not in response.text
    assert stage_description("anything") == "Emby setup"


def test_direct_non_emby_probe_never_contacts_server(diagnostic_setup):
    invite, _attempt, _fake, factory, transport = diagnostic_setup
    invite.server.server_type = "plex"
    assert probe_server(invite.server)["ok"] is False
    factory.assert_not_called()
    transport.assert_not_called()


def test_no_journals_panel_remains_useful(admin_client, diagnostic_setup, session):
    invite, attempt, _fake, _factory, _transport = diagnostic_setup
    session.delete(attempt)
    session.commit()
    response = admin_client.get(path(invite))
    assert "No Emby Connect setup has been recorded" in response.text
    assert "Check Emby connection" in response.text


@pytest.mark.parametrize(
    "pending,new_account,label",
    [(None, None, "Unknown"), (True, True, "Yes"), (False, False, "No")],
)
def test_saved_link_flags_distinguish_unknown_from_false(
    admin_client, diagnostic_setup, session, pending, new_account, label
):
    invite, attempt, _fake, _factory, _transport = diagnostic_setup
    attempt.link_is_pending = pending
    attempt.link_is_new_user_invitation = new_account
    session.commit()
    html = admin_client.get(path(invite)).text
    for title in ("Link response pending", "New Connect account invitation"):
        assert re.search(rf"{title}:</dt>\s*<dd[^>]*>\s*{label}\s*</dd>", html)
    assert 'class="sm:col-span-2 space-y-3"' in html
