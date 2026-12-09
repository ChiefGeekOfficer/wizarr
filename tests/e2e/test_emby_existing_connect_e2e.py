"""Connect-only setup reuses an existing user through real browser routes."""

import os
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import (
    EmbyConnectOnboarding,
    EmbyConnectSetup,
    Invitation,
    MediaServer,
    User,
)
from tests.e2e.test_emby_lan_visibility_e2e import no_external_services  # noqa: F401
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401

UID = "existing-exact-emby-id"


class ExistingEmby:
    def __init__(self):
        self.user = {
            "Id": UID,
            "Name": "Existing family member",
            "Policy": {
                "IsHidden": True,
                "EnableAllFolders": False,
                "EnabledFolders": ["family-movies"],
                "EnableRemoteAccess": True,
            },
        }
        self.calls = []
        self.pending = False
        self.unavailable = False

    def request(self, _client, method, path, **kwargs):
        self.calls.append((method, path, deepcopy(kwargs)))
        if method == "GET" and path == f"/Users/{UID}":
            if self.unavailable:
                raise ConnectionError("Private server failure must not reach the UI")
            return deepcopy(self.user)
        if method == "POST" and path == f"/Users/{UID}/Connect/Link":
            assert not self.user.get("ConnectUserName"), (
                "Never overwrite an established link"
            )
            assert kwargs["params"] == {"ConnectUsername": "connect@example.com"}
            self.user.update(
                ConnectUserName="connectfamily", ConnectLinkType="LinkedUser"
            )
            return {
                "IsPending": self.pending,
                "IsNewUserInvitation": False,
                "GuestDisplayName": "connectfamily",
            }
        raise AssertionError(f"Unexpected existing-account operation: {method} {path}")


@pytest.fixture
def existing_setup(invite_admin, monkeypatch):  # noqa: F811
    page = invite_admin
    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="https://unused.invalid",
        api_key="PRIVATE-ADMIN-KEY",
    )
    invitation = Invitation(code="ORIGINALINVITE", servers=[server], used=False)
    user = User(
        username="Existing family member",
        email="contact@example.com",
        token=UID,
        code="ORIGINALINVITE",
        server=server,
        notes="Household account",
        expires=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=90),
    )
    db.session.add_all([server, invitation, user])
    db.session.flush()
    setup = EmbyConnectSetup(
        code="a" * 64,
        user_id=user.id,
        server_id=server.id,
        external_user_id=UID,
        username=user.username,
        email=user.email,
        state="connect_details",
        expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(days=7),
    )
    db.session.add(setup)
    db.session.commit()
    original = {
        column.name: getattr(user, column.name) for column in User.__table__.columns
    }
    remote = ExistingEmby()
    monkeypatch.setattr(
        "app.services.emby_existing_connect.connect_request", remote.request
    )
    monkeypatch.setattr(
        "app.services.emby_account_status.connect_request", remote.request
    )
    url = urlsplit(page.url)
    return (
        page,
        f"{url.scheme}://{url.netloc}/emby/setup/{setup.code}",
        setup,
        remote,
        original,
    )


def screenshot(page, name):
    if output := os.getenv("EMBY_EXISTING_SCREENSHOTS"):
        path = Path(output)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(path / f"{name}.png"), full_page=True, animations="disabled"
        )


def assert_account_preserved(setup, remote, original):
    db.session.expire_all()
    user = db.session.get(User, setup.user_id)
    assert {
        column.name: getattr(user, column.name) for column in User.__table__.columns
    } == original
    assert User.query.count() == 1
    assert Invitation.query.count() == 1
    assert not Invitation.query.one().used
    assert remote.user["Policy"] == {
        "IsHidden": True,
        "EnableAllFolders": False,
        "EnabledFolders": ["family-movies"],
        "EnableRemoteAccess": True,
    }
    assert all(
        path in {f"/Users/{UID}", f"/Users/{UID}/Connect/Link"}
        for _, path, _ in remote.calls
    )


