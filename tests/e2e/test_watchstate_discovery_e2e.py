"""Browser-driven discovery and live updates without page navigation."""

import copy
import threading
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import User, WatchStateDiscovery, WatchStateLink
from app.services import watchstate
from app.services import watchstate_discovery as discovery
from app.services.watchstate_identity import BackendAccount
from tests.e2e.test_watchstate_e2e import (  # noqa: F401
    assert_streams_closed,
    cached_discovery,
    capture,
    configure,
    existing_user,
    invite_admin,
    no_external_services,
    observe_streams,
    watchstate_page,
)
from tests.test_watchstate import FakeWatchState


@pytest.fixture
def discovery_page(watchstate_page, monkeypatch):  # noqa: F811
    page, base, source_id, target_id = watchstate_page
    source, target = db.session.get(User, source_id), db.session.get(User, target_id)
    plex = BackendAccount("plex", "plex-uuid", "42", source.server.url, "")
    emby = BackendAccount("emby", "emby-uuid", target.token, target.server.url, "")
    api = FakeWatchState({"jane": {"plex": plex.payload(), "emby": emby.payload()}})
    api.reads = 0
    read = api.identity

    def identity(name):
        api.reads += 1
        return read(name)

    monkeypatch.setattr(api, "identity", identity)
    monkeypatch.setattr(
        api, "server_uuid", lambda kind, *_: f"{kind}-uuid", raising=False
    )
    monkeypatch.setattr(
        api,
        "server_users",
        lambda *_a, **_k: [{"id": target.token, "name": target.username}],
        raising=False,
    )
    monkeypatch.setattr(watchstate, "client", lambda: api)
    monkeypatch.setattr(discovery, "_source_account", lambda *_: plex)
    observe_streams(page)
    configure(page, base)
    return page, base, source_id, target_id, api


def open_lookup(page, base, user_id):
    with page.expect_response(
        lambda response: (
            response.url.endswith("/discover") and response.request.method == "POST"
        )
    ) as response:
        page.goto(base + f"/users/{user_id}/watchstate")
    assert response.value.status == 200
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "queued"
    )
    expect(page.locator("#watchstate-target-user")).to_have_count(0)
    expect(page.locator("[data-watchstate-countdown]")).to_have_count(0)
    expect(page.locator("#watchstate-live-status")).to_be_visible()
    page.evaluate("window.watchstateDocumentMarker = true")


def test_existing_match_streams_without_reload_or_manual_picker(
    discovery_page,
):
    page, base, user_id, _target_id, api = discovery_page
    page.set_viewport_size({"width": 1440, "height": 1000})
    posts = []
    page.on(
        "request",
        lambda request: (
            posts.append(request.url)
            if request.url.endswith("/discover") and request.method == "POST"
            else None
        ),
    )
    streams = []
    page.on(
        "response",
        lambda response: (
            streams.append(response)
            if response.url.endswith("/watchstate/events")
            else None
        ),
    )
    original = copy.deepcopy(api.configs)
    open_lookup(page, base, user_id)
    db.session.expire_all()
    assert db.session.get(WatchStateDiscovery, user_id).state == "queued"
    discovery.process_pending(api)
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "matched", timeout=20_000
    )
    expect(
        page.get_by_role("button", name="Sync Plex → Emby once", exact=True)
    ).to_be_visible()
    expect(page.locator("#watchstate-target-user")).not_to_be_visible()
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert_streams_closed(page)
    assert streams and streams[0].status == 200
    assert streams[0].headers["content-type"].startswith("text/event-stream")
    expect(page.locator("#watchstate-live-status")).to_contain_text(
        "Status is up to date"
    )
    assert WatchStateLink.query.count() == 1
    assert api.configs == original and api.writes == api.jobs == api.patch_calls == []
    capture(page, "automatic-match-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "automatic-match-mobile.png")
    reads = api.reads
    page.reload()
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "matched"
    )
    assert len(posts) == 1
    assert api.reads == reads
    assert WatchStateLink.query.count() == 1


def test_missing_match_shows_single_create_action_after_automatic_lookup(
    discovery_page,
):
    page, base, user_id, target_id, api = discovery_page
    api.configs.clear()
    page.set_viewport_size({"width": 390, "height": 844})
    open_lookup(page, base, user_id)
    discovery.process_pending(api)
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "missing", timeout=20_000
    )
    expect(page.locator("#watchstate-target-user")).to_be_visible()
    expect(
        page.get_by_role("button", name="Sync Plex → Emby once", exact=True)
    ).to_have_count(0)
    assert api.writes == api.jobs == []
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "missing-match-mobile.png")
    page.locator("#watchstate-target-user").select_option(str(target_id))
    page.get_by_role("button", name="Create watch-history match", exact=True).click()
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "queued"
    )
    db.session.expire_all()
    assert WatchStateLink.query.one().action == "create"
    assert api.writes == api.jobs == []


def test_failed_lookup_stops_live_updates_and_offers_refresh(discovery_page):
    page, base, user_id, _target_id, api = discovery_page
    page.clock.install()
    open_lookup(page, base, user_id)
    discovery.connection_failed()
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "error", timeout=20_000
    )
    assert_streams_closed(page)
    expect(
        page.get_by_role("button", name="Refresh match", exact=True)
    ).to_be_disabled()
    page.clock.fast_forward(31_000)
    expect(page.get_by_role("button", name="Refresh match", exact=True)).to_be_enabled()
    expect(page.locator("[data-watchstate-countdown]")).to_have_count(0)
    expect(
        page.get_by_role("button", name="Sync Plex → Emby once", exact=True)
    ).to_have_count(0)
    assert api.writes == api.jobs == []


