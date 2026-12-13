"""Edit a Jellyfin contact, merge and separate from the Users screen."""

import pytest
from playwright.sync_api import expect

from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_portal_e2e import capture
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401
from tests.test_portal_auth import EMAIL, _user, auth


@pytest.mark.parametrize("width", [390, 1440])
def test_merge_from_email(invite_admin, session, width):  # noqa: F811
    page = invite_admin
    a, b = _user("emby"), _user()
    a.username = b.username = "Alex"
    a.server.name = "Emby"
    b.server.name = "Jellyfin"
    b.email = None
    session.add_all([a, b])
    session.flush()
    auth.grant_portal([a], True)
    session.commit()
    page.set_viewport_size({"width": width, "height": 880})
    page.get_by_role("button", name="Users", exact=True).click()
    page.locator(f'.user-card[data-user-id="{b.id}"]').get_by_role(
        "button", name="Manage", exact=True
    ).click()
    dialog = page.get_by_role("dialog", name="User Details")
    dialog.get_by_role("button", name="Edit user").click()
    dialog.locator("#user_email").fill(EMAIL)
    dialog.get_by_role("button", name="Save email").click()
    dialog.get_by_role("link", name="Review matching accounts").click()
    page.get_by_role("link", name="Review merge").click()
    expect(page.get_by_text("Portal stays on")).to_be_visible()
    page.get_by_label("Enable portal access").check()
    page.get_by_label("I verified").check()
    capture(page, f"merge-{width}.png")
    page.get_by_role("button", name="Merge accounts").click()
    expect(page.get_by_text("Accounts merged.", exact=False)).to_be_visible()
    expect(page.get_by_role("link", name="Separate", exact=True)).to_have_count(2)
    page.get_by_role("link", name="Separate", exact=True).last.click()
    page.get_by_label("Separate this account").check()
    page.get_by_role("button", name="Separate account").click()
    expect(page.get_by_text("Account separated.", exact=False)).to_be_visible()


def test_select_two_cards(invite_admin, session):  # noqa: F811
    page = invite_admin
    a, b = _user("emby"), _user()
    session.add_all([a, b])
    session.commit()
    page.get_by_role("button", name="Users", exact=True).click()
    expect(page.get_by_text("Suggested merges", exact=False)).to_be_visible()
    for user in [a, b]:
        page.locator(f'.user-card[data-user-id="{user.id}"]').get_by_text(
            user.username, exact=True
        ).first.click()
    page.get_by_role("button", name="Review selected accounts").click()
    expect(page.get_by_role("heading", name="Review merge")).to_be_visible()
    page.get_by_role("link", name="Keep separate").click()
    expect(page.locator(".user-card")).to_have_count(2)


@pytest.mark.parametrize("width", [390, 1440])
def test_resolve_portal_conflict(invite_admin, session, width):  # noqa: F811
    page = invite_admin
    first, second = _user("emby"), _user()
    first.server.name = "Emby"
    second.server.name = "Jellyfin"
    first.username = "Alex"
    second.username = "Alex J"
    session.add_all([first, second])
    session.flush()
    auth.grant_portal([first, second], True)
    session.commit()
    page.set_viewport_size({"width": width, "height": 870})
    page.get_by_role("button", name="Users", exact=True).click()
    page.get_by_role("link", name="Review portal conflicts").click()
    expect(page.get_by_role("heading", name="Portal conflicts")).to_be_visible()
    capture(page, f"conflicts-{width}.png")
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Turn off portal access").last.click()
    expect(page.get_by_text("No portal conflicts.", exact=False)).to_be_visible()
    page.get_by_role("link", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{second.id}"]')
    card.get_by_role("button", name="Manage", exact=True).click()
    dialog = page.get_by_role("dialog", name="User Details")
    expect(dialog.get_by_text("already approved", exact=False)).to_be_visible()
    dialog.get_by_role("link", name="Review merge").click()
    expect(page.get_by_text("Portal stays on")).to_be_visible()


@pytest.mark.parametrize("width", [390, 1440])
def test_approve_shared_sign_in(invite_admin, session, width):  # noqa: F811
    page = invite_admin
    first, second = _user("emby"), _user()
    second.email = "second@example.org"
    session.add_all([first, second])
    session.flush()
    auth.grant_portal([first, second], True)
    session.commit()
    page.set_viewport_size({"width": width, "height": 870})
    page.get_by_role("button", name="Users", exact=True).click()
    for user in [first, second]:
        page.locator(f'.user-card[data-user-id="{user.id}"]').get_by_text(
            user.username, exact=True
        ).first.click()
    page.get_by_role("button", name="Review selected accounts").click()
    choice = page.get_by_label("Portal access and primary contact")
    expect(choice).to_have_value("")
    choice.select_option(str(second.id))
    page.get_by_label("I verified").check()
    capture(page, f"shared-{width}.png")
    page.get_by_role("button", name="Merge accounts").click()
    expect(page.get_by_text("Shared sign-in is on.", exact=False)).to_be_visible()
    page.get_by_role("link", name="Review portal access").click()
    expect(choice).to_have_value(str(second.id))
    choice.select_option("")
    page.get_by_label("I verified").check()
    page.get_by_role("button", name="Save access").click()
    expect(page.get_by_role("link", name="Review portal access")).to_be_visible()
    expect(page.get_by_text("Shared sign-in is on.", exact=False)).to_have_count(0)