def test_existing_account_email_correction_finish_and_no_provisioning(existing_setup):
    page, url, setup, remote, original = existing_setup
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url)
    expect(
        page.get_by_role(
            "heading", name="Add Emby Connect to your existing account", exact=True
        )
    ).to_be_visible()
    expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
        "contact@example.com"
    )
    assert page.locator('input[type="password"]').count() == 0
    assert page.get_by_role("checkbox").count() == 0
    assert not remote.calls
    db.session.expire_all()
    assert db.session.get(EmbyConnectSetup, setup.id).owner_hash is None
    page.get_by_label("Emby Connect email", exact=True).fill("connect@example.com")
    screenshot(page, "existing-account-email-phone")
    page.get_by_role("button", name="Finish setup", exact=True).click()
    expect(
        page.get_by_role("heading", name="Connect link verified", exact=True)
    ).to_be_visible()
    expect(
        page.get_by_text("You do not need to type the server URL.", exact=False)
    ).to_be_visible()
    assert page.get_by_role("link", name="Continue to the server guide").count() == 0
    assert [path for method, path, _ in remote.calls if method == "POST"] == [
        f"/Users/{UID}/Connect/Link"
    ]
    assert_account_preserved(setup, remote, original)
    assert "PRIVATE-ADMIN-KEY" not in page.content()
    screenshot(page, "existing-account-complete-phone")


@pytest.mark.parametrize(
    "already_linked", [False, True], ids=["pending-new-link", "existing-link"]
)
def test_existing_account_pin_verifies_same_user_without_relinking(
    existing_setup, monkeypatch, already_linked
):
    page, url, setup, remote, original = existing_setup
    remote.pending = True
    if already_linked:
        remote.user.update(
            ConnectUserName="connectfamily", ConnectLinkType="LinkedUser"
        )
    calls = []

    def central(method, path, **kwargs):
        calls.append((method, path))
        if path == "/pin" and method == "POST":
            return {"Pin": "12345", "DeviceId": kwargs["data"]["deviceId"]}
        if path == "/pin" and method == "GET":
            return {"IsConfirmed": True, "IsExpired": False}
        if path == "/pin/authenticate":
            return {"AccessToken": "PRIVATE-CONNECT-TOKEN", "UserId": "connect-id"}
        if path == "/servers":
            return [{"SystemId": "family-server", "AccessKey": "PRIVATE-ACCESS-KEY"}]
        raise AssertionError(path)

    def local(_client, path, _device, _token=None, **kwargs):
        calls.append((kwargs.get("method", "GET"), path))
        if path == "/System/Info/Public":
            return {"Id": "family-server"}
        if path == "/Connect/Exchange":
            return {"AccessToken": "PRIVATE-LOCAL-TOKEN", "LocalUserId": UID}
        if path == "/Users/Me":
            return deepcopy(remote.user)
        if path == "/Sessions/Logout":
            return None
        raise AssertionError(path)

    monkeypatch.setattr("app.services.emby_connect_pin._central", central)
    monkeypatch.setattr("app.services.emby_connect_pin._local", local)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url)
    page.get_by_label("Emby Connect email", exact=True).fill("connect@example.com")
    page.clock.install()
    page.get_by_role("button", name="Finish setup", exact=True).click()
    expect(page.locator("[data-connect-pin-code]")).to_have_text("12345")
    expect(page.locator("[data-poll-countdown]")).to_contain_text("15 seconds")
    if not already_linked:
        expect(
            page.get_by_text(
                "accept Emby’s server-access confirmation email", exact=False
            )
        ).to_be_visible()
        screenshot(page, "existing-account-pin-phone")
    page.clock.fast_forward(15_000)
    expect(
        page.get_by_role("heading", name="Connect link verified", exact=True)
    ).to_be_visible()
    posts = [path for method, path, _ in remote.calls if method == "POST"]
    assert posts == ([] if already_linked else [f"/Users/{UID}/Connect/Link"])
    assert ("POST", "/Sessions/Logout") in calls
    assert "PRIVATE-" not in page.content()
    assert_account_preserved(setup, remote, original)


