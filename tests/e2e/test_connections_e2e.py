"""Platform-aware Seerr setup in full-page and real HTMX modal forms."""

import os
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import Connection, MediaServer
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401


@pytest.fixture
def connection_admin(invite_admin):  # noqa: F811
    ids = {}
    for kind in ("plex", "jellyfin", "emby"):
        server = MediaServer(
            name=f"Family {kind.title()}",
            server_type=kind,
            url="http://unused.invalid",
            api_key="synthetic-server-key",
        )
        db.session.add(server)
        db.session.flush()
        ids[kind] = str(server.id)
    db.session.commit()
    yield invite_admin, ids
    db.session.rollback()
    Connection.query.delete()
    db.session.commit()


def open_form(page, mode):
    origin = urlsplit(page.url)
    base = f"{origin.scheme}://{origin.netloc}"
    if mode == "modal":
        page.goto(f"{base}/settings")
        page.get_by_role("button", name="Connections", exact=True).click()
        page.get_by_role("button", name="Add Connection", exact=True).click()
        expect(page.locator("#connection-modal-backdrop")).to_be_visible()
    else:
        page.goto(f"{base}/settings/connections/create?connection_type=overseerr")
    page.locator("#connection_type").select_option("overseerr")
    return page.locator("form").filter(has=page.locator("#connection_type"))


def capture(page, filename):
    if directory := os.environ.get("WIZARR_CONNECTION_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        original_size = page.viewport_size
        page.set_viewport_size({"width": 1280, "height": 1300})
        page.screenshot(
            path=str(Path(directory) / filename), full_page=True, animations="disabled"
        )
        page.set_viewport_size(original_size)


@pytest.mark.parametrize("mode", ["page", "modal"])
def test_platform_fields_switch_without_losing_form_or_submitting(
    connection_admin, mode
):
    page, ids = connection_admin
    form = open_form(page, mode)
    form.locator("#name").fill("Family Requests")
    form.locator("#url").fill("https://requests.example.com")
    requests = []
    page.on(
        "request",
        lambda request: (
            requests.append(request.url)
            if "/settings/connections/" in request.url
            else None
        ),
    )
    form.locator("#media_server_id").select_option(ids["jellyfin"])
    expect(form.locator("#provision_media_users")).to_be_visible()
    expect(form.locator("#provision_plex_users")).to_be_hidden()
    expect(form.locator("#enable_watchlist_sync")).to_be_hidden()
    expect(form.locator("#api_key")).to_be_visible()
    capture(page, f"seerr-jellyfin-{mode}.png")

    form.locator("#media_server_id").select_option(ids["plex"])
    expect(form.locator("#provision_media_users")).to_be_hidden()
    expect(form.locator("#api_key")).to_be_hidden()
    provision = form.locator("#provision_plex_users")
    watchlist = form.locator("#enable_watchlist_sync")
    expect(provision).to_be_visible()
    expect(watchlist).to_be_visible()
    expect(watchlist).to_be_disabled()
    provision.check()
    expect(watchlist).to_be_enabled()
    watchlist.check()
    provision.uncheck()
    expect(watchlist).not_to_be_checked()
    expect(watchlist).to_be_disabled()
    capture(page, f"seerr-plex-{mode}.png")

    provision.check()
    watchlist.check()
    form.locator("#media_server_id").select_option(ids["emby"])
    expect(form.locator("#provision_media_users")).to_be_visible()
    expect(provision).to_be_hidden()
    expect(provision).to_be_disabled()
    expect(watchlist).not_to_be_checked()
    expect(watchlist).to_be_disabled()
    form.locator("#connection_type").select_option("ombi")
    expect(form.locator("#provision_media_users")).to_be_hidden()
    expect(form.locator("#api_key")).to_be_visible()
    form.locator("#connection_type").select_option("overseerr")
    expect(form.locator("#provision_media_users")).to_be_visible()
    expect(form.locator("#name")).to_have_value("Family Requests")
    expect(form.locator("#url")).to_have_value("https://requests.example.com")
    assert requests == [], "Changing a select must not submit or replace the form"
    page.set_viewport_size({"width": 390, "height": 844})
    form.get_by_role(
        "button", name="Test Connection", exact=True
    ).scroll_into_view_if_needed()
    expect(
        form.get_by_role("button", name="Create Connection", exact=True)
    ).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    if directory := os.environ.get("WIZARR_CONNECTION_SCREENSHOTS"):
        page.screenshot(
            path=str(Path(directory) / f"seerr-emby-{mode}-mobile.png"),
            animations="disabled",
        )


@pytest.mark.parametrize("kind", ["plex", "jellyfin"])
def test_test_connection_calls_service_with_provisioning_off(
    connection_admin, monkeypatch, kind
):
    page, ids = connection_admin
    calls = []

    def test_connection(_self, connection):
        calls.append(
            (
                connection.media_server_id,
                connection.provision_plex_users,
                connection.provision_media_users,
            )
        )
        return {
            "status": "success",
            "message": "Seerr is reachable. Account creation is off.",
        }

    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection",
        test_connection,
    )
    form = open_form(page, "modal")
    form.locator("#name").fill("Family Requests")
    form.locator("#media_server_id").select_option(ids[kind])
    form.locator("#url").fill("https://requests.example.com")
    form.get_by_role("button", name="Test Connection", exact=True).click()
    expect(form.locator("#test-result-area")).to_contain_text(
        "Seerr is reachable. Account creation is off."
    )
    assert calls == [(int(ids[kind]), False, False)]
    assert Connection.query.count() == 0


