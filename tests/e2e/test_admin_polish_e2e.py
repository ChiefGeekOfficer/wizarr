"""Admin navigation, filters and settings stay usable at phone and desktop widths."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import Invitation, MediaServer
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import (  # noqa: F401
    existing_user,
    no_external_services,
)


def capture(page, name):
    if directory := os.environ.get("WIZARR_ADMIN_POLISH_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(directory) / name), animations="disabled")


def no_horizontal_overflow(page):
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator("#content").evaluate("el => el.scrollWidth <= el.clientWidth")


@pytest.mark.parametrize("width", [320, 390, 768, 1024, 1440])
def test_admin_filters_tabs_and_mobile_actions(existing_user, width, monkeypatch):  # noqa: F811
    monkeypatch.setattr(
        "app.blueprints.media_servers.routes._check_connection",
        lambda _data: (True, None),
    )
    page, user_id, plex_id, emby_id, *_ = existing_user
    page.set_viewport_size({"width": width, "height": 980})
    users = page.get_by_role("button", name="Users", exact=True)
    users.click()
    expect(users).to_have_attribute("aria-current", "page")
    expect(page.get_by_role("heading", name="Users", exact=True)).to_be_visible()
    expect(page.locator(f'.user-card[data-user-id="{user_id}"]')).to_be_visible()
    expect(
        page.get_by_role("button", name="Refresh server users", exact=True)
    ).to_be_visible()
    page.get_by_label("Search users", exact=True).fill("absent-person")
    expect(
        page.get_by_text("No users match these filters. Try another name or server.")
    ).to_be_visible()
    page.get_by_label("Search users", exact=True).fill("")
    expect(page.locator(f'.user-card[data-user-id="{user_id}"]')).to_be_visible()
    page.get_by_label("Sort users", exact=True).select_option("name_desc")
    page.get_by_label("Filter users by server", exact=True).select_option(str(plex_id))
    expect(page.locator(f'.user-card[data-user-id="{user_id}"]')).to_be_visible()
    no_horizontal_overflow(page)
    if width < 640:
        search = page.locator("#search_query").bounding_box()
        sync = page.locator("#sync_users_btn").bounding_box()
        assert search["y"] == sync["y"]
    capture(page, f"users-{width}.png")
    page.get_by_text("Expired user history", exact=True).click()
    expect(page.locator("#expired_users_table")).to_be_visible()
    page.get_by_text("Expired user history", exact=True).click()

    emby = db.session.get(MediaServer, emby_id)
    db.session.add(
        Invitation(code="WELCOME26", recipient_name="Aunt Jane", servers=[emby])
    )
    db.session.commit()
    page.get_by_role("button", name="Invitations", exact=True).click()
    expect(page.locator(".invite-card")).to_have_count(1)
    expect(page.get_by_role("button", name="New Invite", exact=True)).to_be_visible()
    no_horizontal_overflow(page)
    active = page.locator("#invite_status_active").bounding_box()
    all_status = page.locator("#invite_status_all").bounding_box()
    assert active["y"] == all_status["y"]
    capture(page, f"invitations-{width}.png")

    for iteration in range(2):
        page.get_by_role("button", name="Settings", exact=True).click()
        general = page.locator("#settings-tabs").get_by_role(
            "button", name="General", exact=True
        )
        expect(general).to_have_attribute("aria-pressed", "true")
        servers = page.locator("#settings-tabs").get_by_role(
            "button", name="Servers", exact=True
        )
        servers.click()
        expect(servers).to_have_attribute("aria-pressed", "true")
        expect(general).to_have_attribute("aria-pressed", "false")
        expect(page.locator("#tab-body")).to_contain_text("Family Emby")
        general.click()
        expect(general).to_have_attribute("aria-pressed", "true")
        no_horizontal_overflow(page)
        expect(page.locator("#tab-body form")).to_be_visible()
        tabs = page.locator("#settings-tabs").bounding_box()
        panel = page.locator("#tab-body").bounding_box()
        if width >= 1024:
            assert tabs["x"] + tabs["width"] <= panel["x"]
        else:
            assert tabs["y"] + tabs["height"] <= panel["y"] < 750
        capture(page, f"settings-{width}.png")
        if iteration == 1:
            page.get_by_role("button", name="Toggle color theme", exact=True).click()
            expect(page.locator("html")).to_have_class("dark")
            assert page.evaluate("localStorage.getItem('color-theme')") == "dark"
            no_horizontal_overflow(page)
            capture(page, f"settings-dark-{width}.png")
        page.get_by_role("button", name="Users", exact=True).click()
    # Pinch zoom remains available; the admin shell does not exceed the viewport.
    assert "user-scalable=no" not in page.locator(
        'meta[name="viewport"]'
    ).get_attribute("content")
    assert page.locator(".admin-shell").bounding_box()["height"] <= 981


def test_hover_preload_cannot_cancel_slow_selected_server_tab(existing_user):  # noqa: F811
    """A delayed hover prefetch must not abort the clicked tab's real response."""
    page, *_ = existing_user
    page.set_viewport_size({"width": 390, "height": 980})
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#tab-body form")).to_be_visible()
    requests = []

    def delay_selected_request(route):
        preloaded = route.request.headers.get("hx-preloaded") == "true"
        requests.append(preloaded)
        if preloaded:
            route.continue_()
        else:
            response = route.fetch()
            # The extension's 100 ms mouseover timer fires while this real
            # selected-tab response is still in flight.
            page.wait_for_timeout(350)
            route.fulfill(response=response)

    page.route("**/settings/servers", delay_selected_request)
    servers = page.locator("#settings-tabs").get_by_role(
        "button", name="Servers", exact=True
    )
    servers.hover()
    servers.click()
    expect(servers).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#tab-body")).to_contain_text("Family Emby")
    assert requests == [False]  # Only the selected request; no competing preload.