@pytest.mark.parametrize("denial", ["expired", "revoked", "other-browser"])
def test_unavailable_existing_setup_does_not_reveal_account(
    existing_setup, browser, denial
):
    page, url, setup, remote, original = existing_setup
    if denial == "expired":
        setup.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    elif denial == "revoked":
        setup.revoked_at = datetime.now(UTC).replace(tzinfo=None)
        setup.state = "revoked"
    db.session.commit()
    if denial == "other-browser":
        page.goto(url)
        response = page.request.post(
            url,
            form={"action": "prepare_signup", "connect_email": "connect@example.com"},
        )
        assert response.ok
    context = browser.new_context()
    try:
        other = context.new_page()
        other.goto(url)
        expect(
            other.get_by_role(
                "heading", name="This setup link is unavailable", exact=True
            )
        ).to_be_visible()
        assert "Existing family member" not in other.content()
        assert "Family Emby" not in other.content()
        assert "contact@example.com" not in other.content()
        assert not remote.calls
        assert_account_preserved(setup, remote, original)
    finally:
        context.close()


def test_admin_generates_copies_reuses_and_emails_existing_setup(
    existing_setup, monkeypatch, browser
):
    from app.services.invitation_email import DeliveryResult

    page, _url, seed, remote, original = existing_setup
    db.session.delete(seed)
    db.session.commit()
    deliveries = []
    base = urlsplit(page.url)
    public_url = f"{base.scheme}://{base.netloc}"
    config = {
        "enabled": "true",
        "public_url": public_url,
        "from_name": "Family Media",
        "from_email": "media@example.com",
        "host": "smtp.invalid",
        "port": "587",
        "security": "starttls",
        "password": "",
    }
    monkeypatch.setattr("app.services.invitation_email.settings", lambda: config)

    def deliver(message, recipient, _config, _password):
        deliveries.append((message, recipient))
        return DeliveryResult("sent", None, "accepted", 250)

    monkeypatch.setattr("app.services.invitation_email._deliver", deliver)
    monkeypatch.setattr(
        "app.services.emby_visibility.get_client_for_media_server",
        lambda _server: SimpleNamespace(
            get=lambda _path: SimpleNamespace(json=lambda: deepcopy(remote.user))
        ),
    )
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.get_by_role("button", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{original["id"]}"]')
    card.get_by_role("button", name="Set up Emby Connect", exact=True).click()
    modal = page.locator("#invite-modal")
    expect(
        modal.get_by_role("heading", name="Emby Connect setup", exact=True)
    ).to_be_visible()
    expect(modal.locator("#setup-recipient-email")).to_have_value("contact@example.com")
    modal.locator("#setup-recipient-email").fill("recipient@example.com")
    modal.get_by_role("button", name="Generate setup link", exact=True).click()
    link = modal.get_by_role("textbox", name="Setup link", exact=True)
    expect(link).to_be_visible()
    setup_url = link.input_value()
    assert "/emby/setup/" in setup_url
    assert not any(method == "POST" for method, _, _ in remote.calls)
    assert not deliveries
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    modal.get_by_role("button", name="Copy setup link", exact=True).click()
    expect(modal.get_by_role("button", name="Copied!", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == setup_url
    modal.locator("#setup-recipient-email").fill("different@example.com")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/emby-connect-setup")
        )
    ):
        modal.get_by_role("button", name="Generate setup link", exact=True).click()
    expect(link).to_have_value(setup_url)
    db.session.expire_all()
    setup = EmbyConnectSetup.query.one()
    assert setup.recipient_email == "recipient@example.com"
    modal.get_by_role("button", name="Send setup email", exact=True).click()
    expect(modal.get_by_role("status")).to_contain_text("Email submission finished")
    assert len(deliveries) == 1 and deliveries[0][1] == "recipient@example.com"
    assert setup_url in deliveries[0][0].get_content()
    screenshot(page, "admin-existing-account-setup-desktop")
    context = browser.new_context(viewport={"width": 390, "height": 844})
    try:
        recipient = context.new_page()
        recipient.goto(setup_url)
        recipient.get_by_label("Emby Connect email", exact=True).fill(
            "connect@example.com"
        )
        recipient.get_by_role("button", name="Finish setup", exact=True).click()
        expect(
            recipient.get_by_role("heading", name="Connect link verified", exact=True)
        ).to_be_visible()
    finally:
        context.close()
    modal.get_by_role("button", name="Close", exact=True).click()
    card.get_by_role("button", name="Refresh status", exact=True).click()
    expect(card.locator(".emby-account-status")).to_have_attribute(
        "data-connect-state", "verified"
    )
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_have_count(0)
    card.get_by_role("button", name="View status / history", exact=True).click()
    expect(modal.locator("[data-live-connect-status]")).to_have_attribute(
        "data-live-connect-status", "verified"
    )
    screenshot(page, "admin-existing-account-complete-desktop")
    assert_account_preserved(setup, remote, original)


def test_existing_account_signup_return_links_once_and_keeps_account(existing_setup):
    page, url, setup, remote, original = existing_setup
    page.add_init_script("window.open = () => null")
    page.goto(url)
    page.get_by_label("Emby Connect email", exact=True).fill("connect@example.com")
    page.get_by_role("button", name="Create Emby Connect account", exact=True).click()
    expect(
        page.get_by_role("heading", name="Finish your Connect signup", exact=True)
    ).to_be_visible()
    expect(
        page.get_by_role("link", name="Open Emby signup", exact=True)
    ).to_be_visible()
    assert not remote.calls
    db.session.expire_all()
    assert db.session.get(EmbyConnectSetup, setup.id).state == "connect_waiting"
    assert db.session.get(EmbyConnectSetup, setup.id).owner_hash is not None
    with page.expect_response("**/resume"):
        page.evaluate("""() => {
            Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
            document.dispatchEvent(new Event('visibilitychange'));
            Object.defineProperty(document, 'hidden', {configurable: true, get: () => false});
            document.dispatchEvent(new Event('visibilitychange'));
        }""")
    expect(
        page.get_by_role("heading", name="Connect link verified", exact=True)
    ).to_be_visible()
    before = len(remote.calls)
    assert page.request.post(url + "/resume").ok
    assert len(remote.calls) == before
    assert [method for method, _, _ in remote.calls].count("POST") == 1
    assert_account_preserved(setup, remote, original)


@pytest.mark.parametrize("entry", ["Edit user", "View details"])
def test_existing_user_dialog_hands_control_to_setup_dialog(
    existing_setup, monkeypatch, entry
):
    page, _url, _setup, remote, original = existing_setup
    monkeypatch.setattr(
        "app.services.emby_visibility.get_client_for_media_server",
        lambda _server: SimpleNamespace(
            get=lambda _path: SimpleNamespace(json=lambda: deepcopy(remote.user))
        ),
    )
    monkeypatch.setattr(
        "app.services.user_details.UserDetailsService._build_accounts_info",
        lambda *_args: [],
    )
    page.get_by_role("button", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{original["id"]}"]')
    card.get_by_title(entry, exact=True).click()
    editor = page.locator("#modal")
    expect(editor).to_be_visible()
    editor.get_by_role("button", name="Set up Emby Connect", exact=True).click()
    setup_dialog = page.locator("#invite-modal")
    expect(
        setup_dialog.get_by_role("heading", name="Emby Connect setup", exact=True)
    ).to_be_visible()
    expect(editor).to_be_hidden()
    setup_dialog.get_by_role("button", name="Close", exact=True).click()
    expect(setup_dialog).to_be_empty()
    assert not any(method == "POST" for method, _, _ in remote.calls)


def admin_status_card(page, user_id):
    page.get_by_role("button", name="Users", exact=True).click()
    return page.locator(f'.user-card[data-user-id="{user_id}"]')


def status_capture(page, name):
    if output := os.getenv("EMBY_ADMIN_STATUS_SCREENSHOTS"):
        path = Path(output)
        path.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(path / f"{name}.png"), full_page=True, animations="disabled"
        )


def test_admin_unknown_status_never_offers_setup_before_live_check(existing_setup):
    page, _url, setup, remote, original = existing_setup
    pending = []
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.route("**/emby-connect-status*", lambda route: pending.append(route))
    with page.expect_request("**/emby-connect-status*"):
        card = admin_status_card(page, original["id"])
    expect(card.locator("[data-status-note]")).to_have_text(
        "Checking current Emby status…"
    )
    expect(card.locator("[data-status-refresh]")).to_be_disabled()
    expect(card.locator(".emby-account-status")).to_have_attribute(
        "data-request-state", "loading"
    )
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_have_count(0)
    expect(
        card.get_by_role("button", name="Verify Connect access", exact=True)
    ).to_have_count(0)
    assert len(pending) == 1
    status_capture(page, "status-checking-desktop")
    pending[0].continue_()
    expect(card.locator(".emby-account-status")).to_have_attribute(
        "data-connect-state", "unlinked"
    )
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_be_visible()
    assert remote.calls and all(method == "GET" for method, _, _ in remote.calls)
    assert_account_preserved(setup, remote, original)


@pytest.mark.parametrize("state", ["linked", "pending", "verified"])
def test_admin_linked_states_use_live_exact_id_and_original_invitation_history(
    existing_setup, state
):
    page, _url, setup, remote, original = existing_setup
    from app.services.emby_setup_links import target_key

    remote.user.update(ConnectUserName="connectfamily", ConnectLinkType="LinkedUser")
    setup.active_key = target_key(db.session.get(User, setup.user_id))
    db.session.commit()
    if state == "pending":
        setup.state = "pending"
        setup.connect_name = "connectfamily"
        setup.link_is_pending = True
        db.session.commit()
    if state == "verified":
        db.session.add(
            EmbyConnectOnboarding(
                invitation_id=Invitation.query.one().id,
                server_id=setup.server_id,
                user_id=setup.user_id,
                external_user_id=UID,
                slot="single",
                owner_hash="original-invitation-browser",
                username=setup.username,
                email="contact@example.com",
                connect_email="connect@example.com",
                connect_name="connectfamily",
                state="complete" if state == "verified" else "pending",
                link_is_pending=state == "pending",
                link_is_new_user_invitation=False,
                connect_verified_at=datetime.now(UTC).replace(tzinfo=None)
                if state == "verified"
                else None,
            )
        )
        db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1100})
    card = admin_status_card(page, original["id"])
    expect(card.locator(".emby-account-status")).to_have_attribute(
        "data-connect-state", state
    )
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_have_count(0)
    expect(
        card.get_by_role("button", name="Verify Connect access", exact=True)
    ).to_have_count(0 if state == "verified" else 1)
    status_capture(page, f"user-card-{state}-desktop")
    card.get_by_role("button", name="View status / history", exact=True).click()
    modal = page.locator("#invite-modal")
    expect(modal.locator("[data-live-connect-status]")).to_have_attribute(
        "data-live-connect-status", state
    )
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_have_count(0)
    expect(
        modal.get_by_role("button", name="Send setup email", exact=True)
    ).to_have_count(0)
    expect(
        modal.get_by_role("button", name="Generate verification link", exact=True)
    ).to_have_count(1 if state == "pending" else 0)
    if state == "linked":
        expect(modal.get_by_role("status")).to_have_text(
            "This saved link does not match the current Connect account. Revoke it and generate a verification link."
        )
        expect(
            modal.get_by_role("button", name="Revoke setup link", exact=True)
        ).to_be_visible()
    status_capture(page, f"account-status-{state}-desktop")
    if state == "linked":
        modal.get_by_role("button", name="Revoke setup link", exact=True).click()
        expect(
            modal.get_by_role("button", name="Generate verification link", exact=True)
        ).to_be_visible()
    assert all(method == "GET" for method, _, _ in remote.calls)
    assert_account_preserved(setup, remote, original)


