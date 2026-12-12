"""Emby LAN privacy controls through the browser; every remote API is fake."""

import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import Invitation, Library, MediaServer, User
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401


@pytest.fixture(autouse=True)
def no_external_services(monkeypatch):
    monkeypatch.setattr("app.services.media.service.get_all_server_health", dict)
    monkeypatch.setattr(
        "app.services.media.service.sync_users", lambda *args, **kwargs: False
    )
    monkeypatch.setattr("app.blueprints.admin.routes.get_now_playing_all_servers", list)
    monkeypatch.setattr(
        "app.blueprints.media_servers.routes._check_connection",
        lambda _data: (True, ""),
    )
    monkeypatch.setattr(
        "app.blueprints.media_servers.routes.scan_libraries_for_server",
        lambda _server, **kwargs: ({}, False),
    )
    monkeypatch.setattr(
        "app.blueprints.admin.routes.scan_libraries_for_server",
        lambda _server: ({}, False),
    )


@pytest.fixture
def privacy_admin(invite_admin):  # noqa: F811
    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="test",
    )
    user = User(
        username="Aunt Jane",
        email="jane@example.com",
        token="exact-emby-id",
        code="existing",
        server=server,
    )
    db.session.add_all(
        [
            server,
            user,
            Library(name="Movies", external_id="movies", server=server, enabled=True),
        ]
    )
    db.session.commit()
    return invite_admin, server.id, user.id


