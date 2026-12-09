"""Diagnostic email tests use fake SMTP and never create media invitations/users."""

import smtplib
import ssl
from datetime import UTC, datetime, timedelta

import pytest

from app.models import Invitation, InvitationEmailAttempt, InvitationEmailTest, User
from app.services import invitation_email as mail
from tests.test_invitation_email import CONFIG, HX, FakeSMTP, create, field, mail_setup  # noqa: F401

pytestmark = pytest.mark.usefixtures("mail_setup")


def test_diagnostic_send_records_acceptance_and_immutable_trace():
    receipt = mail.send_test("tester@example.com", "test-success")
    assert receipt.state == "sent" and receipt.stage == "accepted"
    assert receipt.error is None
    assert mail.test_state(receipt) == "sent"
    assert receipt.recipient == "tester@example.com"
    assert receipt.sender == CONFIG["from_email"]
    assert (receipt.smtp_host, receipt.smtp_port, receipt.smtp_security) == (
        CONFIG["host"],
        587,
        "starttls",
    )
    assert len(FakeSMTP.messages) == 1
    message, envelope = FakeSMTP.messages[0]
    assert message["Subject"] == "Wizarr test email"
    assert message["Message-ID"] == receipt.message_id
    assert receipt.message_id in message.get_content()
    assert envelope == {
        "from_addr": CONFIG["from_email"],
        "to_addrs": ["tester@example.com"],
    }
    assert "/j/" not in message.get_content()
    assert "PRIVATE-SMTP-PASSWORD" not in message.as_string()
    assert Invitation.query.count() == 0 and User.query.count() == 0


def test_test_replay_retains_original_recipient_sender_and_config():
    first = mail.send_test("first@example.com", "replayed-test")
    message_id = first.message_id
    mail.save_settings(
        {
            **CONFIG,
            "host": "other.example.com",
            "from_email": "new@example.com",
            "port": "465",
            "security": "ssl",
            "enabled": "",
        }
    )
    replay = mail.send_test("different@example.com", "replayed-test")
    assert replay.message_id == message_id and replay.state == "sent"
    assert (
        replay.recipient == "first@example.com"
        and replay.sender == CONFIG["from_email"]
    )
    assert (replay.smtp_host, replay.smtp_port, replay.smtp_security) == (
        CONFIG["host"],
        587,
        "starttls",
    )
    assert len(FakeSMTP.messages) == 1 and InvitationEmailTest.query.count() == 1


@pytest.mark.parametrize(
    "failure,state,stage,code",
    [
        ("connect", "failed", "connection", None),
        ("login", "failed", "authentication", 535),
        ("unicode", "failed", "authentication", None),
        ("refused", "failed", "submission", 550),
        ("lost", "unknown", "submission", None),
    ],
)
def test_test_email_reports_safe_stage_and_code(caplog, failure, state, stage, code):
    FakeSMTP.failure = failure
    receipt = mail.send_test("tester@example.com", "test-" + failure)
    assert (receipt.state, receipt.stage, receipt.smtp_code) == (state, stage, code)
    assert receipt.error and "SENSITIVE" not in receipt.error
    assert "SENSITIVE" not in caplog.text
    assert "PRIVATE-SMTP-PASSWORD" not in caplog.text
    assert not FakeSMTP.messages
    assert Invitation.query.count() == 0 and User.query.count() == 0
    FakeSMTP.failure = None
    # Replaying a failed or unknown action never sends a second message.
    assert mail.send_test("tester@example.com", "test-" + failure).state == state
    assert not FakeSMTP.messages


def test_test_email_tls_certificate_failure_is_diagnostic(monkeypatch):
    def fail_tls(self, context):
        raise ssl.SSLCertVerificationError("SENSITIVE TLS DETAILS")

    monkeypatch.setattr(FakeSMTP, "starttls", fail_tls)
    receipt = mail.send_test("tester@example.com", "test-certificate")
    assert receipt.state == "failed" and receipt.stage == "tls"
    assert "certificate" in receipt.error and "SENSITIVE" not in receipt.error
    assert not FakeSMTP.messages


