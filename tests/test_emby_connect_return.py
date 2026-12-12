"""Signup return is owned, explicit and consumed once before linking remotely."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from app.extensions import db
from app.models import EmbyConnectOnboarding, MediaServer, User
from tests.test_emby_connect import PATH, PAYLOAD, UID, setup_connect  # noqa: F401


@pytest.fixture
def return_setup(client, setup_connect, monkeypatch):  # noqa: F811
    invitation, fake = setup_connect
    invitation.emby_account_mode = "optional"
    db.session.commit()
    create_pin = Mock(return_value="123456")
    monkeypatch.setattr("app.services.emby_connect_pin.create_pin", create_pin)
    response = client.post(PATH, data=PAYLOAD, follow_redirects=True)
    assert response.status_code == 200
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "local_ready"
    client.post(PATH, data={"action": "choose"})
    assert attempt.state == "connect_details"
    fake.calls.clear()
    return invitation, attempt, fake, create_pin


def prepare(client, email=PAYLOAD["connect_email"]):
    return client.post(PATH, data={"action": "prepare_signup", "connect_email": email})


def finish(client, email=PAYLOAD["connect_email"]):
    return client.post(PATH, data={"action": "finish", "connect_email": email})


def test_prepare_signup_saves_corrected_email_without_remote_calls(
    client, return_setup
):
    invitation, attempt, fake, create_pin = return_setup
    response = prepare(client)
    assert response.status_code == 302
    assert attempt.state == "connect_waiting"
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert attempt.email == PAYLOAD["email"]
    assert db.session.get(User, attempt.user_id).email == PAYLOAD["email"]
    assert not invitation.used
    assert fake.calls == []
    create_pin.assert_not_called()
    assert client.get(PATH).status_code == 200
    assert fake.calls == []


@pytest.mark.parametrize("email", ["", "invalid", "missing-at.example.com"])
def test_prepare_signup_validates_email_without_any_network(
    client, return_setup, email
):
    _invitation, attempt, fake, create_pin = return_setup
    response = prepare(client, email)
    assert response.status_code == 200
    assert attempt.state == "connect_details"
    assert not attempt.connect_email
    assert fake.calls == []
    create_pin.assert_not_called()


def test_prepare_signup_cannot_create_a_local_user(client, setup_connect, monkeypatch):  # noqa: F811
    invitation, fake = setup_connect
    invitation.emby_account_mode = "optional"
    db.session.commit()
    create_pin = Mock()
    monkeypatch.setattr("app.services.emby_connect_pin.create_pin", create_pin)
    client.post(PATH, data={**PAYLOAD, "action": "prepare_signup"})
    assert fake.calls == []
    assert EmbyConnectOnboarding.query.count() == 0
    assert User.query.count() == 0
    create_pin.assert_not_called()


def test_resume_links_once_using_saved_email_and_exact_id(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    response = client.post(
        PATH + "/resume", data={"connect_email": "changed@example.com"}
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert attempt.state == "complete"
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert invitation.used
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert fake.count("/Users/New") == 0
    create_pin.assert_not_called()
    before = len(fake.calls)
    for _ in range(3):
        client.post(PATH + "/resume")
    assert len(fake.calls) == before


def test_resume_requires_post_owner_and_csrf(app, client, return_setup, monkeypatch):
    _invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    assert client.get(PATH + "/resume").status_code == 405
    assert app.test_client().post(PATH + "/resume").status_code == 403
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert client.post(PATH + "/resume").status_code == 400
    assert attempt.state == "connect_waiting"
    assert fake.calls == []
    create_pin.assert_not_called()


def test_prepare_signup_requires_owner_and_csrf(app, client, return_setup, monkeypatch):
    _invitation, attempt, fake, create_pin = return_setup
    prepare(app.test_client(), "attacker@example.com")
    assert attempt.state == "connect_details"
    assert not attempt.connect_email
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert prepare(client).status_code == 400
    assert fake.calls == []
    create_pin.assert_not_called()


@pytest.mark.parametrize(
    "state",
    [
        "new",
        "password",
        "configuring",
        "local_ready",
        "connect_details",
        "signup",
        "pending",
        "unverified",
        "link_error",
        "email_unavailable",
        "support",
        "complete",
        "local_complete",
    ],
)
def test_resume_is_noop_in_every_other_state(client, return_setup, state):
    _invitation, attempt, fake, create_pin = return_setup
    attempt.state = state
    db.session.commit()
    client.post(PATH + "/resume")
    assert attempt.state == state
    assert fake.calls == []
    create_pin.assert_not_called()


@pytest.mark.parametrize("failure", ["http", "timeout"])
def test_resume_failure_is_consumed_without_auto_retry(client, return_setup, failure):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    if failure == "http":
        fake.fail_path = f"/Users/{UID}/Connect/Link"
    else:
        fake.lose_link = True
    response = client.post(PATH + "/resume")
    assert response.status_code == 200
    assert attempt.state == "link_error"
    assert not invitation.used
    assert "ADMIN-SECRET" not in response.text
    assert "DO-NOT-EXPOSE" not in response.text
    create_pin.assert_not_called()
    before = len(fake.calls)
    fake.fail_path = None
    fake.lose_link = False
    client.post(PATH + "/resume")
    client.post(PATH + "/resume")
    assert len(fake.calls) == before
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert attempt.state == "link_error"


def test_resume_expired_invitation_never_calls_remote(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    invitation.expires = datetime.now(UTC) - timedelta(days=1)
    db.session.commit()
    client.post(PATH + "/resume")
    assert attempt.state == "connect_waiting"
    assert not invitation.used
    assert fake.calls == []
    create_pin.assert_not_called()


def test_resume_changed_destination_never_calls_remote(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    invitation.servers = [
        MediaServer(
            name="Changed",
            server_type="emby",
            url="https://wrong.invalid",
            api_key="OTHER-SECRET",
        )
    ]
    db.session.commit()
    client.post(PATH + "/resume")
    assert attempt.state == "support"
    assert not invitation.used
    assert fake.calls == []
    create_pin.assert_not_called()


def test_resume_preserves_another_workers_lease(client, return_setup):
    _invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    locked_at = datetime.now(UTC).replace(tzinfo=None)
    attempt.locked_at = locked_at
    db.session.commit()
    client.post(PATH + "/resume")
    assert attempt.state == "connect_waiting"
    assert attempt.locked_at == locked_at
    assert fake.calls == []
    create_pin.assert_not_called()


def test_skip_waiting_completes_local_only_without_connect_calls(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    client.post(PATH, data={"action": "skip"})
    assert attempt.state == "local_complete"
    assert invitation.used
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create_pin.assert_not_called()
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before


@pytest.mark.parametrize("action", ["finish", "resume"])
def test_pending_auto_starts_pin_under_existing_lease(client, return_setup, action):
    invitation, attempt, fake, create_pin = return_setup
    fake.result["IsPending"] = True

    def under_lease(saved, media_client):
        assert saved.id == attempt.id
        assert saved.locked_at is not None
        assert media_client.server_id == attempt.server_id
        assert fake.user["ConnectUserName"] == "connectfamily"
        return "123456"

    create_pin.side_effect = under_lease
    if action == "resume":
        prepare(client)
        client.post(PATH + "/resume")
    else:
        finish(client)
    assert attempt.state == "pending"
    assert not invitation.used
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    create_pin.assert_called_once()
    assert attempt.locked_at is None


def test_manual_finish_from_waiting_consumes_resume_once(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    finish(client, "do-not-replace@example.com")
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert attempt.state == "complete"
    assert invitation.used
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    create_pin.assert_not_called()


def test_signup_needed_does_not_start_pin_or_auto_relink(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    fake.result["IsNewUserInvitation"] = True
    client.post(PATH + "/resume")
    assert attempt.state == "signup"
    assert not invitation.used
    create_pin.assert_not_called()
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before


@pytest.mark.parametrize(
    "change", [{"ConnectUserId": "other"}, {"Policy": {"IsDisabled": True}}]
)
def test_signup_return_rechecks_link_and_account_before_post(
    client, return_setup, change
):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    fake.user.update(change)
    client.post(PATH + "/resume")
    assert attempt.state == "support"
    assert not invitation.used
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create_pin.assert_not_called()


def test_unverified_established_link_starts_pin_without_overwriting(
    client, return_setup
):
    invitation, attempt, fake, create_pin = return_setup
    fake.user.update(ConnectUserName="connectfamily", ConnectLinkType="LinkedUser")
    finish(client)
    assert attempt.state == "unverified"
    assert not invitation.used
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create_pin.assert_called_once()


def test_auto_pin_failure_cannot_complete_or_repeat_resume(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    fake.result["IsPending"] = True
    create_pin.side_effect = RuntimeError("DO-NOT-EXPOSE-RESPONSE")
    response = client.post(PATH + "/resume")
    assert attempt.state == "pending"
    assert not invitation.used
    assert "DO-NOT-EXPOSE" not in response.text
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before
    create_pin.assert_called_once()


def test_stale_prepare_cannot_replace_saved_email_or_send_link(client, return_setup):
    invitation, attempt, fake, create_pin = return_setup
    prepare(client)
    prepare(client, "replace@example.com")
    assert attempt.state == "connect_waiting"
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert not invitation.used
    assert fake.calls == []
    create_pin.assert_not_called()


def test_pending_without_established_remote_link_never_starts_pin(
    client, return_setup, monkeypatch
):
    invitation, attempt, fake, create_pin = return_setup
    fake.result["IsPending"] = True
    original = fake.request

    def unlinked_readback(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if method == "GET" and urlsplit(url).path == f"/Users/{UID}":
            data = response.json()
            data.pop("ConnectUserName", None)
            data.pop("ConnectLinkType", None)
            response._content = json.dumps(data).encode()
        return response

    monkeypatch.setattr(fake, "request", unlinked_readback)
    finish(client)
    assert attempt.state == "pending"
    assert not invitation.used
    create_pin.assert_not_called()
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_prepare_signup_respects_existing_operation_lease(client, return_setup):
    _invitation, attempt, fake, create_pin = return_setup
    locked_at = datetime.now(UTC).replace(tzinfo=None)
    attempt.locked_at = locked_at
    db.session.commit()
    prepare(client)
    assert attempt.state == "connect_details"
    assert not attempt.connect_email
    assert attempt.locked_at == locked_at
    assert fake.calls == []
    create_pin.assert_not_called()


@pytest.mark.parametrize("outcome", ["expired", "error"])
def test_explicit_finish_replaces_consumed_pin_without_relinking(
    client, return_setup, monkeypatch, outcome
):
    invitation, attempt, fake, create_pin = return_setup
    fake.result["IsPending"] = True
    finish(client)
    attempt.connect_pin_secret = "previous-encrypted-pin"
    attempt.connect_pin_created_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()
    create_pin.reset_mock()
    fake.calls.clear()

    def consumed_pin(saved, media_client):
        assert saved.id == attempt.id
        assert saved.locked_at is not None
        assert media_client.server_id == attempt.server_id
        saved.connect_pin_secret = None
        saved.connect_pin_created_at = None
        db.session.commit()
        return outcome

    check_pin = Mock(side_effect=consumed_pin)
    monkeypatch.setattr("app.services.emby_connect_pin.check_pin", check_pin)

    def new_pin(saved, media_client):
        assert saved.locked_at is not None
        assert saved.connect_pin_secret is None
        assert media_client.server_id == attempt.server_id
        return "654321"

    create_pin.side_effect = new_pin
    response = finish(client)
    assert response.status_code == 302
    assert attempt.state == "pending"
    assert not invitation.used
    assert attempt.connect_verified_at is None
    assert fake.user["ConnectUserName"] == "connectfamily"
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert fake.count("/Users/New") == 0
    create_pin.assert_called_once()
    check_pin.assert_called_once()
    assert attempt.locked_at is None


def test_wrong_pin_account_never_replaces_established_link(
    client, return_setup, monkeypatch
):
    invitation, attempt, fake, create_pin = return_setup
    fake.result["IsPending"] = True
    finish(client)
    attempt.connect_pin_secret = "previous-encrypted-pin"
    attempt.connect_pin_created_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()
    create_pin.reset_mock()
    fake.calls.clear()

    def wrong_account(saved, _media_client):
        saved.connect_pin_secret = None
        saved.connect_pin_created_at = None
        db.session.commit()
        return "wrong_account"

    check_pin = Mock(side_effect=wrong_account)
    monkeypatch.setattr("app.services.emby_connect_pin.check_pin", check_pin)
    response = finish(client)
    assert response.status_code == 200
    assert "could not access your invited server account" in response.text
    assert "server-access confirmation email" in response.text
    assert attempt.state == "pending"
    assert not invitation.used
    assert attempt.connect_verified_at is None
    assert attempt.connect_name == "connectfamily"
    assert fake.user["ConnectUserName"] == "connectfamily"
    assert fake.calls == []
    check_pin.assert_called_once()
    create_pin.assert_not_called()
