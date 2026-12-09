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


@pytest.fixture
def organized_invites(invite_admin):
    from datetime import UTC, datetime, timedelta

    from app.models import EmbyConnectOnboarding, Library, User

    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="test",
    )
    library = Library(name="Family Movies", external_id="movies", server=server)
    records = [
        Invitation(
            code="FAMILY2026",
            servers=[server],
            libraries=[library],
            emby_account_mode="optional",
        ),
        Invitation(code="TVNIGHT26", servers=[server], used=True, unlimited=True),
        Invitation(code="WELCOME26", servers=[server], emby_account_mode="connect"),
        Invitation(code="ACCEPTED26", servers=[server], used=True),
        Invitation(
            code="SUMMER26",
            servers=[server],
            expires=datetime.now(UTC) - timedelta(days=90),
        ),
    ]
    user = User(username="Taylor", token="test", code="ACCEPTED26", server=server)
    records[3].users.append(user)
    db.session.add_all(records)
    db.session.flush()
    db.session.add(
        EmbyConnectOnboarding(
            invitation_id=records[2].id,
            server_id=server.id,
            slot="single",
            owner_hash="test",
            username="Jordan",
            email="test@example.invalid",
            connect_email="test@example.invalid",
            state="pending",
        )
    )
    db.session.commit()
    return invite_admin, server.id, [record.id for record in records]


