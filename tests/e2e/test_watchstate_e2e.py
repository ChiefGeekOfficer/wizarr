"""Admin WatchState controls in a real browser; no live sync or credentials."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import User, WatchStateLink
from app.services import watchstate, watchstate_discovery
from tests.e2e.test_user_server_invites_e2e import (  # noqa: F401
    existing_user,
    invite_admin,
    no_external_services,
)


def capture(page, filename):
    if output := os.environ.get("WIZARR_WATCHSTATE_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / filename), full_page=True)


@pytest.fixture
def watchstate_page(existing_user, monkeypatch):  # noqa: F811
    page, user_id, _plex_id, emby_id, *_ = existing_user
    emby = User(
        username="Aunt Jane on Emby",
        email="jane@example.com",
        token="emby-exact-user-id",
        code="accepted-invite",
        server_id=emby_id,
    )
    db.session.add(emby)
    db.session.commit()
    monkeypatch.setattr(
        "app.services.watchstate_client.WatchStateClient.check_version",
        lambda self: "1.11.1",
    )
    return page, page.url.split("/admin")[0], user_id, emby.id


def configure(page, base):
    page.goto(base + "/settings/watchstate")
    page.get_by_label("WatchState address", exact=True).fill(
        "http://watchstate.invalid:8080"
    )
    page.get_by_label("WatchState API key", exact=True).fill("PRIVATE-WATCHSTATE-KEY")
    page.get_by_label("Enable WatchState integration", exact=True).check()
    page.get_by_label("After Plex → Emby signup", exact=True).select_option("map")
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("settings saved")
    expect(page.get_by_label("WatchState API key", exact=True)).to_have_value("")
    assert "PRIVATE-WATCHSTATE-KEY" not in page.content()


def cached_discovery(user_id, state="missing"):
    user = db.session.get(User, user_id)
    row = watchstate_discovery.enqueue(user)
    row.state = state
    row.checked_at = datetime.now(UTC).replace(tzinfo=None)
    row.message = (
        "No saved watch-history match was found."
        if state == "missing"
        else "Existing WatchState match found automatically."
    )
    db.session.commit()


def test_watchstate_settings_saved_test_and_user_navigation(watchstate_page):
    page, base, user_id, _ = watchstate_page
    page.set_viewport_size({"width": 1440, "height": 1000})
    configure(page, base)
    cached_discovery(user_id)
    page.get_by_role("button", name="Test connection", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("The saved API key works")
    capture(page, "settings-desktop.png")
    page.goto(base + "/admin")
    page.get_by_role("button", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{user_id}"]')
    card.get_by_title("View details", exact=True).click()
    page.get_by_role("link", name="Watch history", exact=True).click()
    expect(page).to_have_url(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_text("Choose the other account", exact=True)).to_be_visible()


def test_watchstate_pair_actions_mobile_and_real_status_refresh(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base + f"/users/{user_id}/watchstate")
    page.locator("#watchstate-target-user").select_option(str(emby_id))
    page.get_by_role("button", name="Create watch-history match", exact=True).click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    expect(
        page.get_by_text("Work continues in the background.", exact=False)
    ).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "identity-check-mobile.png")
    db.session.expire_all()
    link = WatchStateLink.query.one()
    link.identity = "jane"
    link.plex_backend = "plex"
    link.emby_backend = "emby"
    link.state = "ready"
    link.message = "Exact Plex and Emby accounts are connected in WatchState."
    db.session.commit()
    # The active page must actually GET again, not merely display a progress label.
    expect(page.get_by_text("Matched", exact=True)).to_be_visible(timeout=20_000)
    expect(
        page.get_by_role("button", name="Create watch-history match")
    ).not_to_be_visible()
    expect(page.get_by_role("button", name="Sync Plex → Emby once")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "mapped-account-mobile.png")
    page.get_by_label(
        "These accounts belong to the same person. Sync may change watched status and resume progress.",
        exact=True,
    ).check()
    page.get_by_role("button", name="Keep both in sync", exact=True).click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    db.session.expire_all()
    assert WatchStateLink.query.one().action == "two_way"


def test_watchstate_disabled_integration_has_no_mutation_controls(watchstate_page):
    page, base, user_id, _ = watchstate_page
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_role("status")).to_contain_text("Enable and test WatchState")
    expect(
        page.get_by_role("button", name="Create watch-history match", exact=True)
    ).to_have_count(0)
    assert not watchstate.config()["enabled"]


def test_watchstate_interrupted_command_shows_recovery_controls(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id)
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="review",
        phase="uncertain",
        action="copy",
        command="state:import --user jane --select-backend plex --force-full",
        message="A command submission was interrupted. No duplicate was submitted.",
    )
    db.session.add(link)
    db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_role("button", name="Sync Plex → Emby once")).to_have_count(0)
    expect(
        page.get_by_role("button", name="Resume tracking this command")
    ).to_be_visible()
    capture(page, "interrupted-command-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "interrupted-command-mobile.png")
    page.get_by_label("Existing WatchState command token", exact=True).fill("a" * 64)
    page.get_by_role("button", name="Resume tracking this command", exact=True).click()
    expect(page.get_by_text("Recovering", exact=True)).to_be_visible()
    db.session.expire_all()
    assert WatchStateLink.query.one().command_token == "a" * 64


def test_removed_account_keeps_recovery_without_new_sync_controls(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id)
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="review",
        phase="uncertain",
        action="copy",
        command="state:import --user jane --select-backend plex --force-full",
    )
    db.session.add(link)
    db.session.commit()
    db.session.delete(db.session.get(User, user_id))
    db.session.commit()
    page.goto(base + f"/users/{emby_id}/watchstate")
    expect(page.get_by_text("Account unavailable", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Sync Plex → Emby once")).to_have_count(0)
    expect(
        page.get_by_role("button", name="Resume tracking this command")
    ).to_be_visible()
