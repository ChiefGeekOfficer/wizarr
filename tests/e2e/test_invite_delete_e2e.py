"""Deleting through the real confirmation modal keeps the list visible."""

import threading

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from app.extensions import db
from app.models import Invitation, MediaServer


@pytest.fixture
def invite_admin(page, app, admin_user):
    seed("EMPTY", 0)  # Avoid the first-server setup redirect after login.
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        page.goto(f"http://127.0.0.1:{server.server_port}/login")
        page.fill("#username", "testadmin")
        page.fill("#password", "TestPass123")
        page.click("#password-login")
        page.wait_for_url(lambda url: "/login" not in url)
        yield page
    finally:
        server.shutdown()
        worker.join(timeout=5)


def seed(prefix, count):
    server = MediaServer(
        name=prefix, server_type="jellyfin", url="http://unused.invalid", api_key="test"
    )
    invites = [Invitation(code=f"{prefix}{i}", servers=[server]) for i in range(count)]
    db.session.add(server)
    db.session.add_all(invites)
    db.session.commit()
    return server.id, [inv.id for inv in invites]


def open_list(page):
    page.get_by_role("button", name="Invitations", exact=True).click()
    expect(page.locator("#invite_table .invite-card").first).to_be_visible()


def confirm_delete(page, invite_id):
    page.locator(f'.invite-card[data-invite-id="{invite_id}"]').get_by_title(
        "Delete invite", exact=True
    ).click()
    page.locator("#invite-modal").get_by_role(
        "button", name="Delete", exact=True
    ).click()


def assert_visible_list(page):
    # opacity:0 still satisfies Playwright's to_be_visible(). Check the section
    # that contains both the list and the confirmation modal after the swap.
    expect(page.locator("#content > section")).to_have_css("opacity", "1")
    expect(page.locator("#invite_table")).to_be_visible()
    expect(page.locator("#newInviteBtn")).to_be_enabled()


def test_repeated_deletes_preserve_remaining_cards_and_empty_state(invite_admin):
    page = invite_admin
    _server, ids = seed("KEEP", 3)
    open_list(page)
    for index, invite_id in enumerate(reversed(ids)):
        confirm_delete(page, invite_id)
        expect(page.locator("#invite_table .invite-card")).to_have_count(2 - index)
        expect(page.locator("#invite-modal")).to_be_empty()
        assert_visible_list(page)
    expect(
        page.get_by_text("There are currently no invitations.", exact=True)
    ).to_be_visible()


def test_delete_last_card_on_filtered_page_preserves_filter(invite_admin, monkeypatch):
    monkeypatch.setattr("app.blueprints.admin.routes.INVITES_PAGE_SIZE", 2)
    page = invite_admin
    server_id, ids = seed("SELECTED", 3)
    _other, other_ids = seed("OTHER", 1)
    open_list(page)
    page.locator("#invite_server_filter").select_option(str(server_id))
    expect(page.locator("#invite_table .invite-card")).to_have_count(2)
    page.get_by_role("button", name="Next", exact=True).click()
    expect(page.locator("#invite_page")).to_have_value("2")
    expect(page.locator("#invite_table .invite-card")).to_have_count(1)
    confirm_delete(page, ids[0])
    expect(page.locator("#invite_page")).to_have_value("1")
    expect(page.locator("#invite_server_filter")).to_have_value(str(server_id))
    expect(page.locator("#invite_table .invite-card")).to_have_count(2)
    expect(
        page.locator(f'.invite-card[data-invite-id="{other_ids[0]}"]')
    ).to_have_count(0)
    assert_visible_list(page)
    # Controls must still work after the delete, without a document refresh.
    page.locator("#invite_server_filter").select_option("")
    expect(
        page.locator(f'.invite-card[data-invite-id="{other_ids[0]}"]')
    ).to_be_visible()


def test_failed_delete_keeps_list_and_confirmation_for_retry(invite_admin):
    page = invite_admin
    _server, ids = seed("RETRY", 2)
    open_list(page)
    page.route("**/invite/table?delete_id=*", lambda route: route.fulfill(status=503))
    with page.expect_response(lambda response: "delete_id=" in response.url):
        confirm_delete(page, ids[0])
    expect(
        page.locator("#invite-modal").get_by_role("button", name="Delete", exact=True)
    ).to_be_visible()
    expect(page.locator("#invite_table .invite-card")).to_have_count(2)
    assert_visible_list(page)
    page.unroute("**/invite/table?delete_id=*")
    page.locator("#invite-modal").get_by_role(
        "button", name="Delete", exact=True
    ).click()
    expect(page.locator("#invite_table .invite-card")).to_have_count(1)
    assert_visible_list(page)
