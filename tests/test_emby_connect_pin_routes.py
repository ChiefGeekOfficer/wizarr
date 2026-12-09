"""PIN initiation and status verification share browser ownership and setup leases."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from app.extensions import db
from app.models import EmbyConnectOnboarding, MediaServer, User
from tests.test_emby_connect import PATH, setup_connect, submit  # noqa: F401


@pytest.fixture
def pin_setup(client, setup_connect, monkeypatch):  # noqa: F811
    invitation, fake = setup_connect
    fake.result["IsPending"] = True
    submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "pending"
    create = Mock(return_value="123456")
    check = Mock(return_value="waiting")
    monkeypatch.setattr("app.services.emby_connect_pin.create_pin", create)
    monkeypatch.setattr("app.services.emby_connect_pin.check_pin", check)
    fake.calls.clear()
    return invitation, attempt, fake, create, check


def test_pin_start_requires_post_and_current_browser_owner(app, client, pin_setup):
    _invite, _attempt, fake, create, _check = pin_setup
    assert client.get(PATH + "/pin").status_code == 405
    assert app.test_client().post(PATH + "/pin").status_code == 403
    create.assert_not_called()
    assert fake.calls == []


def test_pin_start_requires_csrf(app, client, pin_setup, monkeypatch):
    _invite, _attempt, fake, create, _check = pin_setup
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert client.post(PATH + "/pin").status_code == 400
    create.assert_not_called()
    assert fake.calls == []


def test_pin_start_holds_shared_lease_and_clears_it_afterwards(client, pin_setup):
    _invite, attempt, fake, create, _check = pin_setup

    def inspect_lease(current, media_client):
        assert current.id == attempt.id
        assert current.locked_at is not None
        assert media_client.server_id == attempt.server_id
        return "123456"

    create.side_effect = inspect_lease
    response = client.post(PATH + "/pin")
    assert response.status_code == 302
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert "123456" not in response.location
    db.session.refresh(attempt)
    assert attempt.locked_at is None
    assert fake.calls == []
    create.assert_called_once()


def test_pin_start_busy_does_not_create_or_release_another_lease(client, pin_setup):
    _invite, attempt, fake, create, _check = pin_setup
    lease = datetime.now(UTC).replace(tzinfo=None)
    attempt.locked_at = lease
    db.session.commit()
    response = client.post(PATH + "/pin")
    assert "pin_notice=busy" in response.location
    db.session.refresh(attempt)
    assert attempt.locked_at == lease
    create.assert_not_called()
    assert fake.calls == []


@pytest.mark.parametrize(
    "state",
    [
        "new",
        "creating",
        "password",
        "configuring",
        "local_ready",
        "signup",
        "support",
        "complete",
        "local_complete",
    ],
)
def test_pin_start_never_runs_in_ineligible_state(client, pin_setup, state):
    _invite, attempt, fake, create, _check = pin_setup
    attempt.state = state
    db.session.commit()
    response = client.post(PATH + "/pin")
    assert "pin_notice=unavailable" in response.location
    create.assert_not_called()
    assert fake.calls == []


def test_pin_start_rejects_changed_target_before_remote_calls(client, pin_setup):
    invite, attempt, fake, create, _check = pin_setup
    other = MediaServer(
        name="Other Emby",
        server_type="emby",
        url="https://other.invalid",
        api_key="SECRET",
    )
    invite.servers = [other]
    db.session.commit()
    response = client.post(PATH + "/pin")
    assert "pin_notice=unavailable" in response.location
    assert attempt.state == "support"
    create.assert_not_called()
    assert fake.calls == []


def test_expired_invite_cannot_start_pin(client, pin_setup):
    invite, _attempt, fake, create, _check = pin_setup
    invite.expires = datetime.now(UTC) - timedelta(days=1)
    db.session.commit()
    assert "pin_notice=unavailable" in client.post(PATH + "/pin").location
    create.assert_not_called()
    assert fake.calls == []


def test_pin_status_only_calls_proof_helper_and_does_not_leak_secrets(
    client, pin_setup
):
    _invite, attempt, fake, create, check = pin_setup
    attempt.connect_pin_secret = "SECRET-PIN-CIPHERTEXT"
    db.session.commit()
    response = client.post(PATH + "/status")
    assert response.json["outcome"] == "waiting"
    assert set(response.json) == {"state", "outcome", "retry_after", "checked_at"}
    assert "SECRET" not in response.text and "example.com" not in response.text
    check.assert_called_once()
    create.assert_not_called()
    assert fake.calls == []
    assert attempt.locked_at is None


def test_pin_proof_cannot_claim_completion_when_local_binding_is_missing(
    client, pin_setup
):
    invite, attempt, fake, _create, check = pin_setup
    attempt.connect_pin_secret = "SECRET-PIN-CIPHERTEXT"
    user = db.session.get(User, attempt.user_id)
    user.token = "different-remote-user"
    db.session.commit()
    check.return_value = "verified"
    response = client.post(PATH + "/status")
    assert response.json["state"] == "support"
    assert response.json["outcome"] == "support"
    assert not invite.used
    assert fake.calls == []


@pytest.mark.parametrize("mode", ["status", "manual"])
def test_missing_link_checkpoint_remains_unverified_and_allows_pin_without_relink(
    client, pin_setup, mode
):
    invite, attempt, fake, create, _check = pin_setup
    attempt.state = "link_error"
    attempt.connect_name = None
    db.session.commit()
    if mode == "status":
        response = client.post(PATH + "/status")
        assert response.json["outcome"] != "complete"
    else:
        client.post(PATH, data={})
    db.session.refresh(attempt)
    assert attempt.state == "unverified"
    assert attempt.connect_name is None
    assert not invite.used
    assert all(method == "GET" for method, _path, _kwargs in fake.calls)
    fake.calls.clear()
    assert client.post(PATH + "/pin").status_code == 302
    create.assert_called_once()
    assert fake.calls == []
