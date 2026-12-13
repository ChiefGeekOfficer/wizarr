"""Member sign-in, password selection and sync review with real CSRF protection."""

import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.models import Identity, MediaServer, Settings, User
from app.services import invitation_email, portal_auth, portal_sync
from app.services.portal_extras import PortalRequest
from tests.e2e.test_auth_flows_csrf_e2e import guarded_url  # noqa: F401
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401


def capture(page, name):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if directory := os.environ.get("WIZARR_PORTAL_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(Path(directory) / name), full_page=True, animations="disabled"
        )


@pytest.fixture
def portal_inbox(session, admin_user, monkeypatch):
    identity = Identity(primary_email="jane@example.org")
    users = []
    for service in ("emby", "jellyfin"):
        server = MediaServer(
            name=f"Family {service.capitalize()}",
            server_type=service,
            url=f"https://{service}.invalid",
            api_key="private-api-key",
        )
        user = User(
            username="Jane",
            server=server,
            identity=identity,
            identity_link_source="manual",
            email=identity.primary_email,
            token=f"private-{service}",
            remote_user_id=f"private-{service}",
            code="private-code",
            notes="private-note",
        )
        user.set_accessible_libraries(["Movies", "TV"] if service == "emby" else ["TV"])
        users.append(user)
    session.add(Settings(key="portal_requests_enabled", value="true"))
    session.add(Settings(key="member_name", value="My Terawhat"))
    session.add_all(users)
    session.flush()
    portal_auth.grant_portal(users, True)
    session.commit()

    inbox = []
    monkeypatch.setattr(
        invitation_email,
        "settings",
        lambda: {
            "enabled": "true",
            "host": "mail.example.org",
            "from_email": "portal@example.org",
            "public_url": "https://accounts.example.org",
        },
    )
    monkeypatch.setattr(
        portal_auth,
        "_deliver",
        lambda message, *_: inbox.append(message.get_content()),
    )
    monkeypatch.setattr(portal_sync, "sync_available", lambda accounts: True)
    monkeypatch.setattr(
        portal_sync,
        "preview_sync",
        lambda accounts: portal_sync.SyncPlan(*accounts, ["Add Movies"], "reviewed"),
    )
    return inbox


@pytest.mark.parametrize("width", [390, 1440])
def test_member_portal(page, guarded_url, portal_inbox, width, monkeypatch):  # noqa: F811
    page.set_viewport_size({"width": width, "height": 960})
    page.goto(f"{guarded_url}/login")
    page.get_by_role("link", name="Manage my media account").click()
    capture(page, f"login-{width}.png")
    page.get_by_label("Email address").fill("jane@example.org")
    page.get_by_role("button", name="Send sign-in code").click()
    expect(page.get_by_role("heading", name="Check your inbox")).to_be_visible()
    link = re.search(r"/account/confirm\?token=[\w-]+", portal_inbox[0])
    assert link
    page.goto(guarded_url + link.group())
    page.get_by_role("button", name="Sign in to my account").click()
    expect(page.get_by_role("heading", name="My account")).to_be_visible()
    expect(page.get_by_text("Movies", exact=True)).to_be_visible()
    assert "private-" not in page.content()
    capture(page, f"account-{width}.png")
    page.get_by_text("Change password", exact=True).click()
    page.locator('input[name="account_ids"]').first.check()
    page.locator("#password").fill("new-test-password")
    page.locator("#confirm_password").fill("new-test-password")

    def change(accounts, selected, password):
        assert selected == [accounts[0].id] and password == "new-test-password"
        return [portal_sync.PasswordResult(accounts[0], True)]

    monkeypatch.setattr(portal_sync, "change_password", change)
    page.get_by_role("button", name="Save password").click()
    expect(page.get_by_text("Updated", exact=True)).to_be_visible()
    assert "new-test-password" not in page.content()

    applied = []
    monkeypatch.setattr(
        portal_sync, "apply_sync", lambda accounts, token: applied.append(token)
    )
    page.get_by_role("button", name="Preview changes").click()
    expect(page.get_by_text("Add Movies")).to_be_visible()
    assert not applied
    page.get_by_role("button", name="Toggle color theme").click()
    expect(page.locator("html")).to_have_class("dark")
    capture(page, f"review-dark-{width}.png")
    page.get_by_role("button", name="Apply changes to Jellyfin").click()
    expect(page.get_by_role("status")).to_contain_text("Access synchronized")
    assert applied == ["reviewed"]
    page.get_by_label("Request type").select_option("library")
    page.get_by_label("Details", exact=True).fill("Please add Documentaries.")
    page.get_by_role("button", name="Send request").click()
    expect(page.get_by_text("Awaiting review")).to_be_visible()
    page.get_by_role("button", name="Sign out").click()
    expect(page.get_by_role("button", name="Send sign-in code")).to_be_visible()
    assert "jane@example.org" not in page.content()


