"""Explicit diagnostic email through the browser, using only a fake SMTP server."""
# ruff: noqa: F811 -- imported pytest fixtures are injected by parameter name.

import os
import threading
from pathlib import Path

from playwright.sync_api import expect

from app.extensions import db
from app.models import Invitation, InvitationEmailTest, User
from tests.e2e.test_invitation_email_e2e import (
    configure_mail,
    email_admin,  # noqa: F401
    no_media_health_requests,  # noqa: F401
    open_settings,
)
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.test_invitation_email import CONFIG, FakeSMTP


def capture(page, filename):
    if output := os.environ.get("WIZARR_TEST_EMAIL_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        if page.viewport_size["width"] < 600:
            page.screenshot(path=str(Path(output) / filename), animations="disabled")
        else:
            page.locator("#invitation-email-test").screenshot(
                path=str(Path(output) / filename), animations="disabled"
            )


def test_test_email_uses_saved_settings_without_creating_invitation(email_admin):
    page, _server_id = email_admin
    page.set_viewport_size({"width": 1440, "height": 1100})
    configure_mail(page)
    # A test must never silently submit or use pending edits in the settings form.
    page.locator("#mail_host").fill("unsaved.invalid")
    page.locator("#mail_from_email").fill("unsaved@example.com")
    panel = page.locator("#invitation-email-test")
    panel.get_by_label("Test recipient", exact=True).fill("reader@example.com")
    panel.get_by_role("button", name="Send test email", exact=True).click()
    expect(
        panel.get_by_text("SMTP accepted — inbox delivery is not confirmed", exact=True)
    ).to_be_visible()
    expect(
        panel.get_by_text("smtp.example.com:587 (STARTTLS)", exact=True)
    ).to_be_visible()
    expect(panel.get_by_text("invites@example.com", exact=True)).to_be_visible()
    expect(panel.get_by_text("reader@example.com", exact=True)).to_be_visible()
    expect(panel.get_by_text("Submission accepted", exact=True)).to_be_visible()
    expect(page.locator("#mail_host")).to_have_value("unsaved.invalid")
    assert len(FakeSMTP.messages) == 1
    message, envelope = FakeSMTP.messages[0]
    assert message["Subject"] == "Wizarr test email"
    assert envelope == {
        "from_addr": "invites@example.com",
        "to_addrs": ["reader@example.com"],
    }
    expect(panel.get_by_text(str(message["Message-ID"]), exact=True)).to_be_visible()
    assert "PRIVATE-SMTP-PASSWORD" not in panel.inner_text()
    db.session.expire_all()
    assert Invitation.query.count() == 0 and User.query.count() == 0
    assert InvitationEmailTest.query.count() == 1
    capture(page, "test-email-accepted-desktop.png")
    # The receipt records the transport used at the time, not today's edits.
    page.get_by_role("button", name="Home", exact=True).click()
    open_settings(page)
    panel = page.locator("#invitation-email-test")
    expect(panel.get_by_text(str(message["Message-ID"]), exact=True)).to_be_visible()
    expect(page.locator("#mail_password")).to_have_value("")


def test_test_email_auth_failure_is_specific_and_safe_on_phone(email_admin):
    page, _server_id = email_admin
    configure_mail(page)
    page.set_viewport_size({"width": 390, "height": 844})
    FakeSMTP.failure = "login"
    panel = page.locator("#invitation-email-test")
    panel.get_by_label("Test recipient", exact=True).fill("reader@example.com")
    panel.get_by_role("button", name="Send test email", exact=True).click()
    expect(panel.get_by_text("Test failed", exact=True)).to_be_visible()
    expect(panel.get_by_text("SMTP login", exact=True)).to_be_visible()
    expect(panel.get_by_text("535", exact=True)).to_be_visible()
    expect(
        panel.get_by_text("SMTP authentication failed.", exact=False)
    ).to_be_visible()
    assert "SENSITIVE" not in panel.inner_text()
    assert CONFIG["password"] not in page.locator("body").inner_text()
    assert not FakeSMTP.messages
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    db.session.expire_all()
    assert Invitation.query.count() == 0 and User.query.count() == 0
    panel.evaluate("el => el.scrollIntoView({block: 'start'})")
    capture(page, "test-email-failed-mobile.png")
    panel.locator("dd").last.evaluate(
        "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
    )
    expect(panel.locator("dd").last).to_be_in_viewport(ratio=1)
    capture(page, "test-email-trace-mobile.png")


def test_test_email_shows_busy_progress_and_disables_repeat_click(
    email_admin, monkeypatch
):
    page, _server_id = email_admin
    configure_mail(page)
    started, release = threading.Event(), threading.Event()
    original = FakeSMTP.send_message

    def blocked_send(self, message, **kwargs):
        started.set()
        assert release.wait(10), "Browser did not release the fake SMTP transport"
        return original(self, message, **kwargs)

    monkeypatch.setattr(FakeSMTP, "send_message", blocked_send)
    panel = page.locator("#invitation-email-test")
    panel.get_by_label("Test recipient", exact=True).fill("reader@example.com")
    button = panel.get_by_role("button", name="Send test email", exact=True)
    expect(panel.locator("#email-test-progress")).to_be_hidden()
    try:
        button.click()
        assert started.wait(2)
        expect(button).to_be_disabled()
        expect(panel.locator("#email-test-progress")).to_be_visible()
        expect(panel.locator("#email-test-progress")).to_have_css("opacity", "1")
        assert not FakeSMTP.messages
    finally:
        release.set()
    expect(
        panel.get_by_text("SMTP accepted — inbox delivery is not confirmed", exact=True)
    ).to_be_visible()
    expect(button).to_be_enabled()
    assert len(FakeSMTP.messages) == 1