@pytest.mark.parametrize("mode", ["page", "modal"])
def test_native_provisioning_missing_key_has_friendly_validation(
    connection_admin, monkeypatch, mode
):
    page, ids = connection_admin
    calls = []
    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection",
        lambda *_: calls.append(True),
    )
    form = open_form(page, mode)
    form.locator("#name").fill("Family Requests")
    form.locator("#media_server_id").select_option(ids["jellyfin"])
    form.locator("#url").fill("https://requests.example.com")
    form.locator("#provision_media_users").check()
    form.get_by_role("button", name="Test Connection", exact=True).click()
    expect(form.locator("#test-result-area")).to_contain_text("API key")
    expect(form.locator("#test-result-area")).not_to_contain_text("Invalid form data:")
    expect(form.locator("#test-result-area")).not_to_contain_text("{'api_key':")
    assert calls == []
    form.get_by_role("button", name="Create Connection", exact=True).click()
    expect(page.locator("#name")).to_have_value("Family Requests")
    expect(page.locator("#media_server_id")).to_have_value(ids["jellyfin"])
    expect(page.locator("#provision_media_users")).to_be_checked()
    expect(
        page.get_by_text(
            "Enter your Seerr API key to create accounts for Jellyfin or Emby users.",
            exact=True,
        )
    ).to_be_visible()
    assert Connection.query.count() == 0
    assert calls == []
    if mode == "modal":
        expect(page.locator("#connection-modal-backdrop")).to_have_count(1)
        expect(
            page.get_by_role("button", name="Add Connection", exact=True)
        ).to_have_count(1)


def test_inflight_test_result_is_discarded_after_form_changes(
    connection_admin, monkeypatch
):
    page, ids = connection_admin
    started = threading.Event()
    release = threading.Event()
    calls = []

    def test_connection(_self, connection):
        calls.append(connection.url)
        started.set()
        assert release.wait(timeout=10), "Test response was not released"
        return {"status": "success", "message": f"Reachable: {connection.url}"}

    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection",
        test_connection,
    )
    form = open_form(page, "modal")
    form.locator("#name").fill("Family Requests")
    form.locator("#media_server_id").select_option(ids["jellyfin"])
    form.locator("#url").fill("https://old-requests.example.com")
    page.evaluate("""() => {
        window.connectionTestsFinished = 0;
        document.addEventListener('htmx:afterRequest', event => {
            if (event.detail.elt.getAttribute('hx-target') === '#test-result-area') {
                window.connectionTestsFinished++;
            }
        });
    }""")
    test_button = form.get_by_role("button", name="Test Connection", exact=True)
    test_button.click()
    try:
        assert started.wait(timeout=5)
        form.locator("#url").fill("https://new-requests.example.com")
    finally:
        release.set()
    page.wait_for_function("window.connectionTestsFinished === 1")
    expect(form.locator("#test-result-area")).to_be_empty()
    assert calls == ["https://old-requests.example.com"]

    test_button.click()
    expect(form.locator("#test-result-area")).to_contain_text(
        "Reachable: https://new-requests.example.com"
    )
    form.locator("#api_key").fill("synthetic-seerr-key")
    expect(form.locator("#test-result-area")).to_be_empty()
    test_button.click()
    expect(form.locator("#test-result-area")).to_contain_text("Reachable:")
    form.locator("#provision_media_users").check()
    expect(form.locator("#test-result-area")).to_be_empty()
    assert Connection.query.count() == 0