def test_admin_portal_controls(invite_admin, session):  # noqa: F811
    page = invite_admin
    page.set_viewport_size({"width": 390, "height": 844})
    account = User(
        username="Jane",
        email="jane@example.org",
        server=MediaServer.query.filter_by(name="EMPTY").one(),
        token="jane",
        remote_user_id="jane",
        code="invite",
    )
    session.add(account)
    session.commit()
    users = page.get_by_role("button", name="Users", exact=True)
    users.click()
    details = page.get_by_title("View details", exact=True)
    details.click()
    portal = page.get_by_text("Self-service portal", exact=True)
    expect(portal).to_be_visible()
    enable = page.get_by_role(
        "switch", name=re.compile("Portal access for"), checked=False
    )
    revoke = page.get_by_role(
        "switch", name=re.compile("Portal access for"), checked=True
    )
    enable.click()
    expect(revoke).to_be_visible()
    assert portal_auth.portal_granted(account)
    capture(page, "admin-390.png")
    page.get_by_role("button", name="Close user details").click()

    session.add(PortalRequest(user_id=account.id, kind="library", details="Movies"))
    session.commit()
    page.get_by_role("button", name="Home", exact=True).click()
    page.get_by_role("button", name="Review requests").click()
    requests = page.locator("#portal-requests")
    expect(requests).to_contain_text("Movies")
    expect(page).to_have_url(re.compile(r"#users$"))
    requests.get_by_role("button", name="Edit user").click()
    expect(page.locator("#modal-user")).to_contain_text("Edit user")
    page.get_by_role("button", name="Close user details").click()
    requests.get_by_role("button", name="Decline").click()
    expect(requests).to_be_empty()
    session.expire_all()
    assert session.get(PortalRequest, account.id).status == "declined"

    details.click()
    expect(portal).to_be_visible()
    revoke.click()
    expect(enable).to_be_visible()
    session.expire_all()
    assert not portal_auth.portal_granted(account)


def test_admin_portal_server_request(invite_admin, session):  # noqa: F811
    """Requests submitted before opt-out can still be reviewed and resolved."""
    page = invite_admin
    account = User(
        username="Jane",
        email="jane@example.org",
        server=MediaServer.query.filter_by(name="EMPTY").one(),
        token="jane",
        remote_user_id="jane",
        code="invite",
    )
    session.add(
        MediaServer(
            name="Family",
            server_type="emby",
            url="https://family.invalid",
            api_key="test",
        )
    )
    session.add(PortalRequest(user=account, kind="server", details="Please add Family"))
    session.commit()
    page.get_by_role("button", name="Users", exact=True).click()
    requests = page.locator("#portal-requests")
    requests.get_by_role("button", name="Invite to another server").click()
    dialog = page.locator("#invite-modal #invite-dialog")
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Family")
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    requests.get_by_role("button", name="Mark complete").click()
    expect(requests).to_be_empty()
    session.expire_all()
    assert session.get(PortalRequest, account.id).status == "completed"
    page.get_by_role("button", name="Home", exact=True).click()
    expect(page.get_by_role("heading", name="Dashboard")).to_be_visible()
    expect(page.get_by_role("button", name="Review requests")).to_have_count(0)


@pytest.mark.parametrize("width", [390, 1440])
def test_cross_device_code(page, browser, guarded_url, portal_inbox, width):  # noqa: F811
    page.set_viewport_size({"width": width, "height": 960})
    page.goto(f"{guarded_url}/")
    expect(page.get_by_text("My Terawhat", exact=True)).to_be_visible()
    page.get_by_label("Email address").fill("jane@example.org")
    page.get_by_role("button", name="Send sign-in code").click()
    expect(page.get_by_label("6-digit code")).to_be_visible()
    capture(page, f"code-{width}.png")
    code = re.search(r"\b[0-9]{6}\b", portal_inbox[0])
    link = re.search(r"/account/confirm\?token=[\w-]+", portal_inbox[0])
    assert code and link
    phone = browser.new_page(viewport={"width": 390, "height": 844})
    try:
        phone.goto(guarded_url + link.group())
        confirm = phone.get_by_role("button", name="Sign in to my account")
        expect(confirm).to_be_visible()
        page.get_by_label("6-digit code").fill(code.group())
        page.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.get_by_role("heading", name="My account")).to_be_visible()
        confirm.click()
        expect(phone.get_by_role("alert")).to_contain_text("invalid or has expired")
    finally:
        phone.close()