def test_admin_unavailable_retry_and_modal_reopen_always_recheck(existing_setup):
    page, _url, setup, remote, original = existing_setup
    remote.unavailable = True
    page.set_viewport_size({"width": 1440, "height": 1100})
    card = admin_status_card(page, original["id"])
    expect(card.locator(".emby-account-status")).to_have_attribute(
        "data-connect-state", "unavailable"
    )
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_have_count(0)
    assert "Private server failure" not in page.content()
    status_capture(page, "user-card-unavailable-desktop")
    remote.unavailable = False
    card.get_by_role("button", name="Retry status", exact=True).click()
    expect(card.locator(".emby-account-status")).to_have_attribute(
        "data-connect-state", "unlinked"
    )
    card.get_by_role("button", name="Set up Emby Connect", exact=True).click()
    modal = page.locator("#invite-modal")
    expect(modal.locator("[data-live-connect-status]")).to_have_attribute(
        "data-live-connect-status", "unlinked"
    )
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_be_visible()
    remote.unavailable = True
    modal.get_by_role("button", name="Refresh status", exact=True).click()
    expect(modal.locator("[data-live-connect-status]")).to_have_attribute(
        "data-live-connect-status", "unavailable"
    )
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_have_count(0)
    expect(
        modal.get_by_role("button", name="Send setup email", exact=True)
    ).to_have_count(0)
    status_capture(page, "account-status-unavailable-desktop")
    modal.get_by_role("button", name="Close", exact=True).click()
    remote.unavailable = False
    remote.user.update(ConnectUserName="connectfamily", ConnectLinkType="LinkedUser")
    card.get_by_role("button", name="View status / history", exact=True).click()
    expect(modal.locator("[data-live-connect-status]")).to_have_attribute(
        "data-live-connect-status", "linked"
    )
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_have_count(0)
    assert all(method == "GET" for method, _, _ in remote.calls)
    assert_account_preserved(setup, remote, original)