def test_tls_connection_loss_during_submission_is_unknown(monkeypatch):
    def lose_connection(self, message, **kwargs):
        raise ssl.SSLError("SENSITIVE TLS DETAILS")

    monkeypatch.setattr(FakeSMTP, "send_message", lose_connection)
    receipt = mail.send_test("tester@example.com", "test-data-tls")
    assert receipt.state == "unknown" and receipt.stage == "submission"
    assert "SENSITIVE" not in receipt.error


def test_smtp_status_code_never_contains_response_text(monkeypatch):
    def fail_login(self, username, password):
        raise smtplib.SMTPAuthenticationError(
            "535 SENSITIVE CODE", b"SENSITIVE RESPONSE"
        )

    monkeypatch.setattr(FakeSMTP, "login", fail_login)
    receipt = mail.send_test("tester@example.com", "test-untrusted-code")
    assert receipt.state == "failed" and receipt.smtp_code is None
    assert "SENSITIVE" not in receipt.error


@pytest.mark.parametrize(
    "recipient", ["", "not-an-address", "x@example.com\r\nBcc: other@example.com"]
)
def test_invalid_test_recipient_has_no_side_effects(recipient):
    with pytest.raises(ValueError, match="valid email"):
        mail.send_test(recipient, "invalid-email")
    assert InvitationEmailTest.query.count() == 0 and not FakeSMTP.connections
    assert Invitation.query.count() == 0 and User.query.count() == 0


def test_disabled_test_email_has_no_side_effects():
    mail.save_settings({**CONFIG, "enabled": ""})
    with pytest.raises(ValueError, match="enable"):
        mail.send_test("tester@example.com", "disabled-email")
    assert InvitationEmailTest.query.count() == 0 and not FakeSMTP.connections


def test_test_email_interruption_preserves_receipt_and_never_replays(
    session, monkeypatch
):
    original = mail._deliver

    def interrupted(*args, **kwargs):
        raise RuntimeError("process interruption")

    monkeypatch.setattr(mail, "_deliver", interrupted)
    with pytest.raises(RuntimeError, match="process interruption"):
        mail.send_test("tester@example.com", "interrupted-test")
    receipt = InvitationEmailTest.query.one()
    assert receipt.state == "sending"
    receipt.created_at = datetime.now(UTC) - timedelta(minutes=5)
    session.commit()
    monkeypatch.setattr(mail, "_deliver", original)
    replay = mail.send_test("tester@example.com", "interrupted-test")
    assert mail.test_state(replay) == "unknown" and not FakeSMTP.messages
    assert mail.send_test("tester@example.com", "intentional-new-test").state == "sent"
    assert len(FakeSMTP.messages) == 1


def test_overlapping_test_request_uses_existing_claim():
    observed = []
    FakeSMTP.nested = staticmethod(
        lambda: observed.append(
            mail.send_test("tester@example.com", "overlap-test").state
        )
    )
    receipt = mail.send_test("tester@example.com", "overlap-test")
    assert receipt.state == "sent" and observed == ["sending"]
    assert len(FakeSMTP.messages) == 1 and InvitationEmailTest.query.count() == 1


def test_test_endpoint_uses_saved_config_and_replays_without_side_effects(admin_client):
    html = admin_client.get("/settings/invitation-email").text
    data = {
        "test_token": field(html, "test_token"),
        "email_to": "tester@example.com",
        "host": "attacker.invalid",
        "from_email": "unapproved@example.com",
        "password": "NOT-A-SAVED-PASSWORD",
    }
    result = admin_client.post("/settings/invitation-email/test", data=data)
    assert result.status_code == 200
    assert "SMTP accepted — inbox delivery is not confirmed" in result.text
    assert "smtp.example.com:587" in result.text
    assert (
        "attacker.invalid" not in result.text
        and "NOT-A-SAVED-PASSWORD" not in result.text
    )
    assert "PRIVATE-SMTP-PASSWORD" not in result.text
    assert len(FakeSMTP.messages) == 1
    assert Invitation.query.count() == 0 and User.query.count() == 0
    receipt = InvitationEmailTest.query.one()
    assert receipt.sender == CONFIG["from_email"]
    assert "Message-ID" in result.text
    admin_client.post("/settings/invitation-email/test", data=data)
    refreshed = admin_client.get("/settings/invitation-email").text
    assert "SMTP accepted — inbox delivery is not confirmed" in refreshed
    assert "tester@example.com" in refreshed
    assert len(FakeSMTP.messages) == 1 and InvitationEmailTest.query.count() == 1


