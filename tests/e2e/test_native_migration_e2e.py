"""Real browser/SSE native migration with in-memory media-server adapters."""

import os
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.native_models import NativeMigrationJob
from app.services import native_migration as migration
from tests.e2e.stream_helpers import assert_streams_closed, observe_streams
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401
from tests.test_native_migration_routes import media_item, native_pair  # noqa: F401


def capture(page, name):
    if directory := os.environ.get("WIZARR_NATIVE_SCREENSHOTS"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        expect(page.locator("main")).to_have_count(1)
        expect(
            page.get_by_role("heading", name="Copy watch history", exact=True)
        ).to_have_count(1)
        viewport = page.viewport_size
        height = page.evaluate("document.documentElement.scrollHeight")
        if height > viewport["height"]:
            # Also capture the actual scrolling viewport as evidence that the
            # bottom actions remain reachable without changing device height.
            page.screenshot(
                path=str(Path(directory) / name.replace(".png", "-viewport.png")),
                animations="disabled",
            )
            # Chrome's captureBeyondViewport produced repeated compositor tiles
            # after a desktop-to-mobile resize. Capture a single painted viewport
            # at the document's height instead of relying on that full-page path.
            page.set_viewport_size({"width": viewport["width"], "height": height})
        page.evaluate(
            "async () => { await document.fonts.ready; window.scrollTo(0, 0); await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))); }"
        )
        page.screenshot(path=str(Path(directory) / name), animations="disabled")
        page.set_viewport_size(viewport)


def assert_green_finished_badge(page):
    """Check rendered CSS, so missing compiled Tailwind rules cannot pass."""
    badge = page.get_by_text("Finished", exact=True)
    expect(badge).to_be_visible()
    colors = badge.evaluate("""element => {
        const css = getComputedStyle(element);
        const canvas = document.createElement('canvas');
        canvas.width = canvas.height = 1;
        const context = canvas.getContext('2d');
        return [css.color, css.backgroundColor].map(color => {
            context.clearRect(0, 0, 1, 1);
            context.fillStyle = color;
            context.fillRect(0, 0, 1, 1);
            return {css: color, rgba: Array.from(context.getImageData(0, 0, 1, 1).data)};
        });
    }""")
    for color in colors:
        red, green, blue, alpha = color["rgba"]
        assert alpha == 255, colors
        assert green > red + 10 and green > blue + 10, colors


@pytest.fixture
def native_browser(invite_admin, native_pair):  # noqa: F811
    page = invite_admin
    source, target, stores, writes = native_pair
    observe_streams(page)
    base = page.url.split("/admin")[0]
    return page, base, source, target, stores, writes


def start_preview(page, base, source, target):
    page.goto(base + f"/users/{source.id}/migration")
    expect(
        page.get_by_role("heading", name="Copy watch history", exact=True)
    ).to_be_visible()
    expect(
        page.get_by_text("People sign in directly to their media servers", exact=False)
    ).to_be_visible()
    page.locator("#target_id").select_option(str(target.id))
    page.locator('input[name="same_person"]').check()
    page.get_by_role("button", name="Prepare preview", exact=True).click()
    expect(page.get_by_text("Preparing preview", exact=True)).to_be_visible()
    page.evaluate("window.nativeMigrationDocumentMarker = true")
    db.session.expire_all()
    return NativeMigrationJob.query.one().id


@pytest.mark.parametrize("platform", ["emby", "jellyfin"])
def test_preview_copy_and_verified_results_arrive_over_real_sse(
    native_browser, platform
):
    page, base, source, target, stores, writes = native_browser
    destination = "Emby" if platform == "emby" else "Jellyfin"
    stores[source.id]["source-already"] = media_item(
        "source-already",
        watched=True,
        provider="tt2000002",
        title="Previously watched example",
    )
    stores[target.id]["target-already"] = media_item(
        "target-already",
        watched=True,
        provider="tt2000002",
        title="Previously watched example",
    )
    target.server.server_type = platform
    target.server.name = "Example " + platform.title()
    db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.evaluate(
        "localStorage.setItem('color-theme', 'light'); document.documentElement.classList.remove('dark')"
    )
    job_id = start_preview(page, base, source, target)
    assert not writes
    migration.process_job(job_id)
    expect(page.get_by_text("Preview ready", exact=True)).to_be_visible(timeout=15_000)
    assert page.evaluate("window.nativeMigrationDocumentMarker === true")
    assert_streams_closed(page)
    ready_label = f"Ready to mark watched in {destination}"
    already_label = f"Already marked watched in {destination}"
    expect(page.get_by_text(ready_label, exact=True)).to_be_visible()
    expect(page.get_by_text(already_label, exact=True)).to_be_visible()
    for label in (ready_label, already_label):
        expect(
            page.get_by_text(label, exact=True).locator("..").locator("dd")
        ).to_have_text("1")
    expect(
        page.get_by_text(
            f"Already marked watched means {destination} already has that status for this account. No update is needed for those items.",
            exact=True,
        )
    ).to_be_visible()
    page.get_by_text("Item results", exact=False).click()
    expect(
        page.locator("#native-results li").filter(has_text="Previously watched example")
    ).to_contain_text(already_label)
    expect(
        page.locator("#native-results li").filter(has_text="Example Movie")
    ).to_contain_text(ready_label)
    page.get_by_text("Item results", exact=False).click()
    desktop_action = page.get_by_role(
        "button", name="Copy eligible watched states", exact=True
    )
    action_box = desktop_action.bounding_box()
    assert action_box and action_box["y"] + action_box["height"] < 700
    capture(page, f"native-{platform}-preview-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    button = page.get_by_role("button", name="Copy eligible watched states", exact=True)
    button.scroll_into_view_if_needed()
    expect(button).to_be_in_viewport()
    expect(page.locator("main")).to_have_count(1)
    expect(
        page.get_by_role("heading", name="Copy watch history", exact=True)
    ).to_have_count(1)
    capture(page, f"native-{platform}-preview-mobile.png")
    page.locator('input[name="other_sync_paused"]').check()
    page.get_by_role("button", name="Copy eligible watched states", exact=True).click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    page.evaluate("window.nativeMigrationDocumentMarker = 'applying'")
    assert not writes
    migration.process_job(job_id)
    expect(page.get_by_text("Finished", exact=True)).to_be_visible(timeout=15_000)
    verified_label = f"Marked watched in {destination}"
    expect(page.get_by_text(verified_label, exact=True)).to_be_visible()
    expect(page.get_by_text(already_label, exact=True)).to_be_visible()
    for label in (verified_label, already_label):
        expect(
            page.get_by_text(label, exact=True).locator("..").locator("dd")
        ).to_have_text("1")
    page.get_by_text("Item results", exact=False).click()
    expect(
        page.locator("#native-results li").filter(has_text="Previously watched example")
    ).to_contain_text(already_label)
    expect(
        page.locator("#native-results li").filter(has_text="Example Movie")
    ).to_contain_text(verified_label)
    assert_green_finished_badge(page)
    assert page.evaluate("window.nativeMigrationDocumentMarker === 'applying'")
    assert_streams_closed(page)
    assert len(writes) == 1
    assert writes[0][1] == "target-movie"
    assert stores[target.id]["target-already"]["watched"] is True
    assert source.email != target.email
    db.session.expire_all()
    assert source.identity_id == target.identity_id
    assert source.identity_link_source == target.identity_link_source == "manual"
    assert "PRIVATE-" not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, f"native-{platform}-completed-mobile.png")
    page.set_viewport_size({"width": 1440, "height": 1000})
    capture(page, f"native-{platform}-completed-desktop.png")
    page.evaluate("document.documentElement.classList.add('dark')")
    expect(page.locator("html")).to_have_class("dark")
    assert_green_finished_badge(page)
    capture(page, f"native-{platform}-completed-dark-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert_green_finished_badge(page)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, f"native-{platform}-completed-dark-mobile.png")


def test_sse_unavailable_falls_back_to_real_status_requests(native_browser):
    page, base, source, target, _stores, writes = native_browser
    page.route(
        "**/migration/events", lambda route: route.fulfill(status=503, body="Busy")
    )
    requests = []
    page.on(
        "request",
        lambda request: (
            requests.append(request.url)
            if request.url.endswith("/migration/status")
            else None
        ),
    )
    job_id = start_preview(page, base, source, target)
    migration.process_job(job_id)
    expect(page.get_by_text("Preview ready", exact=True)).to_be_visible(timeout=15_000)
    assert requests
    assert page.evaluate("window.nativeMigrationDocumentMarker === true")
    assert not writes


def test_confirmation_and_item_results_are_readable_and_escaped(native_browser):
    page, base, source, target, stores, writes = native_browser
    stores[source.id]["source-movie"]["title"] = (
        '<img src=x onerror="window.titleInjection=true">'
    )
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base + f"/users/{source.id}/migration")
    page.locator("#target_id").select_option(str(target.id))
    page.get_by_role("button", name="Prepare preview", exact=True).click()
    assert page.locator('input[name="same_person"]').evaluate(
        "element => element.validity.valueMissing"
    )
    assert NativeMigrationJob.query.count() == 0
    page.locator('input[name="same_person"]').check()
    page.get_by_role("button", name="Prepare preview", exact=True).click()
    expect(page.get_by_text("Preparing preview", exact=True)).to_be_visible()
    db.session.expire_all()
    migration.process_job(NativeMigrationJob.query.one().id)
    expect(page.get_by_text("Preview ready", exact=True)).to_be_visible(timeout=15_000)
    page.get_by_text("Item results", exact=False).click()
    expect(page.locator("#native-results li strong")).to_have_text(
        stores[source.id]["source-movie"]["title"]
    )
    assert page.evaluate("window.titleInjection === undefined")
    assert not writes
    page.get_by_role("button", name="Copy eligible watched states", exact=True).click()
    assert page.locator('input[name="other_sync_paused"]').evaluate(
        "element => element.validity.valueMissing"
    )
    assert not writes


def test_delayed_poll_cannot_restore_preparing_after_terminal_sse(native_browser):
    page, base, source, target, _stores, writes = native_browser
    attempts, delayed = [], []

    def stream(route):
        attempts.append(route.request.url)
        if len(attempts) == 1:
            route.fulfill(status=503, body="Busy")
        else:
            route.continue_()

    def hold_status(route):
        response = route.fetch()
        delayed.append((route, response.json()))

    page.route("**/migration/events", stream)
    page.route("**/migration/status", hold_status)
    job_id = start_preview(page, base, source, target)
    page.wait_for_timeout(3500)
    assert delayed and delayed[0][1]["active"] is True
    # Returning to a visible tab reconnects the stream while the old poll is pending.
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_function("window.statusStreams.length >= 2")
    migration.process_job(job_id)
    expect(page.get_by_text("Preview ready", exact=True)).to_be_visible(timeout=15_000)
    assert_streams_closed(page)
    delayed[0][0].fulfill(status=200, json=delayed[0][1])
    page.wait_for_timeout(300)
    expect(page.get_by_text("Preview ready", exact=True)).to_be_visible()
    expect(page.get_by_text("Preparing preview", exact=True)).to_have_count(0)
    assert page.evaluate("window.nativeMigrationDocumentMarker === true")
    assert not writes


def test_expired_admin_session_stops_polling_and_explains_sign_in(native_browser):
    page, base, source, target, _stores, writes = native_browser
    page.route(
        "**/migration/events", lambda route: route.fulfill(status=503, body="Busy")
    )
    calls = []

    def expired(route):
        calls.append(route.request.url)
        route.fulfill(status=401, body="Authentication required")

    page.route("**/migration/status", expired)
    start_preview(page, base, source, target)
    expect(page.locator("#native-live-status")).to_contain_text(
        re.compile("sign in", re.I), timeout=10_000
    )
    page.wait_for_timeout(5500)
    assert len(calls) == 1
    assert not writes


def test_access_outage_can_resume_same_preview_after_confirmation(
    native_browser, monkeypatch
):
    from app.services.native_media_state import NativeStateError

    page, base, source, target, _stores, writes = native_browser
    job_id = start_preview(page, base, source, target)
    migration.process_job(job_id)
    expect(page.get_by_text("Preview ready", exact=True)).to_be_visible(timeout=15_000)
    page.locator('input[name="other_sync_paused"]').check()
    page.get_by_role("button", name="Copy eligible watched states", exact=True).click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    real_open = migration.open_account

    def unavailable(_user):
        raise NativeStateError("The server could not be reached.")

    monkeypatch.setattr(migration, "open_account", unavailable)
    migration.process_job(job_id)
    expect(page.get_by_text("Needs review", exact=True)).to_be_visible(timeout=15_000)
    resume_button = page.get_by_role("button", name="Resume remaining copy", exact=True)
    expect(resume_button).to_be_visible()
    assert not writes
    capture(page, "native-resume-after-outage.png")
    resume_button.click()
    expect(page.get_by_text("Needs review", exact=True)).to_be_visible()
    assert page.locator('input[name="other_sync_paused"]').evaluate(
        "element => !element.validity.valid"
    )
    monkeypatch.setattr(migration, "open_account", real_open)
    page.locator('input[name="other_sync_paused"]').check()
    resume_button.click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    assert NativeMigrationJob.query.count() == 1 and not writes
    migration.process_job(job_id)
    expect(page.get_by_text("Finished", exact=True)).to_be_visible(timeout=15_000)
    assert len(writes) == 1
    expect(resume_button).to_have_count(0)
    assert_streams_closed(page)
