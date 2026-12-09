"""Browser-driven lookup and polling of existing WatchState accounts."""

import copy

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import User, WatchStateDiscovery, WatchStateLink
from app.services import watchstate
from app.services import watchstate_discovery as discovery
from app.services.watchstate_identity import BackendAccount
from tests.e2e.test_watchstate_e2e import (  # noqa: F401
    capture,
    configure,
    existing_user,
    invite_admin,
    no_external_services,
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
    expect(page.locator("[data-watchstate-countdown]")).to_contain_text(
        "Next status update"
    )


def test_existing_match_is_discovered_and_reloaded_without_manual_picker(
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


def test_failed_lookup_stops_polling_and_offers_refresh(discovery_page):
    page, base, user_id, _target_id, api = discovery_page
    open_lookup(page, base, user_id)
    discovery.connection_failed()
    expect(page.get_by_test_id("watchstate-discovery")).to_have_attribute(
        "data-state", "error", timeout=20_000
    )
    expect(page.get_by_role("button", name="Refresh match", exact=True)).to_be_enabled(
        timeout=20_000
    )
    expect(page.locator("[data-watchstate-countdown]")).to_have_count(0)
    expect(
        page.get_by_role("button", name="Sync Plex → Emby once", exact=True)
    ).to_have_count(0)
    assert api.writes == api.jobs == []