def test_admin_stale_generate_after_link_does_not_issue_or_email(existing_setup):
    page, _url, seed, remote, original = existing_setup
    db.session.delete(seed)
    db.session.commit()
    card = admin_status_card(page, original["id"])
    card.get_by_role("button", name="Set up Emby Connect", exact=True).click()
    modal = page.locator("#invite-modal")
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_be_visible()
    remote.user.update(ConnectUserName="connectfamily", ConnectLinkType="LinkedUser")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST"
            and response.url.endswith("/emby-connect-setup")
        )
    ):
        modal.get_by_role("button", name="Generate setup link", exact=True).click()
    expect(modal.locator("[data-live-connect-status]")).to_have_attribute(
        "data-live-connect-status", "linked"
    )
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_have_count(0)
    expect(modal.get_by_role("textbox", name="Setup link", exact=True)).to_have_count(0)
    expect(
        modal.get_by_role("button", name="Send setup email", exact=True)
    ).to_have_count(0)
    db.session.expire_all()
    assert EmbyConnectSetup.query.count() == 0
    assert all(method == "GET" for method, _, _ in remote.calls)
    user = db.session.get(User, original["id"])
    assert {
        column.name: getattr(user, column.name) for column in User.__table__.columns
    } == original
    assert not Invitation.query.one().used


