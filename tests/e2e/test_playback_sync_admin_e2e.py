"""Sample playback preview displayed through real polling on mobile and desktop."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.playback_models import PlaybackGroup
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401
from tests.test_playback_sync_admin import playback_people, preview_ready  # noqa: F401


@pytest.mark.parametrize("width", [390, 1440])
def test_playback_setup_and_preview(invite_admin, playback_people, width):  # noqa: F811
    page = invite_admin
    page.set_viewport_size({"width": width, "height": 940})
    page.get_by_role("button", name="Settings", exact=True).click()
    expect(page.locator("#tab-body form")).to_be_visible()
    page.get_by_role("button", name="Playback sync", exact=True).click()
    page.get_by_label("Linked person").select_option(
        str(playback_people[0].identity_id)
    )
    assert page.locator("#content").evaluate("el=>el.scrollWidth<=el.clientWidth")
    page.get_by_role("button", name="Choose accounts").click()
    for user in playback_people:
        expect(page.get_by_label(user.username)).to_be_checked()
    page.get_by_role("button", name="Prepare preview").click()
    expect(page.locator("#playback-status")).to_contain_text("Preview queued")
    db.session.expire_all()
    group = PlaybackGroup.query.one()
    preview_ready(group)
    expect(page.get_by_text("The Lighthouse")).to_be_visible(timeout=12000)
    assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
    if directory := os.environ.get("WIZARR_PLAYBACK_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(Path(directory) / f"playback-preview-{width}.png"), full_page=True
        )
    page.get_by_label("I reviewed the changes").check()
    page.get_by_role("button", name="Apply reviewed sync").click()
    db.session.expire_all()
    assert group.task == "apply" and group.status == "queued"


@pytest.mark.parametrize("width", [390, 1440])
def test_confirm_suggested_pair_from_details(invite_admin, playback_people, width):  # noqa: F811
    page = invite_admin
    page.set_viewport_size({"width": width, "height": 940})
    first, second, other = playback_people
    for user in playback_people:
        user.identity_link_source = "email"
    other.remote_user_id = None
    db.session.commit()
    page.route("**/user/*/emby-connect-status", lambda route: route.fulfill(body=""))
    page.get_by_role("button", name="Users", exact=True).click()
    page.locator(".user-card").get_by_title("View details", exact=True).click()
    page.get_by_role("link", name="Manage playback sync").click()
    for user in (first, second):
        expect(page.get_by_label(user.username)).to_be_checked()
    expect(page.get_by_label(other.username)).to_be_disabled()
    expect(page.get_by_text("Missing server user ID", exact=False)).to_be_visible()

    def capture(name):
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        if directory := os.environ.get("WIZARR_PLAYBACK_SCREENSHOTS"):
            Path(directory).mkdir(parents=True, exist_ok=True)
            page.screenshot(
                path=str(Path(directory) / f"{name}-{width}.png"), full_page=True
            )

    capture("pair")
    page.locator("input[name=confirm_pair]").check()
    page.get_by_role("button", name="Prepare preview").click()
    expect(page.locator("#playback-status")).to_be_visible()
    page.get_by_role("link", name="All playback syncs").click()
    expect(page.locator("#playback-groups")).to_contain_text("Family Plex")
    capture("list")
    db.session.expire_all()
    group = PlaybackGroup.query.one()
    assert set(group.user_ids) == {first.id, second.id}
    assert other.identity_link_source == "email"
    preview_ready(group)
    expect(page.locator("#playback-groups")).to_contain_text(
        "Preview ready", timeout=12000
    )
    page.locator(".ps-group").click()
    expect(page.get_by_text("The Lighthouse")).to_be_visible()
    capture("review")
