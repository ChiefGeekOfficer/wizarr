"""Targeted email delivery uses a fake SMTP transport, never real recipients."""

import re
import smtplib
from datetime import UTC, datetime, timedelta
from html import unescape
from typing import ClassVar

import pytest

from app.models import Invitation, MediaServer, Settings, User
from app.services import invitation_email as mail

HX = {
    "HX-Request": "true",
    "HX-Target": "inviteModalContent",
    "HX-Current-URL": "http://192.168.12.10:5691/admin",
}
CONFIG = {
    "enabled": "true",
    "host": "smtp.example.com",
    "port": "587",
    "security": "starttls",
    "username": "sender",
    "password": "PRIVATE-SMTP-PASSWORD",
    "from_email": "invites@example.com",
    "from_name": "Family Media",
    "public_url": "https://invite.example.com/wizarr",
}


class FakeSMTP:
    messages: ClassVar[list] = []
    connections: ClassVar[list] = []
    failure = None
    nested = None

    def __init__(self, host, port, **kwargs):
        self.connections.append((host, port, kwargs))
        self.secure = "context" in kwargs
        if self.failure == "connect":
            raise OSError("SENSITIVE SMTP RESPONSE")

    def ehlo(self):
        pass

    def starttls(self, context):
        assert context.check_hostname
        self.secure = True

    def login(self, username, password):
        assert (
            self.secure and username == "sender" and password == "PRIVATE-SMTP-PASSWORD"
        )
        if self.failure == "unicode":
            raise UnicodeEncodeError("ascii", "ä", 0, 1, "SENSITIVE SMTP RESPONSE")
        if self.failure == "login":
            raise smtplib.SMTPAuthenticationError(535, b"SENSITIVE SMTP RESPONSE")

    def send_message(self, message, **kwargs):
        if self.failure == "refused":
            raise smtplib.SMTPRecipientsRefused(
                {"private@example.com": (550, "SENSITIVE SMTP RESPONSE")}
            )
        if self.failure == "lost":
            raise smtplib.SMTPServerDisconnected("SENSITIVE SMTP RESPONSE")
        self.messages.append((message, kwargs))
        if self.nested:
            self.nested()
        return {}

    def quit(self):
        # Failure after DATA acceptance must not claim email failure.
        raise smtplib.SMTPServerDisconnected("SENSITIVE QUIT RESPONSE")

    def close(self):
        pass


@pytest.fixture
def mail_setup(admin_client, session, monkeypatch):
    FakeSMTP.messages = []
    FakeSMTP.connections = []
    FakeSMTP.failure = None
    FakeSMTP.nested = None
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    server = MediaServer(
        name="Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="PRIVATE-API-KEY",
    )
    session.add(server)
    session.commit()
    response = admin_client.post("/settings/invitation-email", data=CONFIG, headers=HX)
    assert response.status_code == 200
    return server


def field(html, name):
    return unescape(
        re.search(r'name="' + name + r'"[^>]*value="([^"]*)"', html, re.S).group(1)
    )


def create(client, server, **overrides):
    response = client.get("/invite", headers=HX)
    data = {
        "creation_token": field(response.text, "creation_token"),
        "server_ids": str(server.id),
        "recipient_name": "PRIVATE_LABEL",
        "recipient_email": "family@example.com",
        "private_note": "PRIVATE_NOTE <script>alert(1)</script>",
        "expires": "week",
        "send_email": "true",
    }
    data.update(overrides)
    return client.post("/invite", data=data, headers=HX), data


def send_again(client, invite, **values):
    response = client.post("/invite/table", data={"status": "all"})
    return client.post(
        f"/invite/{invite.id}/email",
        data={"email_token": field(response.text, "email_token"), **values},
        headers=HX,
    )


