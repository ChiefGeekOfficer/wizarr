"""Targeted invitation email through the real browser; SMTP is always fake."""

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import Invitation, MediaServer
from app.services import invitation_email as mail
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.test_invitation_email import CONFIG, FakeSMTP


@pytest.fixture(autouse=True)
def no_media_health_requests(monkeypatch):
    monkeypatch.setattr("app.services.media.service.get_all_server_health", dict)
    monkeypatch.setattr("app.blueprints.admin.routes.get_now_playing_all_servers", list)


@pytest.fixture
def email_admin(invite_admin, monkeypatch):  # noqa: F811
    FakeSMTP.messages = []
    FakeSMTP.connections = []
    FakeSMTP.failure = None
    FakeSMTP.nested = None
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)
    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="test",
    )
    db.session.add(server)
    db.session.commit()
    yield invite_admin, server.id


def capture(page, filename):
    if output := os.environ.get("WIZARR_EMAIL_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / filename), animations="disabled")


def open_settings(page):
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("button", name="Invitation email", exact=True).click()
    expect(page.locator("#mail_host")).to_be_visible()


def test_slow_general_settings_cannot_replace_selected_email_tab(email_admin):
    page, _server_id = email_admin
    pending = []
    page.route("**/settings/general", lambda route: pending.append(route))
    with page.expect_request("**/settings/general"):
        page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("button", name="Invitation email", exact=True).click()
    expect(page.locator("#mail_host")).to_be_visible()
    assert len(pending) == 1
    pending[0].fulfill(status=200, body='<div id="stale-general">Old tab</div>')
    # Let any queued HTMX response/swap work run after the late response.
    page.wait_for_timeout(300)
    expect(page.locator("#mail_host")).to_be_visible()
    expect(page.locator("#stale-general")).to_have_count(0)


def configure_mail(page):
    open_settings(page)
    page.get_by_label("Enable invitation email", exact=True).check()
    for field in (
        "public_url",
        "host",
        "port",
        "username",
        "from_email",
        "from_name",
        "password",
    ):
        page.locator(f"#mail_{field}").fill(CONFIG[field])
    page.get_by_role("button", name="Save email settings", exact=True).click()
    expect(page.get_by_role("status")).to_have_text(
        "Email settings saved. No email was sent."
    )
    expect(page.locator("#mail_password")).to_have_value("")
    assert not FakeSMTP.messages


def fill_invite(page, server_id, code):
    page.get_by_role("button", name="Invitations", exact=True).click()
    page.locator("#newInviteBtn").click()
    page.locator("#recipient_name").fill("Aunt Jane")
    page.locator("#recipient_email").fill("jane@example.com")
    page.locator("#private_note").fill("Family reunion — invited by Sam")
    page.locator("#code").fill(code)
    page.locator("#expires").select_option("week")
    for checkbox in page.locator('input[name="server_ids"]').all():
        wanted = checkbox.get_attribute("value") == str(server_id)
        if checkbox.is_checked() != wanted:
            page.locator(f'label[for="{checkbox.get_attribute("id")}"]').click()
    page.get_by_label("Email this invitation when created", exact=True).check()


def assert_onscreen(locator, page):
    box = locator.bounding_box()
    assert (
        box
        and box["y"] >= 0
        and box["y"] + box["height"] <= page.viewport_size["height"]
    )


def test_email_settings_create_delivery_and_private_note(email_admin):
    page, server_id = email_admin
    page.set_viewport_size({"width": 1440, "height": 1100})
    configure_mail(page)
    page.set_viewport_size({"width": 1440, "height": 1550})
    page.locator("#content").evaluate("el => { el.scrollTop = 0; }")
    capture(page, "invitation-email-settings.png")
    page.set_viewport_size({"width": 1440, "height": 1100})
    fill_invite(page, server_id, "JANE2026")
    page.locator("#recipient_name").scroll_into_view_if_needed()
    capture(page, "invitation-recipient-desktop.png")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    modal = page.locator("#inviteModalContent")
    expect(
        modal.get_by_text("Submitted — accepted by your mail server.", exact=False)
    ).to_be_visible()
    expect(page.locator("#link")).to_have_value(
        "https://invite.example.com/wizarr/j/JANE2026"
    )
    assert len(FakeSMTP.messages) == 1
    assert "Family reunion" not in FakeSMTP.messages[0][0].as_string()
    expect(modal.locator('[id^="modal-invitation-delivery-"]')).to_have_count(1)
    capture(page, "invitation-email-sent.png")
    modal.get_by_role("button", name="Close", exact=True).click()
    page.locator("#invite_search").fill("reunion")
    card = page.locator(".invite-card")
    expect(card).to_have_count(1)
    card.locator("summary").filter(has_text="Details").click()
    expect(
        card.get_by_text("Family reunion — invited by Sam", exact=True)
    ).to_be_visible()
    expect(card.locator('[id^="list-invitation-delivery-"]')).to_have_count(1)
    capture(page, "invitation-recipient-details.png")
    # Explicit resend uses the same invitation and returns to the filtered list.
    record = Invitation.query.filter_by(code="JANE2026").one()
    record.email_attempted_at = datetime.now(UTC) - timedelta(seconds=61)
    db.session.commit()
    page.once("dialog", lambda dialog: dialog.accept())
    with page.expect_response(lambda response: "/invite/table" in response.url):
        card.get_by_role("button", name="Resend invitation email", exact=True).click()
    expect(card).to_have_count(1)
    expect(page.locator("#invite_search")).to_have_value("reunion")
    assert len(FakeSMTP.messages) == 2
    assert Invitation.query.count() == 1
    # Open the public acceptance page in the same origin; private admin text is absent.
    base = page.url.split("/admin")[0]
    page.goto(base + "/emby/connect/JANE2026")
    page.locator("#accept-invite-btn").click()
    expect(page.locator("#form-screen")).to_have_css("opacity", "1")
    expect(page.locator('input[name="email"]')).to_have_value("jane@example.com")
    page.locator('input[name="email"]').fill("corrected@example.com")
    expect(page.locator('input[name="email"]')).to_have_value("corrected@example.com")
    assert "Family reunion" not in page.locator("body").inner_text()
    assert "Aunt Jane" not in page.locator("body").inner_text()


def test_mobile_recipient_form_and_delivery_keep_actions_reachable(email_admin):
    page, server_id = email_admin
    # Configure on the server, but still use only the fake transport.
    mail.save_settings(CONFIG)
    page.set_viewport_size({"width": 390, "height": 844})
    fill_invite(page, server_id, "PHONE2026")
    create = page.get_by_role("button", name="Create Invitation", exact=True)
    assert_onscreen(create, page)
    page.locator("#recipient_name").scroll_into_view_if_needed()
    capture(page, "invitation-recipient-mobile.png")
    create.click()
    modal = page.locator("#inviteModalContent")
    expect(
        modal.get_by_text("Submitted — accepted by your mail server.", exact=False)
    ).to_be_visible()
    assert_onscreen(modal.get_by_role("button", name="Close", exact=True), page)
    assert_onscreen(
        modal.get_by_role("button", name="Create Another", exact=True), page
    )
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert len(FakeSMTP.messages) == 1
    capture(page, "invitation-email-sent-mobile.png")


def test_email_validation_errors_are_visible_without_side_effects(email_admin):
    page, server_id = email_admin
    configure_mail(page)
    page.locator("#mail_security").select_option("none")
    page.get_by_role("button", name="Save email settings", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text("Use TLS when authenticating")
    expect(page.locator("#mail_password")).to_have_value("")
    assert not FakeSMTP.messages
    fill_invite(page, server_id, "CHECK2026")
    page.locator("#recipient_email").fill("")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#inviteModalContent").get_by_role("alert")).to_contain_text(
        "Enter a recipient email before choosing email delivery."
    )
    expect(page.locator("#recipient_name")).to_have_value("Aunt Jane")
    expect(page.locator("#private_note")).to_have_value(
        "Family reunion — invited by Sam"
    )
    assert not FakeSMTP.messages
    assert Invitation.query.count() == 0
    expect(page.locator("#code")).to_have_value("CHECK2026")
    expect(page.locator(f"#srv{server_id}")).to_be_checked()
    expect(page.locator('input[name="server_ids"]:checked')).to_have_count(1)
    page.locator("#recipient_email").fill("jane@example.com")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_have_value(
        "https://invite.example.com/wizarr/j/CHECK2026"
    )
    assert len(FakeSMTP.messages) == 1
    db.session.expire_all()
    assert Invitation.query.count() == 1