def test_disconnected_stream_uses_visible_json_fallback_without_reload(discovery_page):
    page, base, user_id, _target_id, api = discovery_page
    page.route(
        "**/watchstate/events", lambda route: route.fulfill(status=503, body="Busy")
    )
    statuses = []
    page.on(
        "request",
        lambda request: (
            statuses.append(request.url)
            if request.url.endswith("/watchstate/status")
            else None
        ),
    )
    open_lookup(page, base, user_id)
    expect(page.locator("#watchstate-live-status")).to_contain_text(
        "Checking status every 5 seconds", ignore_case=True
    )
    discovery.process_pending(api)
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "matched", timeout=15_000
    )
    assert statuses
    assert page.evaluate("window.watchstateDocumentMarker === true")
    expect(page.locator("#watchstate-live-status")).to_contain_text(
        "Status is up to date"
    )
    expect(
        page.get_by_role("button", name="Sync Plex → Emby once", exact=True)
    ).to_be_visible()
    assert api.writes == api.jobs == []


def test_stream_renews_then_delivers_result_without_navigation(
    discovery_page, monkeypatch
):
    from app.services import watchstate_events

    page, base, user_id, _target_id, api = discovery_page
    monkeypatch.setattr(watchstate_events, "STREAM_SECONDS", 1)
    open_lookup(page, base, user_id)
    page.wait_for_function("window.watchstateStreams.length >= 2", timeout=10_000)
    assert page.evaluate("window.watchstateStreams[0].readyState === 2")
    discovery.process_pending(api)
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "matched", timeout=10_000
    )
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert_streams_closed(page)
    assert api.writes == api.jobs == []


@pytest.mark.parametrize("lookup_fails", [False, True])
def test_expired_discovery_during_sync_checks_once_and_keeps_streaming(
    discovery_page, lookup_fails
):
    page, base, user_id, target_id, api = discovery_page
    cached_discovery(user_id, "matched")
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=target_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="exporting",
        phase="export",
        action="copy",
        message="Updating Emby watch history.",
    )
    db.session.add(link)
    db.session.commit()
    if lookup_fails:
        page.route(
            "**/watchstate/discover",
            lambda route: route.fulfill(status=503, body="Unavailable"),
        )
    posts = []
    page.on(
        "request",
        lambda request: (
            posts.append(request.url)
            if request.url.endswith("/discover") and request.method == "POST"
            else None
        ),
    )
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "exporting"
    )
    page.evaluate("window.watchstateDocumentMarker = true")
    assert not posts
    with page.expect_response(lambda response: response.url.endswith("/discover")):
        row = db.session.get(WatchStateDiscovery, user_id)
        row.checked_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=6)
        db.session.commit()
    if not lookup_fails:
        expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
            "data-state", "queued"
        )
        discovery.process_pending(api)
    db.session.expire_all()
    link = db.session.get(WatchStateLink, link.id)
    link.state = "ready"
    link.phase = None
    link.message = "One-time sync completed."
    db.session.commit()
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "ready", timeout=10_000
    )
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert len(posts) == 1
    assert_streams_closed(page)
    if lookup_fails:
        expect(
            page.get_by_role("button", name="Retry match check", exact=True)
        ).to_be_enabled()
        expect(page.locator("#watchstate-discovery-heading")).to_have_text(
            "Could not refresh the match"
        )
        expect(
            page.locator("#watchstate-discovery-status .animate-pulse")
        ).to_have_count(0)
        expect(page.locator("#watchstate-live-status")).not_to_contain_text(
            "Status is up to date"
        )
    assert api.writes == api.jobs == []


def test_delayed_fallback_cannot_replace_newer_terminal_stream_state(
    discovery_page, monkeypatch
):
    from app.services import watchstate_events

    # This test needs its second stream to connect while withholding every HTTP
    # fallback. Other threaded test servers can still be releasing their SSE
    # leases; unrelated capacity pressure would invalidate that precondition.
    # Keep production capacity tests separate and capture this private pool in
    # its release callback (patching the global pool would affect old streams).
    slots = threading.BoundedSemaphore(2)

    def acquire_test_slot():
        if not slots.acquire(blocking=False):
            return None
        released = False

        def release():
            nonlocal released
            if not released:
                released = True
                slots.release()

        return release

    monkeypatch.setattr(watchstate_events, "acquire", acquire_test_slot)
    page, base, user_id, _target_id, api = discovery_page
    attempts = []
    delayed = []

    def intercept_stream(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            route.fulfill(status=503, body="Busy")
        else:
            route.continue_()

    def delay_status(route):
        response = route.fetch()
        delayed.append((route, response.json()))

    page.route("**/watchstate/events", intercept_stream)
    page.route("**/watchstate/status", delay_status)
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.locator("#watchstate-reconnect")).to_be_visible()
    # Let the route callback obtain a stale queued snapshot, withholding delivery.
    page.wait_for_timeout(300)
    assert delayed and delayed[0][1]["active"] is True
    page.locator("#watchstate-reconnect").click()
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "queued"
    )
    page.evaluate("window.watchstateDocumentMarker = true")
    discovery.process_pending(api)
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "matched", timeout=10_000
    )
    assert_streams_closed(page)
    route, old_snapshot = delayed[0]
    route.fulfill(status=200, json=old_snapshot)
    page.wait_for_timeout(300)
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "matched"
    )
    expect(
        page.get_by_role("button", name="Sync Plex → Emby once", exact=True)
    ).to_be_visible()
    expect(page.locator("#watchstate-live-status")).to_contain_text(
        "Status is up to date"
    )
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert api.writes == api.jobs == []
