"""Compact account comparison and the single native watch-history entry point."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import Identity, MediaServer, User
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import (  # noqa: F401
    existing_user,
    no_external_services,
)


@pytest.mark.parametrize("width", [1440, 390])
def test_linked_accounts_and_actions_fit_desktop_and_phone(existing_user, width):  # noqa: F811
    page, user_id, _plex_id, emby_id, *_ = existing_user
    page.route("**/user/*/emby-lan-visibility", lambda route: route.fulfill(body=""))
    source = db.session.get(User, user_id)
    person = Identity(primary_username="Example person")
    source.identity = person
    source.identity_link_source = "manual"
    target = User(
        username="Jane Movie Account",
        email="jane.other@example.net",
        token="synthetic-target-id",
        code="existing",
        server=db.session.get(MediaServer, emby_id),
        identity=person,
        identity_link_source="manual",
    )
    db.session.add_all([person, target])
    db.session.commit()
    page.route(
        "**/user/*/emby-connect-status",
        lambda route: route.fulfill(
            content_type="text/html",
            body='<p role="status">Emby Connect · Linked and verified</p>',
        ),
    )
    page.set_viewport_size({"width": width, "height": 844})
    page.get_by_role("button", name="Users", exact=True).click()
    page.locator(f'.user-card[data-user-id="{user_id}"]').get_by_title(
        "View details", exact=True
    ).click()
    dialog = page.get_by_role("dialog", name="User Details", exact=True)
    expect(dialog).to_be_visible()
    first_focus = dialog.get_by_role("button", name="Close user details", exact=True)
    expect(first_focus).to_be_focused()
    page.keyboard.press("Shift+Tab")
    expect(dialog.get_by_role("button", name="Close", exact=True)).to_be_focused()
    page.keyboard.press("Tab")
    expect(first_focus).to_be_focused()
    expect(dialog.locator("[data-account-card]")).to_have_count(2)
    dialog.locator(".ud-connect").scroll_into_view_if_needed()
    expect(dialog.get_by_text("Linked and verified", exact=False)).to_be_visible()
    expect(
        dialog.get_by_role("link", name="Copy watch history", exact=True)
    ).to_have_count(1)
    expect(dialog.locator('a[href*="watchstate"]')).to_have_count(0)
    cards = dialog.locator("[data-account-card]")
    first, second = cards.nth(0).bounding_box(), cards.nth(1).bounding_box()
    if width > 768:
        assert abs(first["y"] - second["y"]) < 2
        assert second["x"] > first["x"] + first["width"]
        assert dialog.bounding_box()["width"] >= 800
    else:
        assert second["y"] >= first["y"] + first["height"]
    for action in [
        dialog.get_by_role("link", name="Copy watch history", exact=True),
        dialog.get_by_role("button", name="Invite to another server", exact=True),
        dialog.get_by_role("button", name="Close", exact=True),
    ]:
        box = action.bounding_box()
        assert box and box["y"] >= 0 and box["y"] + box["height"] <= 844
        assert box["height"] >= 44
        assert action.evaluate(
            "element => { const r = element.getBoundingClientRect(); return element.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); }"
        )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if directory := os.environ.get("WIZARR_USER_DETAILS_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(directory) / f"user-details-{width}.png"))
    dialog.get_by_role("button", name="Edit user", exact=True).click()
    expect(dialog.locator(".ud-editor")).to_be_visible()
    dialog.locator(".ud-accounts button").filter(has_text="Jane Movie Account").click()
    expiry = dialog.locator(f"#expires_{target.id}")
    expect(expiry).to_be_visible()
    if directory := os.environ.get("WIZARR_USER_DETAILS_SCREENSHOTS"):
        page.screenshot(path=str(Path(directory) / f"accounts-{width}.png"))
    expiry.fill("2099-02-15T18:00")
    dialog.get_by_role("button", name="Save expiry").click()
    expect(dialog.get_by_text("Expiry saved.")).to_be_visible()
    db.session.expire_all()
    assert target.expires is not None and source.expires is None
    dialog.get_by_role("button", name="Overview").click()
    expect(dialog.locator("[data-account-card]")).to_have_count(2)
    # The action stays accessible while the body scrolls on shorter displays.
    page.set_viewport_size({"width": width, "height": 600})
    close = dialog.get_by_role("button", name="Close", exact=True)
    assert close.bounding_box()["y"] + close.bounding_box()["height"] <= 600
    close.focus()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(
        page.locator(f'.user-card[data-user-id="{user_id}"]').get_by_title(
            "View details", exact=True
        )
    ).to_be_focused()
    # No retired integration controls remain on settings or invitations.
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#settings-tabs")).to_be_visible()
    expect(page.locator('#settings-tabs a[href*="watchstate"]')).to_have_count(0)
    page.get_by_role("button", name="Users", exact=True).click()
    page.locator(f'.user-card[data-user-id="{user_id}"]').get_by_title(
        "Invite to another server", exact=True
    ).click()
    expect(page.locator("#invite-dialog")).to_be_visible()
    expect(page.locator('[name="watchstate_mode"]')).to_have_count(0)
    expect(page.locator("#recipient_email")).to_have_value("jane@example.com")


@pytest.mark.parametrize("width", [1024, 390, 320])
def test_single_account_inline_portal(existing_user, monkeypatch, width):  # noqa: F811
    page, user_id, _, emby_id, *_ = existing_user
    user = db.session.get(User, user_id)
    user.server = db.session.get(MediaServer, emby_id)
    user.token = "demo-user"
    user.is_admin = False
    user.is_ldap_user = False
    db.session.commit()
    monkeypatch.setattr("app.services.portal_auth.portal_available", lambda: True)
    monkeypatch.setattr(
        "app.services.emby_account_status.check_user",
        lambda _: {
            "state": "linked",
            "label": "Connect linked",
            "can_verify": True,
            "can_setup": False,
            "checked_at": datetime.now(UTC),
        },
    )
    page.set_viewport_size({"width": width, "height": 844})
    page.get_by_role("button", name="Users", exact=True).click()
    page.get_by_title("View details", exact=True).click()
    dialog = page.get_by_role("dialog", name="User Details")
    expect(dialog.get_by_text("Connect linked", exact=True)).to_be_visible()
    toggle = dialog.get_by_role(
        "switch", name="Portal access for Aunt Jane on Family Emby"
    )
    expect(toggle).to_be_visible()
    expect(toggle).not_to_be_checked()
    cards = dialog.locator("[data-account-cards]")
    assert (
        cards.bounding_box()["width"]
        == cards.locator("section").bounding_box()["width"]
    )
    assert dialog.locator(".ud-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    toggle.click()
    expect(toggle).to_be_checked()
    expect(toggle).to_be_focused()
    if directory := os.environ.get("WIZARR_USER_DETAILS_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(directory) / f"single-{width}.png"))
        page.locator("html").evaluate("el => el.classList.add('dark')")
        page.screenshot(path=str(Path(directory) / f"dark-{width}.png"))


@pytest.mark.parametrize("width", [1024, 390, 320])
def test_edit_in_place_preserves_approval(existing_user, monkeypatch, width):  # noqa: F811
    from unittest.mock import Mock

    from app.services import portal_auth

    page, user_id, _, emby_id, *_ = existing_user
    account = db.session.get(User, user_id)
    account.server = db.session.get(MediaServer, emby_id)
    account.token = "demo-user"
    account.is_admin = account.is_ldap_user = False
    account.allow_downloads = False
    db.session.commit()
    portal_auth.grant_portal([account], True)
    db.session.commit()
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)
    client = Mock()
    client.update_user_permissions.side_effect = [False, True]
    client.update_user_libraries.return_value = True
    monkeypatch.setattr(
        "app.services.media.service.get_client_for_media_server", lambda _: client
    )
    page.route("**/user/*/emby-connect-status", lambda route: route.fulfill(body=""))
    page.route("**/user/*/emby-lan-visibility", lambda route: route.fulfill(body=""))
    page.set_viewport_size({"width": width, "height": 844})
    page.get_by_role("button", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{user_id}"]')
    card.get_by_role("button", name="Manage", exact=True).click()
    dialog = page.get_by_role("dialog", name="User Details")
    expect(dialog.get_by_role("switch")).to_be_checked()
    dialog.get_by_role("button", name="Edit user", exact=True).click()
    expect(dialog.locator(".ud-editor")).to_be_visible()
    downloads = dialog.get_by_role("switch", name="Downloads")
    expect(downloads).not_to_be_checked()
    assert dialog.locator(".ud-body").evaluate("el => el.scrollWidth <= el.clientWidth")
    if directory := os.environ.get("WIZARR_USER_DETAILS_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(directory) / f"edit-{width}.png"))
        page.locator("html").evaluate("el => el.classList.add('dark')")
        page.screenshot(path=str(Path(directory) / f"edit-dark-{width}.png"))
    downloads.click()
    expect(
        dialog.get_by_text("The media server did not confirm", exact=False)
    ).to_be_visible()
    expect(downloads).not_to_be_checked()
    downloads.click()
    expect(downloads).to_be_checked()
    dialog.get_by_label("Selected libraries").check()
    dialog.get_by_role("button", name="Save libraries").click()
    expect(dialog.get_by_text("Choose at least one library.")).to_be_visible()
    dialog.get_by_label("Family Movies").check()
    dialog.get_by_role("button", name="Save libraries").click()
    expect(dialog.get_by_text("Library access saved.")).to_be_visible()
    dialog.get_by_label("User notes").fill("Updated note")
    dialog.get_by_role("button", name="Save notes").click()
    expect(dialog.get_by_text("Notes saved.")).to_be_visible()
    dialog.get_by_role("button", name="Overview").click()
    expect(
        dialog.get_by_role("switch", name="Portal access", exact=False)
    ).to_be_checked()
    db.session.expire_all()
    assert account.notes == "Updated note" and account.allow_downloads
    assert account.get_accessible_libraries() == ["Family Movies"]
    assert portal_auth.portal_granted(account)
    dialog.get_by_role("button", name="Edit user", exact=True).click()
    dialog.get_by_label("Email", exact=True).fill("new@example.org")
    page.once("dialog", lambda prompt: prompt.dismiss())
    dialog.get_by_role("button", name="Overview").click()
    expect(dialog.get_by_label("Email", exact=True)).to_have_value("new@example.org")
    dialog.get_by_role("button", name="Save email").click()
    expect(dialog.get_by_text("Email saved.", exact=False)).to_be_visible()
    expect(dialog.locator("header")).to_contain_text("new@example.org")
    dialog.get_by_role("button", name="Overview").click()
    expect(
        dialog.get_by_text("Account or server details changed", exact=False)
    ).to_be_visible()
    expect(
        dialog.get_by_role("switch", name="Portal access", exact=False)
    ).not_to_be_checked()