@pytest.mark.parametrize(
    "removed", [False, True], ids=["verify-linked", "removed-before-verify"]
)
def test_admin_explicit_verification_uses_pin_without_signup_or_relink(
    existing_setup, monkeypatch, browser, removed
):
    page, _url, seed, remote, original = existing_setup
    db.session.delete(seed)
    db.session.commit()
    remote.user.update(ConnectUserName="connectfamily", ConnectLinkType="LinkedUser")
    pin_requests = []

    def central(method, path, **kwargs):
        pin_requests.append((method, path))
        assert method == "POST" and path == "/pin"
        return {"Pin": "12345", "DeviceId": kwargs["data"]["deviceId"]}

    monkeypatch.setattr("app.services.emby_connect_pin._central", central)
    card = admin_status_card(page, original["id"])
    card.get_by_role("button", name="Verify Connect access", exact=True).click()
    modal = page.locator("#invite-modal")
    expect(
        modal.get_by_role("button", name="Generate setup link", exact=True)
    ).to_have_count(0)
    modal.get_by_role("button", name="Generate verification link", exact=True).click()
    link = modal.get_by_role("textbox", name="Verification link", exact=True)
    expect(link).to_be_visible()
    target = link.input_value()
    expect(
        modal.get_by_role("button", name="Send setup email", exact=True)
    ).to_have_count(0)
    context = browser.new_context(viewport={"width": 390, "height": 844})
    try:
        recipient = context.new_page()
        recipient.goto(target)
        expect(
            recipient.get_by_role(
                "heading", name="Verify Emby Connect access", exact=True
            )
        ).to_be_visible()
        expect(recipient.get_by_label("Emby Connect email", exact=True)).to_have_count(
            0
        )
        expect(
            recipient.get_by_role(
                "button", name="Create Emby Connect account", exact=True
            )
        ).to_have_count(0)
        if removed:
            remote.user.pop("ConnectUserName")
            remote.user.pop("ConnectLinkType")
        recipient.get_by_role(
            "button", name="Verify my Connect access", exact=True
        ).click()
        if removed:
            expect(
                recipient.get_by_role(
                    "heading",
                    name="Your administrator needs to check this setup",
                    exact=True,
                )
            ).to_be_visible()
            assert not pin_requests
        else:
            expect(recipient.locator("[data-connect-pin-code]")).to_have_text("12345")
            assert pin_requests == [("POST", "/pin")]
            status_capture(recipient, "existing-link-verification-pin-phone")
    finally:
        context.close()
    db.session.expire_all()
    setup = EmbyConnectSetup.query.one()
    assert all(method == "GET" for method, _, _ in remote.calls)
    assert_account_preserved(setup, remote, original)