def test_create_and_email_is_targeted_private_and_idempotent(
    admin_client, mail_setup, session
):
    response, data = create(admin_client, mail_setup)
    assert response.status_code == 200
    invite = Invitation.query.one()
    assert invite.email_status == "sent" and invite.email_sent_at
    assert len(FakeSMTP.messages) == 1
    message, envelope = FakeSMTP.messages[0]
    assert envelope["to_addrs"] == ["family@example.com"]
    body = message.get_content()
    assert f"https://invite.example.com/wizarr/j/{invite.code}" in body
    assert "192.168." not in body
    for private in (
        "PRIVATE_LABEL",
        "PRIVATE_NOTE",
        "PRIVATE-SMTP-PASSWORD",
        "PRIVATE-API-KEY",
    ):
        assert private not in message.as_string()
    assert "accepted by your mail server" in response.text
    assert "modal-invitation-delivery-" in response.text
    duplicate = admin_client.post("/invite", data=data, headers=HX)
    assert duplicate.status_code == 200
    assert Invitation.query.count() == 1 and len(FakeSMTP.messages) == 1
    assert User.query.count() == 0  # Sending mail never starts provisioning/linking.
    table = admin_client.post("/invite/table", data={"q": "private_note"}).text
    assert invite.code in table and "&lt;script&gt;" in table
    assert (
        f'data-invite-link="https://invite.example.com/wizarr/j/{invite.code}"' in table
    )
    public = admin_client.get(f"/emby/connect/{invite.code}").text
    assert "family@example.com" in public
    assert "PRIVATE_LABEL" not in public and "PRIVATE_NOTE" not in public


def test_settings_password_is_encrypted_not_echoed_and_blank_preserves(
    admin_client, mail_setup
):
    password = Settings.query.filter_by(key=mail.PREFIX + "password").one().value
    assert password != CONFIG["password"]
    assert CONFIG["password"] not in admin_client.get("/settings/invitation-email").text
    data = {**CONFIG, "password": ""}
    response = admin_client.post("/settings/invitation-email", data=data, headers=HX)
    assert response.status_code == 200
    assert (
        Settings.query.filter_by(key=mail.PREFIX + "password").one().value == password
    )
    assert CONFIG["password"] not in response.text
    assert not FakeSMTP.messages


@pytest.mark.parametrize(
    "changes",
    [
        {"public_url": "javascript:alert(1)"},
        {"public_url": "https://user:pass@example.com"},
        {"from_email": "sender@example.com\r\nBcc: victim@example.com"},
        {"security": "none"},
        {"port": "70000"},
        {"host": "smtp.example.com/path"},
    ],
)
def test_invalid_email_configuration_rejected(admin_client, mail_setup, changes):
    response = admin_client.post(
        "/settings/invitation-email", data={**CONFIG, **changes}, headers=HX
    )
    assert response.status_code == 400
    assert CONFIG["password"] not in response.text
    assert mail.settings()["public_url"] == CONFIG["public_url"]
    assert not FakeSMTP.messages


@pytest.mark.parametrize(
    "changes",
    [
        {"recipient_email": "not-email"},
        {"recipient_email": ""},
        {"unlimited": "true"},
        {"private_note": "x" * 2001},
    ],
)
def test_invalid_recipient_does_not_create_or_send(admin_client, mail_setup, changes):
    response, _data = create(admin_client, mail_setup, **changes)
    assert response.status_code == 400
    assert Invitation.query.count() == 0 and not FakeSMTP.messages


@pytest.mark.parametrize(
    "failure, state",
    [
        ("connect", "failed"),
        ("login", "failed"),
        ("unicode", "failed"),
        ("refused", "failed"),
        ("lost", "unknown"),
    ],
)
def test_delivery_failure_preserves_invite_and_explicit_retry(
    admin_client, mail_setup, session, caplog, failure, state
):
    FakeSMTP.failure = failure
    response, data = create(admin_client, mail_setup)
    assert response.status_code == 200
    invite = Invitation.query.one()
    assert invite.email_status == state and invite.email_sent_at is None
    assert "SENSITIVE" not in response.text and "SENSITIVE" not in caplog.text
    assert User.query.count() == 0
    FakeSMTP.failure = None
    # Reload/replayed create must not send again after an ambiguous failure.
    admin_client.post("/invite", data=data, headers=HX)
    assert not FakeSMTP.messages
    invite.email_attempted_at = datetime.now(UTC) - timedelta(seconds=61)
    session.commit()
    sent = send_again(admin_client, invite)
    assert "accepted by your mail server" in sent.text
    assert len(FakeSMTP.messages) == 1 and Invitation.query.count() == 1
    assert invite.code in FakeSMTP.messages[0][0].get_content()