def test_status_search_details_and_copy(organized_invites):
    page, server_id, ids = organized_invites
    open_list(page)
    expect(page.locator(".invite-row")).to_have_count(3)
    expect(page.locator("#invite_status_active")).to_have_attribute(
        "aria-pressed", "true"
    )
    expect(page.locator(f"#emby-setup-badge-{ids[2]}")).to_have_text(
        "Awaiting Connect verification"
    )
    row = page.locator(f'.invite-row[data-invite-id="{ids[0]}"]')
    expect(row.get_by_text("Family Emby: Family Movies", exact=True)).to_be_hidden()
    row.locator("summary").click()
    expect(row.get_by_text("Family Emby: Family Movies", exact=True)).to_be_visible()
    expect(row.get_by_text("Let the invitee choose", exact=True)).to_be_visible()
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    row.get_by_title("Copy invite link").click()
    expect(row.get_by_role("button", name="Copied!", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()").endswith("/j/FAMILY2026")
    page.locator("#invite_status_used").click()
    expect(page.locator(".invite-row")).to_have_count(1)
    page.locator("#invite_search").fill("taylor")
    expect(page.locator(".invite-row h2")).to_have_text("ACCEPTED26")
    page.locator("#invite_server_filter").select_option(str(server_id))
    expect(page.locator("#invite_status")).to_have_value("used")
    confirm_delete(page, ids[3])
    expect(page.locator(".invite-row")).to_have_count(0)
    expect(page.locator("#invite_search")).to_have_value("taylor")
    expect(page.locator("#invite_server_filter")).to_have_value(str(server_id))
    expect(page.locator("#invite_status")).to_have_value("used")
    page.locator("#invite_search").fill("")
    page.locator("#invite_status_expired").click()
    expect(page.locator(".invite-row h2")).to_have_text("SUMMER26")
    page.locator("#invite_status_all").click()
    expect(page.locator(".invite-row")).to_have_count(4)


def test_creation_preserves_active_filters(organized_invites):
    page, server_id, _ids = organized_invites
    open_list(page)
    page.locator("#invite_status_all").click()
    page.locator("#invite_search").fill("FAMILY")
    expect(page.locator(".invite-row")).to_have_count(1)
    page.locator("#invite_server_filter").select_option(str(server_id))
    page.locator("#newInviteBtn").click()
    expect(page.locator("#inviteModalContent")).to_be_visible()
    with page.expect_response(lambda response: "/invite/table" in response.url):
        page.evaluate(
            """serverId => htmx.ajax('POST', '/invite', {
            target: '#inviteModalContent', swap: 'innerHTML',
            values: {server_ids: serverId, expires: 'never'}
        })""",
            server_id,
        )
    expect(page.locator("#link")).to_be_visible()
    expect(page.locator("#invite_status")).to_have_value("all")
    expect(page.locator("#invite_search")).to_have_value("FAMILY")
    expect(page.locator("#invite_server_filter")).to_have_value(str(server_id))
    expect(page.locator(".invite-row h2")).to_have_text("FAMILY2026")


@pytest.mark.parametrize("width", [390, 1440, 1920])
def test_compact_list_responsive_layout(organized_invites, width):
    import os
    from pathlib import Path

    page, _server, _ids = organized_invites
    page.set_viewport_size({"width": width, "height": 1000})
    open_list(page)
    page.locator("#invite_status_all").click()
    expect(page.locator(".invite-row")).to_have_count(5)
    columns = 3 if width >= 1536 else 2 if width >= 1024 else 1
    rows = page.locator(".invite-row")
    grid_width = rows.first.locator("..").bounding_box()["width"]
    assert rows.first.bounding_box()["width"] <= grid_width / columns + 1
    if columns > 1:
        assert abs(rows.first.bounding_box()["y"] - rows.nth(1).bounding_box()["y"]) < 1
        neighbor_height = rows.nth(1).bounding_box()["height"]
        rows.first.locator("summary").click()
        assert abs(rows.nth(1).bounding_box()["height"] - neighbor_height) < 1
        rows.first.locator("summary").click()
    # One result must keep a single column's width rather than fill the grid.
    page.locator("#invite_search").fill("FAMILY2026")
    expect(rows).to_have_count(1)
    assert rows.first.bounding_box()["width"] <= grid_width / columns + 1
    if width == 1440 and (output := os.environ.get("WIZARR_LIST_SCREENSHOTS")):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.locator("#content").evaluate("(element) => { element.scrollTop = 0; }")
        page.screenshot(
            path=str(Path(output) / "invitation-single-desktop.png"),
            animations="disabled",
        )
    page.locator("#invite_search").fill("")
    expect(rows).to_have_count(5)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    row = page.locator(".invite-row").last
    expect(row.get_by_title("Copy invite link")).to_be_visible()
    row.locator("summary").click()
    expect(row.get_by_text("Family Emby: Family Movies", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    if output := os.environ.get("WIZARR_LIST_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        # The admin shell scrolls #content rather than the document. Capture
        # the top of the page, after HTMX finishes its attribute settle phase.
        page.locator("#invite_status_active").click()
        expect(page.locator(".invite-row")).to_have_count(3)
        page.locator(".invite-row").last.locator("summary").click()
        page.locator("#content").evaluate("(element) => { element.scrollTop = 0; }")
        expect(page.locator("#invite_status_active")).to_have_css(
            "background-color", "rgb(254, 65, 85)"
        )
        page.screenshot(
            path=str(Path(output) / f"invitations-{width}.png"),
            full_page=True,
            animations="disabled",
        )
    page.evaluate("localStorage.setItem('color-theme', 'light')")
    page.locator("#mobile-theme-toggle" if width < 768 else "#theme-toggle").click()
    expect(page.locator(".invite-row").first).to_have_css(
        "background-color",
        "oklch(0.278 0.033 256.848)",
    )
    if output:
        page.screenshot(
            path=str(Path(output) / f"invitations-{width}-dark.png"),
            full_page=True,
            animations="disabled",
        )


def test_support_banner_can_be_hidden_and_restored(invite_admin):
    import os
    from pathlib import Path

    page = invite_admin
    page.set_viewport_size({"width": 1440, "height": 1000})
    expect(page.locator("#support-banner")).to_be_visible()
    initial_content_height = page.locator("#content").bounding_box()["height"]
    page.get_by_role("button", name="Settings", exact=True).click()
    option = page.get_by_label("Hide support banner", exact=True)
    expect(option).not_to_be_checked()
    page.locator("#server_name").fill("Family Media")
    option.check()
    with page.expect_navigation():
        page.get_by_role("button", name="Save Settings", exact=True).click()
    expect(page.locator("#support-banner")).to_have_count(0)
    expect(option).to_be_checked()
    assert page.locator("#content").bounding_box()["height"] > initial_content_height
    page.reload()
    expect(page.locator("#support-banner")).to_have_count(0)
    expect(option).to_be_checked()
    if output := os.environ.get("WIZARR_LIST_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.locator("#content").evaluate("(element) => { element.scrollTop = 0; }")
        page.screenshot(
            path=str(Path(output) / "support-banner-hidden.png"), animations="disabled"
        )
    option.uncheck()
    with page.expect_navigation():
        page.get_by_role("button", name="Save Settings", exact=True).click()
    expect(page.locator("#support-banner")).to_be_visible()
    expect(option).not_to_be_checked()
