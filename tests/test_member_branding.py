"""Member branding follows settings without changing administrator or SMTP identity."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from flask import render_template_string

from app.models import Settings
from app.services import emby_setup_email, invitation_email, portal_auth
from app.services.branding import member_name

CONFIG = {
    "enabled": "true",
    "host": "smtp.example.org",
    "from_email": "admin@example.org",
    "public_url": "https://media.example.org/subpath",
}


def _configure(admin_client, name):
    return admin_client.post(
        "/settings/general",
        headers={"HX-Request": "true"},
        data={
            "server_name": "Admin Media",
            "member_name": name,
            "expiry_action": "disable",
        },
    )


def test_member_name_fallback_and_cache_invalidation(admin_client, app):
    assert member_name() == "Wizarr"
    assert "Member site name" in _configure(admin_client, "  My Books & TV  ").text
    assert member_name() == "My Books & TV"
    with app.test_request_context("/account"):
        assert (
            render_template_string("{{ server_name }} | {{ member_name }}")
            == "Admin Media | My Books &amp; TV"
        )
    _configure(admin_client, "")
    assert member_name() == "Admin Media"


@pytest.mark.parametrize("invalid", ["Brand\r\nBcc: someone@example.org", "x" * 81])
def test_invalid_member_name_does_not_replace_brand(admin_client, invalid):
    _configure(admin_client, "My Media")
    _configure(admin_client, invalid)
    assert member_name() == "My Media"


def test_header_safe_legacy_display_name(session):
    session.add(Settings(key="server_name", value="Evil\r\nBcc: nobody@example.org"))
    session.commit()
    assert member_name() == "Wizarr"


def test_portal_signin_code_and_account_verification_emails(admin_client, monkeypatch):
    _configure(admin_client, "My Media")
    delivered = []
    monkeypatch.setattr(invitation_email, "settings", lambda: CONFIG)
    monkeypatch.setattr(
        portal_auth, "_deliver", lambda message, *_: delivered.append(message)
    )
    path = "/account/confirm?token=private"
    portal_auth.send_link("member@example.org", path, "Sign in", "", code="001234")
    login = delivered.pop()
    assert login["From"].addresses[0].display_name == "My Media"
    assert "My Media" in login["Subject"]
    assert "001234" not in login["Subject"]
    body = login.get_content()
    assert "001234" in body and "10 minutes" in body
    assert "15 minutes" not in body
    assert CONFIG["public_url"] + path in body.splitlines()
    portal_auth.send_link(
        "member@example.org",
        "/account/email-confirm",
        "Verify email",
        "Verify this address",
    )
    confirm = delivered.pop().get_content()
    assert "Verify this address" in confirm and "15 minutes" in confirm
    assert "001234" not in confirm


def test_invitation_and_setup_mail_keep_configured_sender(admin_client):
    _configure(admin_client, "My Media")
    config = {**CONFIG, "from_name": "Configured Mailer"}
    record = SimpleNamespace(
        id=123,
        code="ABCDEF",
        recipient_email="member@example.org",
        emby_account_mode="optional",
        expires=None,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    for service in (invitation_email, emby_setup_email):
        message = service._message(record, config, "nonce")
        assert message["From"].addresses[0].display_name == "Configured Mailer"
        assert "My Media" in message["Subject"]
        assert "My Media" in message.get_content()
        assert CONFIG["public_url"] in message.get_content()