def capture(page, filename):
    if output := os.environ.get("WIZARR_LAN_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / filename), animations="disabled")


def open_invite(page, server_id):
    page.get_by_role("button", name="Invitations", exact=True).click()
    page.locator("#newInviteBtn").click()
    expect(page.locator(f"#srv{server_id}")).to_be_attached()
    for target in page.locator('input[name="server_ids"]').all():
        wanted = target.get_attribute("value") == str(server_id)
        if target.is_checked() != wanted:
            page.locator(f'label[for="{target.get_attribute("id")}"]').click()
    expect(page.locator(f"#srv{server_id}")).to_be_checked()
    expect(page.locator("#emby_hide_from_lan")).to_be_visible()


def close_invite(page):
    page.locator("#inviteModalContent").get_by_role(
        "button", name="Close", exact=True
    ).click()


def test_invitation_defaults_hide_and_household_override(privacy_admin):
    page, server_id, _user_id = privacy_admin
    page.set_viewport_size({"width": 1440, "height": 1100})
    open_invite(page, server_id)
    expect(page.locator("#emby_hide_from_lan")).to_have_value("default")
    page.locator("#code").fill("HIDDENLAN")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_be_visible()
    db.session.expire_all()
    assert [
        server.id
        for server in Invitation.query.filter_by(code="HIDDENLAN").one().servers
    ] == [server_id]
    assert Invitation.query.filter_by(code="HIDDENLAN").one().emby_lan_visibility == {
        str(server_id): True
    }
    close_invite(page)

    open_invite(page, server_id)
    page.locator("#emby_hide_from_lan").select_option("show")
    page.locator("#emby_hide_from_lan").scroll_into_view_if_needed()
    capture(page, "household-invitation-override.png")
    page.locator("#code").fill("HOUSEHOLD")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_be_visible()
    assert Invitation.query.filter_by(code="HOUSEHOLD").one().emby_lan_visibility == {
        str(server_id): False
    }
    assert User.query.count() == 1


def test_server_default_is_configurable_and_saved(privacy_admin):
    page, server_id, _user_id = privacy_admin
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("button", name="Servers", exact=True).click()
    page.locator(f'[data-server-id="{server_id}"] button[hx-get]').click()
    select = page.locator("#emby_hide_users_from_lan")
    expect(select).to_have_value("true")
    select.scroll_into_view_if_needed()
    capture(page, "emby-server-lan-default.png")
    select.select_option("false")
    page.get_by_role("button", name="Save", exact=True).click()
    # The grid is visible behind the modal before Save finishes. Wait for the
    # successful response to remove the edit form before reading committed data.
    expect(page.locator("#create-server-modal").get_by_role("dialog")).to_have_count(0)
    expect(page.locator("#servers_grid")).to_be_visible()
    db.session.expire_all()
    assert db.session.get(MediaServer, server_id).emby_hide_users_from_lan is False
    jellyfin_id = MediaServer.query.filter_by(name="EMPTY").one().id
    page.locator(f'[data-server-id="{jellyfin_id}"] button[hx-get]').click()
    expect(page.locator("#server_type")).to_have_value("jellyfin")
    expect(page.locator("#emby_hide_users_from_lan")).to_be_hidden()
    page.get_by_role("button", name="Cancel", exact=True).click()
    open_invite(page, server_id)
    expect(page.locator("#emby_hide_from_lan")).to_have_value("default")
    page.locator("#code").fill("DEFAULTNO")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_be_visible()
    assert Invitation.query.filter_by(code="DEFAULTNO").one().emby_lan_visibility == {
        str(server_id): False
    }


class FakeEmby:
    def __init__(self):
        self.policy = {
            "IsHidden": False,
            "IsHiddenRemotely": True,
            "IsHiddenFromUnusedDevices": False,
            "EnableRemoteAccess": True,
            "EnabledFolders": ["movies"],
        }
        self.reads = []
        self.writes = []
        self.fail_read = False
        self.lose_write_reply = False

    def get(self, path):
        self.reads.append(path)
        assert path == "/Users/exact-emby-id"
        if self.fail_read:
            raise OSError("PRIVATE API RESPONSE AND TOKEN")
        return SimpleNamespace(
            json=lambda: {"Id": "exact-emby-id", "Policy": deepcopy(self.policy)}
        )

    def set_policy(self, user_id, policy):
        assert user_id == "exact-emby-id"
        self.writes.append((user_id, deepcopy(policy)))
        self.policy = deepcopy(policy)
        if self.lose_write_reply:
            raise TimeoutError("PRIVATE API RESPONSE AND TOKEN")


@pytest.fixture
def fake_emby(monkeypatch):
    client = FakeEmby()
    monkeypatch.setattr(
        "app.services.emby_visibility.get_client_for_media_server",
        lambda _server: client,
    )
    return client


def open_existing_user(page, user_id):
    page.get_by_role("button", name="Users", exact=True).click()
    page.locator(f'.user-card[data-user-id="{user_id}"]').get_by_title(
        "View details", exact=True
    ).click()
    page.get_by_role("dialog").get_by_role(
        "button", name="Edit user", exact=True
    ).click()
    panel = page.locator(f"#emby-lan-visibility-{user_id}")
    expect(
        panel.get_by_role("heading", name="LAN login-screen visibility", exact=True)
    ).to_be_visible()
    panel.scroll_into_view_if_needed()
    return panel


def save_visibility(page, panel):
    # A previous success status and the locally changed select value already
    # match the next assertion. Wait for HTMX to replace this exact panel so
    # assertions inspect the server-confirmed response, not the submitted form.
    submitted_panel = panel.element_handle()
    panel.get_by_role("button", name="Save LAN visibility", exact=True).click()
    page.wait_for_function("element => !element.isConnected", arg=submitted_panel)


def test_existing_user_visibility_is_live_verified_and_reversible(
    privacy_admin, fake_emby
):
    page, _server_id, user_id = privacy_admin
    page.set_viewport_size({"width": 390, "height": 844})
    original = deepcopy(fake_emby.policy)
    panel = open_existing_user(page, user_id)
    select = panel.locator('select[name="hidden"]')
    expect(select).to_have_value("false")
    select.select_option("true")
    save_visibility(page, panel)
    expect(panel.get_by_role("status")).to_have_text("Visibility confirmed by Emby.")
    expect(select).to_have_value("true")
    panel.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
    capture(page, "existing-emby-user-hidden-mobile.png")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert fake_emby.policy == {**original, "IsHidden": True}
    select.select_option("false")
    save_visibility(page, panel)
    expect(select).to_have_value("false")
    expect(panel.get_by_role("status")).to_have_text("Visibility confirmed by Emby.")
    assert fake_emby.policy == original
    assert len(fake_emby.writes) == 2
    assert fake_emby.reads == ["/Users/exact-emby-id"] * 5


def test_existing_user_visibility_failure_and_reload_are_honest(
    privacy_admin, fake_emby
):
    page, _server_id, user_id = privacy_admin
    page.set_viewport_size({"width": 1440, "height": 1100})
    fake_emby.fail_read = True
    panel = open_existing_user(page, user_id)
    expect(panel.get_by_role("alert")).to_contain_text("Could not read")
    expect(panel.locator('select[name="hidden"]')).to_have_count(0)
    assert "PRIVATE API" not in panel.inner_text()
    assert not fake_emby.writes
    fake_emby.fail_read = False
    panel.get_by_role("button", name="Reload visibility", exact=True).click()
    expect(panel.locator('select[name="hidden"]')).to_have_value("false")
    fake_emby.lose_write_reply = True
    panel.locator('select[name="hidden"]').select_option("true")
    save_visibility(page, panel)
    expect(panel.get_by_role("alert")).to_contain_text("could not be confirmed")
    expect(panel.get_by_role("status")).to_have_count(0)
    assert "PRIVATE API" not in panel.inner_text()
    assert fake_emby.policy["IsHidden"] is True
    panel.scroll_into_view_if_needed()
    capture(page, "existing-emby-user-unconfirmed.png")
    fake_emby.lose_write_reply = False
    panel.get_by_role("button", name="Reload visibility", exact=True).click()
    expect(panel.locator('select[name="hidden"]')).to_have_value("true")
    assert len(fake_emby.writes) == 1