@pytest.mark.parametrize("initial", [True, False], ids=["initial-load", "refresh"])
@pytest.mark.parametrize("failure", ["http503", "empty204", "network-abort", "timeout"])
def test_admin_status_transport_failure_keeps_setup_disabled_until_retry(
    existing_setup, initial, failure
):
    page, _url, setup, remote, original = existing_setup
    page.set_viewport_size({"width": 1440, "height": 1100})
    held = []

    def fail(route):
        if failure == "http503":
            route.fulfill(status=503)
        elif failure == "empty204":
            route.fulfill(status=204)
        elif failure == "network-abort":
            route.abort("failed")
        else:
            held.append(route)

    def short_timeout(route):
        response = route.fetch()
        body = response.text().replace('"timeout": 15000', '"timeout": 250')
        route.fulfill(response=response, body=body)

    if failure == "timeout":
        page.route("**/users/table*", short_timeout)
        # A loaded fragment is replaced on success; shorten that real HTMX timeout too.
        page.route("**/emby-connect-status*", short_timeout)
    if initial:
        page.route("**/emby-connect-status*", fail)
    card = admin_status_card(page, original["id"])
    status = card.locator(".emby-account-status")
    if not initial:
        expect(status).to_have_attribute("data-request-state", "ready")
        page.route("**/emby-connect-status*", fail)
        card.locator("[data-status-refresh]").click()
    expect(status).to_have_attribute("data-request-state", "error")
    expect(card.locator("[data-status-note]")).to_contain_text("Retry")
    expect(card.locator("[data-status-note]")).not_to_contain_text("Checking")
    expect(card.locator("[data-status-refresh]")).to_have_text("Retry status")
    expect(card.locator("[data-status-refresh]")).to_be_enabled()
    if initial and failure == "http503":
        status_capture(page, "status-retry-desktop")
    if initial:
        expect(
            card.get_by_role("button", name="Set up Emby Connect", exact=True)
        ).to_have_count(0)
    else:
        expect(
            card.get_by_role("button", name="Set up Emby Connect", exact=True)
        ).to_be_disabled()
    if failure == "timeout":
        assert len(held) == 1
        held[0].abort()
    page.unroute("**/emby-connect-status*")
    card.locator("[data-status-refresh]").click()
    expect(status).to_have_attribute("data-request-state", "ready")
    expect(status).to_have_attribute("data-connect-state", "unlinked")
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_be_enabled()
    assert_account_preserved(setup, remote, original)