def test_test_endpoint_rejects_missing_wrong_purpose_and_foreign_session_tokens(
    admin_client, app, admin_user
):
    path = "/settings/invitation-email/test"
    missing = admin_client.post(path, data={"email_to": "tester@example.com"})
    assert "action expired" in missing.text
    creation = field(admin_client.get("/invite", headers=HX).text, "creation_token")
    rejected = admin_client.post(
        path, data={"email_to": "tester@example.com", "test_token": creation}
    )
    assert "action expired" in rejected.text
    token = field(admin_client.get("/settings/invitation-email").text, "test_token")
    other = app.test_client()
    with other.session_transaction() as browser_session:
        browser_session["_user_id"] = admin_user.get_id()
        browser_session["_fresh"] = True
    rejected = other.post(
        path, data={"email_to": "tester@example.com", "test_token": token}
    )
    assert "action expired" in rejected.text
    assert not FakeSMTP.connections and InvitationEmailTest.query.count() == 0


def test_test_endpoint_requires_admin_login(app):
    anonymous = app.test_client()
    result = anonymous.post(
        "/settings/invitation-email/test", data={"email_to": "tester@example.com"}
    )
    assert result.status_code in (302, 401)
    assert not FakeSMTP.connections and InvitationEmailTest.query.count() == 0


def test_test_endpoint_enforces_csrf(admin_client, app):
    previous = app.config["WTF_CSRF_ENABLED"]
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        html = admin_client.get("/settings/invitation-email").text
        data = {
            "email_to": "tester@example.com",
            "test_token": field(html, "test_token"),
        }
        assert (
            admin_client.post("/settings/invitation-email/test", data=data).status_code
            == 400
        )
        assert not FakeSMTP.messages and InvitationEmailTest.query.count() == 0
        data["csrf_token"] = field(html, "csrf_token")
        assert (
            admin_client.post("/settings/invitation-email/test", data=data).status_code
            == 200
        )
        assert len(FakeSMTP.messages) == 1
    finally:
        app.config["WTF_CSRF_ENABLED"] = previous


def test_invitation_trace_keeps_sender_and_message_id_after_settings_change(
    admin_client, session
):
    from app.models import MediaServer

    server = MediaServer.query.one()
    create(admin_client, server)
    invitation = Invitation.query.one()
    trace = mail.delivery_details(invitation)
    assert trace.message_id == FakeSMTP.messages[0][0]["Message-ID"]
    assert trace.sender == FakeSMTP.messages[0][1]["from_addr"]
    mail.save_settings({**CONFIG, "from_email": "changed@example.com"})
    session.expire_all()
    original = mail.delivery_details(invitation)
    assert original.sender == "invites@example.com"
    assert original.message_id == FakeSMTP.messages[0][0]["Message-ID"]


def test_legacy_invitation_does_not_invent_a_message_id(session):
    invitation = Invitation(
        code="LEGACYMAIL", email_request_key="legacy-send", email_status="sent"
    )
    session.add(invitation)
    session.flush()
    session.add(
        InvitationEmailAttempt(request_key="legacy-send", invitation_id=invitation.id)
    )
    session.commit()
    trace = mail.delivery_details(invitation)
    assert trace.sender is None and trace.message_id is None
    assert not FakeSMTP.messages


def test_unsupported_tls_is_reported_without_raw_response(monkeypatch):
    def unsupported(self, context):
        raise smtplib.SMTPNotSupportedError("SENSITIVE CAPABILITY RESPONSE")

    monkeypatch.setattr(FakeSMTP, "starttls", unsupported)
    receipt = mail.send_test("tester@example.com", "test-unsupported-tls")
    assert receipt.state == "failed" and receipt.stage == "tls"
    assert "does not support" in receipt.error
    assert "SENSITIVE" not in receipt.error and not FakeSMTP.messages
