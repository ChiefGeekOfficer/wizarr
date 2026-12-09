"""Recipient email is an editable hint, never consent or a Connect identity."""

import re
from html import unescape

import pytest

from app.models import EmbyConnectOnboarding, Invitation
from tests.test_emby_connect import PATH, PAYLOAD, UID, setup_connect  # noqa: F401


def input_value(html, name):
    tag = re.search(r'<input\b[^>]*\bname="' + name + r'"[^>]*>', html).group()
    value = re.search(r'\bvalue="([^"]*)"', tag)
    return unescape(value.group(1)) if value else ""


def recipient(invite, session, mode="connect"):
    invite.emby_account_mode = mode
    invite.recipient_email = "admin-entered@example.com"
    invite.recipient_name = "ADMIN_ONLY_LABEL"
    invite.private_note = "ADMIN_ONLY_NOTE"
    session.commit()


@pytest.mark.parametrize("mode", ["connect", "optional", "local", None])
def test_recipient_prefills_without_provisioning_or_exposing_notes(
    client,
    setup_connect,  # noqa: F811
    session,
    mode,
):
    invite, fake = setup_connect
    recipient(invite, session, mode)
    response = client.get("/j/CONNECT1", follow_redirects=True)
    assert response.status_code == 200
    assert input_value(response.text, "email") == invite.recipient_email
    if mode == "connect":
        assert input_value(response.text, "connect_email") == invite.recipient_email
    else:
        assert 'name="connect_email"' not in response.text
    assert "ADMIN_ONLY_LABEL" not in response.text
    assert "ADMIN_ONLY_NOTE" not in response.text
    assert not fake.calls and EmbyConnectOnboarding.query.count() == 0


def test_optional_corrected_contact_email_prefills_but_does_not_authorize_connect(
    client,
    setup_connect,  # noqa: F811
    session,
):
    invite, fake = setup_connect
    recipient(invite, session, "optional")
    response = client.post(PATH, data=PAYLOAD, follow_redirects=True)
    assert response.status_code == 200
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.email == PAYLOAD["email"]
    assert not attempt.connect_email
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    response = client.post(PATH, data={"action": "choose"}, follow_redirects=True)
    assert input_value(response.text, "connect_email") == PAYLOAD["email"]
    response = client.post(
        PATH,
        data={"action": "link", "connect_email": PAYLOAD["connect_email"]},
    )
    assert response.status_code == 200
    assert input_value(response.text, "connect_email") == PAYLOAD["connect_email"]
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    response = client.post(
        PATH,
        data={
            "action": "link",
            "connect_email": PAYLOAD["connect_email"],
            "confirm_connect_email": "y",
        },
        follow_redirects=True,
    )
    assert "Connect link verified" in response.text
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert invite.recipient_email == "admin-entered@example.com"
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_connect_post_corrections_survive_validation_and_require_confirmation(
    client,
    setup_connect,  # noqa: F811
    session,
):
    invite, fake = setup_connect
    recipient(invite, session)
    response = client.post(PATH, data={**PAYLOAD, "confirm_connect_email": ""})
    assert input_value(response.text, "email") == PAYLOAD["email"]
    assert input_value(response.text, "connect_email") == PAYLOAD["connect_email"]
    assert not fake.calls and EmbyConnectOnboarding.query.count() == 0
    response = client.post(PATH, data=PAYLOAD, follow_redirects=True)
    assert "Connect link verified" in response.text
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.email == PAYLOAD["email"]
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert invite.recipient_email == "admin-entered@example.com"


def test_local_only_corrected_email_survives_validation_and_is_provisioned(
    client,
    setup_connect,  # noqa: F811
    session,
):
    invite, fake = setup_connect
    recipient(invite, session, "local")
    response = client.post("/emby/join", data={**PAYLOAD, "password": "weak"})
    assert input_value(response.text, "email") == PAYLOAD["email"]
    assert not fake.calls
    response = client.post("/emby/join", data=PAYLOAD)
    assert response.status_code == 302
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert EmbyConnectOnboarding.query.count() == 0


def test_session_prefill_is_scoped_to_one_invitation(client, setup_connect, session):  # noqa: F811
    invite, fake = setup_connect
    recipient(invite, session)
    other = Invitation(
        code="OTHER123",
        emby_account_mode="connect",
        servers=invite.servers,
        recipient_email="other-person@example.com",
    )
    session.add(other)
    session.commit()
    response = client.post("/emby/join", data=PAYLOAD, follow_redirects=True)
    assert input_value(response.text, "email") == PAYLOAD["email"]
    assert input_value(response.text, "connect_email") == PAYLOAD["email"]
    response = client.get("/emby/connect/OTHER123")
    assert input_value(response.text, "email") == other.recipient_email
    assert input_value(response.text, "connect_email") == other.recipient_email
    assert PAYLOAD["email"] not in response.text
    assert not fake.calls


@pytest.mark.parametrize("mode", ["connect", "optional", "local"])
def test_reusable_invitation_never_prefills_recipient_metadata(
    client,
    setup_connect,  # noqa: F811
    session,
    mode,
):
    invite, fake = setup_connect
    recipient(invite, session, mode)
    # Defensive compatibility if a row was modified outside the create form.
    invite.unlimited = True
    session.commit()
    with client.session_transaction() as browser:
        browser["emby_prefill_email"] = "legacy-unscoped@example.com"
    response = client.get("/j/CONNECT1", follow_redirects=True)
    assert input_value(response.text, "email") == ""
    assert invite.recipient_email not in response.text
    assert "legacy-unscoped@example.com" not in response.text
    assert not fake.calls
