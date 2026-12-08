"""Invitee choice uses the same durable provisioning journal and exact Emby ID."""

from datetime import UTC, datetime

import pytest

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation
from app.services.invites import create_invite
from tests.test_emby_connect import PATH, PAYLOAD, UID, setup_connect  # noqa: F401


@pytest.fixture
def optional(setup_connect):  # noqa: F811
    inv, fake = setup_connect
    inv.emby_account_mode = "optional"
    db.session.commit()
    return inv, fake


def provision(client):
    response = client.post(PATH, data=PAYLOAD, follow_redirects=True)
    assert response.status_code == 200
    assert "Make TV sign-in easier" in response.text
    return EmbyConnectOnboarding.query.one()


def choose_connect(client):
    response = client.post(PATH, data={"action": "choose"}, follow_redirects=True)
    assert response.status_code == 200
    assert 'value="family@example.com"' in response.text
    return response


def link(client):
    return client.post(
        PATH,
        data={
            "action": "link",
            "connect_email": PAYLOAD["connect_email"],
            "confirm_connect_email": "y",
        },
        follow_redirects=True,
    )


def test_optional_starts_with_existing_animated_acceptance(client, optional):
    response = client.get("/j/CONNECT1", follow_redirects=True)
    assert response.status_code == 200
    assert 'id="accept-invite-btn"' in response.text
    assert "anime.min.js" in response.text
    assert "Next, choose whether to add Emby Connect" in response.text
    assert 'name="connect_email"' not in response.text


def test_optional_local_account_then_skip_never_contacts_connect(client, optional):
    inv, fake = optional
    attempt = provision(client)
    assert attempt.external_user_id == UID
    assert attempt.connect_email == ""
    assert fake.password == PAYLOAD["password"]
    assert fake.user["Policy"]["EnabledFolders"] == ["movie-guid"]
    assert not inv.used
    response = client.post(PATH, data={"action": "skip"}, follow_redirects=True)
    assert "Your local account is ready" in response.text
    assert "Connect link verified" not in response.text
    assert attempt.state == "local_complete"
    assert inv.used
    assert client.get(PATH + "/continue").status_code == 302
    for _ in range(2):
        client.post(PATH, data=PAYLOAD)
        client.post(PATH, data={"action": "choose"})
        client.post(PATH, data={"action": "skip"})
    assert fake.count("/Users/New") == 1
    assert not any("Connect" in path for _, path, _ in fake.calls)


def test_optional_confirmed_email_links_same_provisioned_user(client, optional):
    inv, fake = optional
    attempt = provision(client)
    choose_connect(client)
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    response = link(client)
    assert "Connect link verified" in response.text
    assert attempt.state == "complete"
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert inv.used
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


@pytest.mark.parametrize("flags", [{"IsPending": True}, {"IsNewUserInvitation": True}])
def test_optional_signup_or_confirmation_can_finish_or_skip(client, optional, flags):
    inv, fake = optional
    attempt = provision(client)
    choose_connect(client)
    fake.result.update(flags)
    response = link(client)
    assert response.status_code == 200
    assert attempt.state in ("pending", "signup")
    assert not inv.used
    assert "Skip Connect" in response.text
    response = client.post(PATH, data={"action": "skip"}, follow_redirects=True)
    assert "Any confirmation email already sent" in response.text
    assert attempt.state == "local_complete"
    assert inv.used
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_optional_signup_retry_keeps_identity_and_confirmed_email(client, optional):
    inv, fake = optional
    attempt = provision(client)
    choose_connect(client)
    fake.result["IsNewUserInvitation"] = True
    link(client)
    fake.result["IsNewUserInvitation"] = False
    response = client.post(
        PATH, data={"connect_email": "different@example.com"}, follow_redirects=True
    )
    assert response.status_code == 200
    assert attempt.state == "complete"
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert inv.used
    assert fake.count("/Users/New") == 1


@pytest.mark.parametrize(
    "data",
    [
        {"action": "link", "connect_email": "bad", "confirm_connect_email": "y"},
        {"action": "link", "connect_email": "valid@example.com"},
    ],
)
def test_optional_email_validation_prevents_linking(client, optional, data):
    _inv, fake = optional
    attempt = provision(client)
    choose_connect(client)
    response = client.post(PATH, data=data)
    assert response.status_code == 200
    assert attempt.state == "connect_details"
    assert not attempt.connect_email
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0


def test_optional_provision_failure_cannot_be_skipped(client, optional):
    inv, fake = optional
    fake.lose_create = True
    client.post(PATH, data=PAYLOAD)
    client.post(PATH, data={"action": "skip"})
    assert not inv.used
    assert EmbyConnectOnboarding.query.one().state in ("creating", "support")
    assert fake.count("/Users/New") == 1


def test_optional_link_failure_retries_without_duplicate_user(client, optional):
    inv, fake = optional
    attempt = provision(client)
    choose_connect(client)
    fake.fail_path = f"/Users/{UID}/Connect/Link"
    link(client)
    assert not inv.used
    assert attempt.state == "link_error"
    fake.fail_path = None
    client.post(PATH)
    assert attempt.state == "complete"
    assert inv.used
    assert fake.count("/Users/New") == 1


def test_optional_choices_respect_ownership_and_lease(app, client, optional):
    inv, fake = optional
    attempt = provision(client)
    attempt.locked_at = datetime.now(UTC)
    db.session.commit()
    response = client.post(PATH, data={"action": "skip"})
    assert "Setup is already running" in response.text
    assert attempt.state == "local_ready" and not inv.used
    other = app.test_client()
    other.post(PATH, data={"action": "skip"})
    other.post(PATH, data={**PAYLOAD, "username": "another"})
    assert EmbyConnectOnboarding.query.count() == 1
    assert fake.count("/Users/New") == 1


def test_new_optional_default_does_not_change_saved_modes(app, optional):
    inv, _ = optional
    server_id = inv.servers[0].id
    old = Invitation(code="OLDLOCAL", servers=list(inv.servers))
    db.session.add(old)
    db.session.commit()
    old.emby_account_mode = None
    db.session.commit()
    previous = app.config["EMBY_ACCOUNT_MODE_DEFAULT"]
    try:
        app.config["EMBY_ACCOUNT_MODE_DEFAULT"] = "optional"
        new = create_invite({"code": "NEWOPTION", "server_ids": [server_id]})
        assert new.emby_account_mode == "optional"
        assert old.emby_account_mode is None
    finally:
        app.config["EMBY_ACCOUNT_MODE_DEFAULT"] = previous


def test_optional_skip_requires_the_saved_remote_user(client, optional):
    inv, fake = optional
    attempt = provision(client)
    fake.fail_path = f"/Users/{UID}"
    client.post(PATH, data={"action": "skip"})
    assert not inv.used and attempt.state == "local_ready"
    fake.fail_path = None
    client.post(PATH, data={"action": "skip"})
    assert inv.used and attempt.state == "local_complete"


def test_optional_choice_and_skip_require_csrf(app, client, optional):
    inv, fake = optional
    attempt = provision(client)
    previous = app.config["WTF_CSRF_ENABLED"]
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        for action in ("choose", "skip", "link"):
            response = client.post(PATH, data={"action": action})
            assert response.status_code == 400
        assert attempt.state == "local_ready" and not inv.used
        assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    finally:
        app.config["WTF_CSRF_ENABLED"] = previous
