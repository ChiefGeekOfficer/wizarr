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
from app.models import EmbyConnectSetup, Invitation, MediaServer, User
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

    def request(self, _client, method, path, **kwargs):
        self.calls.append((method, path, deepcopy(kwargs)))
        if method == "GET" and path == f"/Users/{UID}":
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
    card.get_by_role(
        "button", name="Set up Emby Connect · Family Emby", exact=True
    ).click()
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
    assert not remote.calls and not deliveries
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
    card.get_by_role(
        "button", name="Set up Emby Connect · Family Emby", exact=True
    ).click()
    expect(modal.get_by_text("Connect verified", exact=False)).to_be_visible()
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
    editor.get_by_role(
        "button", name="Set up Emby Connect · Family Emby", exact=True
    ).click()
    setup_dialog = page.locator("#invite-modal")
    expect(
        setup_dialog.get_by_role("heading", name="Emby Connect setup", exact=True)
    ).to_be_visible()
    expect(editor).to_be_hidden()
    setup_dialog.get_by_role("button", name="Close", exact=True).click()
    expect(setup_dialog).to_be_empty()
    assert not remote.calls
