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
        page.get_by_label(user.username).check()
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