def test_admin_offscreen_status_loads_on_content_scroll_without_window_scroll(
    existing_setup,
):
    page, _url, setup, remote, original = existing_setup
    page.set_viewport_size({"width": 1280, "height": 720})
    page.add_style_tag(
        content=f'.user-card[data-user-id="{original["id"]}"] {{ margin-top: 1600px; }}'
    )
    card = admin_status_card(page, original["id"])
    status = card.locator(".emby-account-status")
    expect(status).to_have_attribute("data-request-state", "waiting")
    expect(card.locator("[data-status-refresh]")).to_have_text("Check status")
    expect(card.locator("[data-status-note]")).not_to_contain_text("Checking")
    assert not remote.calls
    assert page.evaluate("window.scrollY") == 0
    page.locator("#content").evaluate(
        "(content, userId) => { const card = content.querySelector('.user-card[data-user-id=\"' + userId + '\"]'); content.scrollTop += card.getBoundingClientRect().top - content.getBoundingClientRect().top; }",
        original["id"],
    )
    expect(status).to_have_attribute("data-request-state", "ready")
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_be_visible()
    assert page.locator("#content").evaluate("element => element.scrollTop") > 0
    assert page.evaluate("window.scrollY") == 0
    assert len(remote.calls) == 1
    assert_account_preserved(setup, remote, original)


def test_admin_status_double_click_does_not_queue_refresh_or_enable_stale_actions(
    existing_setup,
):
    page, _url, setup, remote, original = existing_setup
    card = admin_status_card(page, original["id"])
    status = card.locator(".emby-account-status")
    expect(status).to_have_attribute("data-request-state", "ready")
    pending = []
    page.route("**/emby-connect-status*", lambda route: pending.append(route))
    with page.expect_request("**/emby-connect-status*"):
        card.locator("[data-status-refresh]").evaluate(
            "button => { button.click(); button.click(); htmx.trigger(button.closest('.emby-account-status'), 'refreshStatus'); }"
        )
    expect(status).to_have_attribute("data-request-state", "loading")
    expect(card.locator("[data-status-refresh]")).to_be_disabled()
    expect(
        card.get_by_role("button", name="Set up Emby Connect", exact=True)
    ).to_be_disabled()
    assert len(pending) == 1
    pending[0].continue_()
    expect(status).to_have_attribute("data-request-state", "ready")
    page.evaluate(
        "() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))"
    )
    assert len(pending) == 1
    assert len(remote.calls) == 2
    assert_account_preserved(setup, remote, original)