def test_duplicate_send_token_and_concurrent_claim_do_not_resend(
    admin_client, mail_setup, session
):
    response, _ = create(admin_client, mail_setup, send_email="")
    invite = Invitation.query.one()
    token = field(response.text, "email_token")
    # Simulate another worker entering while the first transport owns the lease.
    FakeSMTP.nested = staticmethod(
        lambda: mail.send_invitation(invite, "different-key")
    )
    first = admin_client.post(
        f"/invite/{invite.id}/email", data={"email_token": token}, headers=HX
    )
    assert first.status_code == 200 and len(FakeSMTP.messages) == 1
    invite.email_attempted_at = datetime.now(UTC) - timedelta(seconds=61)
    session.commit()
    admin_client.post(
        f"/invite/{invite.id}/email", data={"email_token": token}, headers=HX
    )
    assert len(FakeSMTP.messages) == 1


def test_stale_send_is_unknown_and_only_explicit_resend_recovers(
    admin_client, mail_setup, session
):
    response, _ = create(admin_client, mail_setup, send_email="")
    invite = Invitation.query.one()
    invite.email_status = "sending"
    invite.email_request_key = "interrupted"
    invite.email_attempted_at = datetime.now(UTC) - timedelta(minutes=5)
    session.commit()
    page = admin_client.post("/invite/table").text
    assert "Delivery is unconfirmed" in page and not FakeSMTP.messages
    assert send_again(admin_client, invite).status_code == 200
    assert len(FakeSMTP.messages) == 1


def test_expired_used_disabled_and_missing_token_do_not_send(
    admin_client, mail_setup, session
):
    response, _ = create(admin_client, mail_setup, send_email="")
    invite = Invitation.query.one()
    assert admin_client.post(f"/invite/{invite.id}/email", data={}).status_code == 200
    assert not FakeSMTP.messages
    email_token = field(response.text, "email_token")

    def post_send():
        return admin_client.post(
            f"/invite/{invite.id}/email", data={"email_token": email_token}, headers=HX
        )

    invite.used = True
    session.commit()
    assert "expired or been used" in post_send().text
    invite.used = False
    invite.expires = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert "expired or been used" in post_send().text
    invite.expires = None
    session.commit()
    mail.save_settings({**CONFIG, "enabled": ""})
    assert "Configure and enable" in send_again(admin_client, invite).text
    assert not FakeSMTP.messages


def test_existing_link_only_invites_work_without_mail_settings(admin_client, session):
    server = MediaServer(
        name="Jellyfin",
        server_type="jellyfin",
        url="http://unused.invalid",
        api_key="test",
    )
    session.add(server)
    session.commit()
    response = admin_client.post(
        "/invite", data={"server_ids": str(server.id), "expires": "never"}, headers=HX
    )
    assert response.status_code == 200
    invite = Invitation.query.one()
    assert invite.recipient_email is None and invite.email_status is None


def test_old_send_replay_after_new_resend_still_does_not_send(
    admin_client, mail_setup, session
):
    response, _ = create(admin_client, mail_setup, send_email="")
    invite = Invitation.query.one()
    first_token = field(response.text, "email_token")
    admin_client.post(
        f"/invite/{invite.id}/email", data={"email_token": first_token}, headers=HX
    )
    invite.email_attempted_at = datetime.now(UTC) - timedelta(seconds=61)
    session.commit()
    send_again(admin_client, invite)
    assert len(FakeSMTP.messages) == 2
    second_key = invite.email_request_key
    invite.email_attempted_at = datetime.now(UTC) - timedelta(seconds=61)
    session.commit()
    admin_client.post(
        f"/invite/{invite.id}/email", data={"email_token": first_token}, headers=HX
    )
    assert len(FakeSMTP.messages) == 2
    assert invite.email_status == "sent" and invite.email_request_key == second_key


@pytest.mark.parametrize("security", ["ssl", "none"])
def test_tls_and_trusted_relay_delivery(admin_client, mail_setup, security):
    config = {
        **CONFIG,
        "security": security,
        "port": "465" if security == "ssl" else "25",
    }
    if security == "none":
        config.update(username="", password="", clear_password="true")
    mail.save_settings(config)
    response, _ = create(admin_client, mail_setup)
    assert response.status_code == 200
    assert Invitation.query.one().email_status == "sent"
    assert len(FakeSMTP.messages) == 1
    _, _, kwargs = FakeSMTP.connections[0]
    assert ("context" in kwargs) == (security == "ssl")
