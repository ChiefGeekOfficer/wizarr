"""Existing-account emails share SMTP transport, not invitation provisioning."""

from datetime import UTC, datetime, timedelta

import pytest

from app.extensions import db
from app.models import (
    EmbyConnectOnboarding,
    EmbyConnectSetup,
    EmbyConnectSetupMail,
    Invitation,
    User,
)
from app.services import emby_setup_email as mail
from tests.test_invitation_email import FakeSMTP, mail_setup  # noqa: F401


@pytest.fixture
def setup_link(mail_setup, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        "app.services.emby_account_status.check_user",
        lambda _user: {
            "state": "unlinked",
            "can_setup": True,
            "can_verify": False,
            "connect_name": None,
        },
    )
    user = User(
        username="existing-family",
        email="original@example.com",
        token="a" * 32,
        code="ORIGINAL",
        server_id=mail_setup.id,
        notes="PRIVATE NOTE",
    )
    db.session.add(user)
    db.session.flush()
    setup = EmbyConnectSetup(
        code="b" * 64,
        user_id=user.id,
        server_id=mail_setup.id,
        external_user_id=user.token,
        username=user.username,
        email=user.email,
        recipient_email="recipient@example.com",
        expires_at=datetime.now(UTC) + timedelta(days=7),
        active_key="c" * 64,
    )
    db.session.add(setup)
    db.session.commit()
    return setup, user


def test_email_has_dedicated_link_and_preserves_account(setup_link):
    setup, user = setup_link
    before = {
        column.name: getattr(user, column.name) for column in User.__table__.columns
    }
    assert mail.send_setup(setup, "first") is None
    assert len(FakeSMTP.messages) == 1
    message, envelope = FakeSMTP.messages[0]
    assert envelope["to_addrs"] == [setup.recipient_email]
    assert message["Subject"] == "Set up Emby Connect for your existing account"
    assert "/wizarr/emby/setup/" + setup.code in message.get_content()
    assert "/j/" not in message.get_content()
    for secret in (user.token, user.notes, "PRIVATE-SMTP-PASSWORD", "PRIVATE-API-KEY"):
        assert secret not in message.as_string()
    db.session.refresh(user)
    assert {
        column.name: getattr(user, column.name) for column in User.__table__.columns
    } == before
    assert Invitation.query.count() == EmbyConnectOnboarding.query.count() == 0
    receipt = EmbyConnectSetupMail.query.one()
    assert receipt.state == "sent" and receipt.stage == "accepted"
    assert (
        receipt.recipient == setup.recipient_email
        and receipt.smtp_host == "smtp.example.com"
    )
    assert mail.delivery_details(setup).request_key == "first"


@pytest.mark.parametrize(
    "failure, expected",
    [
        ("connect", "failed"),
        ("login", "failed"),
        ("refused", "failed"),
        ("lost", "unknown"),
    ],
)
def test_errors_are_safe_and_same_send_never_repeats(
    setup_link, caplog, failure, expected
):
    setup, _user = setup_link
    FakeSMTP.failure = failure
    error = mail.send_setup(setup, "failed-action")
    assert error and "SENSITIVE" not in error
    assert setup.email_status == expected
    receipt = EmbyConnectSetupMail.query.one()
    assert receipt.state == expected
    assert "SENSITIVE" not in (receipt.error or "") and "PRIVATE" not in caplog.text
    calls = len(FakeSMTP.connections)
    FakeSMTP.failure = None
    assert mail.send_setup(setup, "failed-action")
    assert len(FakeSMTP.connections) == calls


def test_new_deliberate_send_keeps_old_action_consumed(setup_link):
    setup, _user = setup_link
    assert mail.send_setup(setup, "first") is None
    setup.email_attempted_at -= timedelta(minutes=2)
    db.session.commit()
    assert mail.send_setup(setup, "second") is None
    assert mail.send_setup(setup, "first")
    assert len(FakeSMTP.messages) == 2 and EmbyConnectSetupMail.query.count() == 2


def test_inflight_send_blocks_nested_different_action(setup_link):
    setup, _user = setup_link
    outcomes = []
    FakeSMTP.nested = staticmethod(
        lambda: outcomes.append(mail.send_setup(setup, "nested"))
    )
    assert mail.send_setup(setup, "outer") is None
    assert outcomes[0] and len(FakeSMTP.messages) == 1
    assert EmbyConnectSetupMail.query.count() == 1


@pytest.mark.parametrize(
    "condition",
    ["revoked", "expired", "complete", "deleted", "changed_id", "changed_server_type"],
)
def test_unavailable_link_does_not_send(setup_link, condition):
    setup, user = setup_link
    if condition == "revoked":
        setup.revoked_at = datetime.now(UTC)
    elif condition == "expired":
        setup.expires_at = datetime.now(UTC) - timedelta(days=1)
    elif condition == "complete":
        setup.state = "complete"
    elif condition == "deleted":
        db.session.delete(user)
    elif condition == "changed_id":
        user.token = "different"
    else:
        from app.models import MediaServer

        db.session.get(MediaServer, setup.server_id).server_type = "plex"
    db.session.commit()
    assert mail.send_setup(setup, "unavailable")
    assert not FakeSMTP.connections and EmbyConnectSetupMail.query.count() == 0


def test_interrupted_send_stays_unknown_until_explicit_new_action(setup_link):
    setup, _user = setup_link
    setup.email_status = "sending"
    setup.email_attempted_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(
        minutes=11
    )
    setup.email_request_key = "old"
    db.session.add(
        EmbyConnectSetupMail(
            request_key="old",
            setup_id=setup.id,
            sender="invites@example.com",
            recipient=setup.recipient_email,
            message_id="old@example.com",
            smtp_host="smtp.example.com",
            smtp_port=587,
            smtp_security="starttls",
        )
    )
    db.session.commit()
    assert mail.delivery_state(setup) == "unknown"
    assert mail.send_setup(setup, "old")
    assert not FakeSMTP.messages
    assert mail.send_setup(setup, "intentional-new") is None
    assert len(FakeSMTP.messages) == 1
