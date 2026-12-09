"""Mobile UI against the real Flask app with all Emby HTTP calls mocked."""

import os
import threading
from pathlib import Path

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation
from tests.test_emby_connect import PATH, PAYLOAD, UID, setup_connect  # noqa: F401 - shared fixture


@pytest.fixture
def connect_server(app, setup_connect):  # noqa: F811 - imported pytest fixture
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{server.server_port}", setup_connect
    server.shutdown()
    worker.join(timeout=5)


def _screenshot(page, name):
    if output := os.getenv("EMBY_SCREENSHOTS"):
        folder = Path(output)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / f"{name}.png"), full_page=True)


def test_phone_connect_prefill_pending_confirmation_and_each_tv(page, connect_server):
    url, (_inv, fake) = connect_server
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}/emby/connect/CONNECT1")
    expect(page.get_by_role("heading", name="Set up your accounts")).to_be_visible()
    _screenshot(page, "emby-connect-mobile")
    page.get_by_label("Username", exact=True).fill("family")
    page.get_by_label("Email", exact=True).fill("family@example.com")
    expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
        "family@example.com"
    )
    page.get_by_label("Emby Connect email", exact=True).fill("connect@example.com")
    page.get_by_label("Email", exact=True).fill("contact@example.com")
    expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
        "connect@example.com"
    )
    page.get_by_label("Local server password", exact=True).fill("LocalPassword1")
    page.get_by_label("Confirm local password", exact=True).fill("LocalPassword1")
    page.get_by_role("checkbox").check()
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.get_by_role("button", name="Create local account and link Connect").click()
    expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
    _screenshot(page, "emby-connect-pending-mobile")
    fake.pending = []
    page.get_by_role("button", name="I've confirmed the email — check link").click()
    expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
    expect(
        page.get_by_role("button", name="Verify with Emby Connect", exact=True)
    ).to_be_visible()
    expect(page.get_by_role("heading", name="Connect link verified")).to_have_count(0)
    assert fake.count("/Users/New") == 1
    assert "ADMIN-SECRET" not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_phone_local_only_keeps_normal_form(page, connect_server):
    url, (inv, _fake) = connect_server
    local = Invitation(
        code="LOCAL123", emby_account_mode="local", servers=list(inv.servers)
    )
    db.session.add(local)
    db.session.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}/j/LOCAL123")
    page.locator("#accept-invite-btn").click()
    expect(page.locator("#welcome-screen")).to_be_hidden()
    expect(page.locator("#form-screen")).to_have_css("opacity", "1")
    for field in page.locator("#form-screen .form-field").all():
        expect(field).to_have_css("opacity", "1")
    expect(page.locator("#form-screen")).to_be_visible()
    expect(
        page.get_by_text(
            "Local only — create a username and password for this Emby server."
        )
    ).to_be_visible()
    assert page.locator('input[name="connect_email"]').count() == 0
    _screenshot(page, "emby-local-only-mobile")


def test_pending_auto_check_is_read_only_and_manual_check_shows_busy_feedback(
    page, connect_server
):
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    page.clock.install()
    page.reload()
    expect(page.locator("[data-poll-countdown]")).to_contain_text("15 seconds")
    before = len(fake.calls)
    with page.expect_response("**/status") as checked:
        page.clock.fast_forward(15_000)
    assert checked.value.json()["outcome"] == "waiting"
    expect(page.locator("[data-poll-last-check]")).to_contain_text("Last checked")
    assert len(fake.calls) > before
    assert all(method == "GET" for method, _path, _kwargs in fake.calls[before:])
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1

    # Pause navigation after the app's submit handler so its feedback is visible.
    page.evaluate("""document.querySelector('[data-connect-manual-check]').addEventListener('submit',
        event => event.preventDefault(), {once: true})""")
    button = page.get_by_role("button", name="I've confirmed the email — check link")
    button.click(no_wait_after=True)
    # Inspect the feedback before allowing the real document submission.
    assert page.evaluate(
        "document.querySelector('[data-connect-manual-check] button[type=submit]').disabled"
    )
    assert (
        page.evaluate(
            "document.querySelector('[data-connect-manual-check] button[type=submit]').textContent"
        )
        == "Checking your link…"
    )
    assert (
        page.evaluate(
            "document.querySelector('[data-connect-manual-check] [data-submit-status]').hidden"
        )
        is False
    )
    assert (
        page.evaluate(
            "document.querySelector('[data-connect-manual-check]').getAttribute('aria-busy')"
        )
        == "true"
    )
    before_manual = len(fake.calls)
    page.clock.fast_forward(60_000)
    assert len(fake.calls) == before_manual  # Submission stops automatic checks.
    fake.pending = []
    page.evaluate("document.querySelector('[data-connect-manual-check]').submit()")
    expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
    expect(page.get_by_role("heading", name="Connect link verified")).to_have_count(0)
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_invalid_details_do_not_disable_submit(page, connect_server):
    url, _ = connect_server
    page.goto(f"{url}{PATH}")
    page.get_by_role("button", name="Create local account and link Connect").click()
    expect(
        page.get_by_role("button", name="Create local account and link Connect")
    ).to_be_enabled()
    expect(page.locator("[data-submit-status]")).to_be_hidden()


@pytest.mark.parametrize("use_connect", [False, True])
def test_optional_animated_acceptance_choice_and_completion(
    page, connect_server, use_connect
):
    url, (inv, fake) = connect_server
    inv.emby_account_mode = "optional"
    db.session.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}/j/CONNECT1")
    expect(page.locator("#accept-invite-btn")).to_be_visible()
    _screenshot(page, "emby-optional-welcome-mobile")
    page.locator("#accept-invite-btn").click()
    expect(page.locator("#form-screen")).to_have_css("opacity", "1")
    for field in page.locator("#form-screen .form-field").all():
        expect(field).to_have_css("opacity", "1")
    assert page.locator('input[name="connect_email"]').count() == 0
    page.locator("#username").fill(PAYLOAD["username"])
    page.locator("#email").fill(PAYLOAD["email"])
    page.locator("#password").fill(PAYLOAD["password"])
    page.locator("#confirm_password").fill(PAYLOAD["password"])
    page.locator("#submit-btn").click()
    expect(page.get_by_role("heading", name="Make TV sign-in easier")).to_be_visible()
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    _screenshot(page, "emby-optional-choice-mobile")
    if use_connect:
        page.get_by_role("button", name="Yes, set up Emby Connect").click()
        expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
            PAYLOAD["email"]
        )
        page.get_by_label("Emby Connect email", exact=True).fill(
            PAYLOAD["connect_email"]
        )
        expect(page.get_by_role("checkbox")).to_have_count(0)
        _screenshot(page, "emby-optional-email-mobile")
        page.get_by_role("button", name="Finish setup", exact=True).click()
        expect(
            page.get_by_role("heading", name="Connect link verified")
        ).to_be_visible()
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    else:
        page.get_by_role("button", name="Skip Connect — use local sign-in").click()
        expect(
            page.get_by_role("heading", name="Your local account is ready")
        ).to_be_visible()
        assert fake.count(f"/Users/{UID}/Connect/Link") == 0
        _screenshot(page, "emby-optional-local-complete-mobile")
    assert fake.count("/Users/New") == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


@pytest.mark.parametrize(
    ("width", "font_size", "animated"),
    [(1440, 16, True), (1024, 24, True), (390, 16, True), (1440, 16, False)],
    ids=["desktop", "large-text", "phone", "without-animation-library"],
)
def test_optional_form_button_fits_and_reaches_connect_choice(
    page, connect_server, width, font_size, animated
):
    url, (inv, fake) = connect_server
    inv.emby_account_mode = "optional"
    db.session.commit()
    page.set_viewport_size({"width": width, "height": 740})
    if not animated:
        page.route("**/vendor/anime.min.js*", lambda route: route.abort())
    page.goto(f"{url}/j/CONNECT1")
    page.add_style_tag(content=f"html {{ font-size: {font_size}px; }}")
    page.locator("#accept-invite-btn").click()
    for field in page.locator("#form-screen .form-field").all():
        expect(field).to_have_css("opacity", "1")

    def assert_button_fits():
        # Playwright's visible assertion allows partially clipped elements.
        # Check the full button and hit-test its bottom edge after scrolling.
        button = page.locator("#submit-btn")
        button.scroll_into_view_if_needed()
        assert button.evaluate("""button => {
            const b = button.getBoundingClientRect();
            const card = document.getElementById('card-container').getBoundingClientRect();
            const bottom = document.elementFromPoint(b.x + b.width / 2, b.bottom - 4);
            return b.bottom <= card.bottom - 8 && button.contains(bottom);
        }"""), (
            "The full Create Account button must fit inside the card and be clickable"
        )
        assert page.evaluate(
            "document.documentElement.scrollWidth <= window.innerWidth"
        )

    if width == 1440 and animated:
        _screenshot(page, "emby-optional-account-desktop")
    assert_button_fits()
    page.locator("#username").fill(PAYLOAD["username"])
    page.locator("#email").fill(PAYLOAD["email"])
    page.locator("#password").fill(PAYLOAD["password"])
    page.locator("#confirm_password").fill("Different123")
    page.locator("#submit-btn").click()
    expect(page.get_by_text("Passwords must match.", exact=True)).to_be_visible()
    assert_button_fits()  # The server-rendered error form must also grow.
    page.locator("#password").fill(PAYLOAD["password"])
    page.locator("#confirm_password").fill(PAYLOAD["password"])
    page.locator("#submit-btn").click()
    expect(page.get_by_role("button", name="Yes, set up Emby Connect")).to_be_visible()
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0


def optional_details(page, connect_server):
    url, (inv, fake) = connect_server
    inv.emby_account_mode = "optional"
    db.session.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    page.reload()
    page.get_by_role("button", name="Yes, set up Emby Connect").click()
    expect(page.get_by_role("checkbox")).to_have_count(0)
    page.get_by_label("Emby Connect email", exact=True).fill(PAYLOAD["connect_email"])
    return url, fake


@pytest.mark.parametrize("new_connect_account", [False, True], ids=["existing", "new"])
def test_optional_signup_return_or_existing_finish_reuses_local_account(
    page, connect_server, new_connect_account
):
    from app.models import User

    # Explicitly control return visibility; popup focus behavior varies by browser.
    page.add_init_script(
        "Object.defineProperty(document, 'hidden', {configurable: true, get: () => false})"
    )
    url, fake = optional_details(page, connect_server)
    account_id = EmbyConnectOnboarding.query.one().id
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    _screenshot(page, "connect-simple-email-phone")
    if new_connect_account:
        page.context.route(
            "https://emby.media/community/register/",
            lambda route: route.fulfill(
                content_type="text/html", body="<h1>Separate Emby signup</h1>"
            ),
        )
        with page.expect_popup() as popup_info:
            page.get_by_role(
                "button", name="Create Emby Connect account", exact=True
            ).click()
        popup = popup_info.value
        expect(
            popup.get_by_role("heading", name="Separate Emby signup")
        ).to_be_visible()
        expect(
            page.get_by_role("heading", name="Finish your Connect signup")
        ).to_be_visible()
        db.session.expire_all()
        assert EmbyConnectOnboarding.query.one().state == "connect_waiting"
        assert fake.count(f"/Users/{UID}/Connect/Link") == 0
        # Initial/restored visibility is not enough; a real hidden transition is required.
        page.evaluate(
            "window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))"
        )
        assert fake.count(f"/Users/{UID}/Connect/Link") == 0
        _screenshot(page, "connect-signup-return-phone")
        fake.result.update(IsNewUserInvitation=True, IsPending=True)
        with page.expect_response("**/resume"):
            page.evaluate("""() => {
                Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
                document.dispatchEvent(new Event('visibilitychange'));
                Object.defineProperty(document, 'hidden', {configurable: true, get: () => false});
                document.dispatchEvent(new Event('visibilitychange'));
            }""")
        expect(
            page.get_by_role("heading", name="Finish your Emby Connect signup")
        ).to_be_visible()
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
        # An early return can still need signup. More tab switches never relink.
        for _ in range(3):
            page.evaluate(
                "window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true})); document.dispatchEvent(new Event('visibilitychange'))"
            )
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
        assert page.request.post(f"{url}{PATH}/resume").ok
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
        fake.result.update(IsNewUserInvitation=False, IsPending=False)
        popup.close()
    page.get_by_role("button", name="Finish setup", exact=True).click()
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
    db.session.expire_all()
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.id == account_id
    assert attempt.external_user_id == UID
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == (2 if new_connect_account else 1)
    assert User.query.count() == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_signup_popup_blocked_keeps_native_finish_fallback(page, connect_server):
    page.add_init_script("window.open = () => null")
    url, fake = optional_details(page, connect_server)
    page.get_by_role("button", name="Create Emby Connect account", exact=True).click()
    expect(
        page.get_by_role("heading", name="Finish your Connect signup")
    ).to_be_visible()
    signup = page.get_by_role("link", name="Open Emby signup", exact=True)
    expect(signup).to_have_attribute("href", "https://emby.media/community/register/")
    expect(signup).to_have_attribute("target", "_blank")
    page.reload()
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    page.get_by_role("button", name="Finish setup", exact=True).click()
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_signup_without_javascript_can_finish_in_same_browser(browser, connect_server):
    url, (inv, fake) = connect_server
    inv.emby_account_mode = "optional"
    db.session.commit()
    context = browser.new_context(java_script_enabled=False)
    try:
        page = context.new_page()
        page.goto(f"{url}{PATH}")
        page.request.post(f"{url}{PATH}", form=PAYLOAD)
        page.request.post(f"{url}{PATH}", form={"action": "choose"})
        page.goto(f"{url}{PATH}")
        page.get_by_label("Emby Connect email", exact=True).fill(
            PAYLOAD["connect_email"]
        )
        page.get_by_role(
            "button", name="Create Emby Connect account", exact=True
        ).click()
        expect(
            page.get_by_role("link", name="Open Emby signup", exact=True)
        ).to_be_visible()
        assert fake.count(f"/Users/{UID}/Connect/Link") == 0
        page.get_by_role("button", name="Finish setup", exact=True).click()
        expect(
            page.get_by_role("heading", name="Connect link verified")
        ).to_be_visible()
        assert fake.count("/Users/New") == 1
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    finally:
        context.close()


def test_failed_automatic_return_never_replays_without_user_action(
    page, connect_server
):
    page.add_init_script("window.open = () => null")
    url, fake = optional_details(page, connect_server)
    page.get_by_role("button", name="Create Emby Connect account", exact=True).click()
    expect(page.locator("[data-connect-return]")).to_be_visible()
    calls = []
    page.route(
        "**/resume",
        lambda route: (calls.append(route.request), route.fulfill(status=503)),
    )
    page.evaluate("""() => {
        Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
        document.dispatchEvent(new Event('visibilitychange'));
        Object.defineProperty(document, 'hidden', {configurable: true, get: () => false});
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    expect(page.locator("[data-return-message]")).to_contain_text(
        "could not finish automatically"
    )
    page.reload()
    page.evaluate(
        "window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true})); document.dispatchEvent(new Event('visibilitychange'))"
    )
    assert len(calls) == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    page.get_by_role("button", name="Finish setup", exact=True).click()
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()


def test_unverified_phone_keeps_signup_steps_and_no_tv_ready_claim(
    page, connect_server
):
    url, (_inv, fake) = connect_server
    fake.result = []  # An incomplete API response cannot verify a Connect link.
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    page.reload()
    expect(page.get_by_role("heading", name="Finish Connect setup")).to_be_visible()
    signup = page.get_by_role("link", name="Create Emby Connect account", exact=True)
    expect(signup).to_be_visible()
    expect(signup).to_have_attribute("href", "https://emby.media/community/register/")
    expect(page.get_by_text("Confirm your email", exact=True)).to_be_visible()
    expect(
        page.get_by_text("Return here and link your account", exact=True)
    ).to_be_visible()
    expect(page.get_by_role("heading", name="Connect link verified")).to_have_count(0)
    expect(
        page.get_by_role(
            "button", name="My Connect account is ready — link it", exact=True
        )
    ).to_be_visible()
    _screenshot(page, "connect-unverified-phone")
    expect(page.locator("[data-poll-countdown]")).to_contain_text("15 seconds")
    assert fake.count("/Users/New") == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_pending_automatic_completion_reads_existing_link(page, connect_server):
    page.set_viewport_size({"width": 390, "height": 844})
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    # Simulate a durable non-pending link acknowledgement whose read-back was
    # interrupted. A later exact-user GET can finish this, unlike pending links.
    db.session.expire_all()
    attempt = EmbyConnectOnboarding.query.one()
    attempt.link_is_pending = False
    attempt.link_is_new_user_invitation = False
    attempt.state = "unverified"
    db.session.commit()
    page.clock.install()
    page.reload()
    expect(page.locator("[data-poll-countdown]")).to_contain_text("15 seconds")
    _screenshot(page, "connect-automatic-countdown-phone")
    before = len(fake.calls)
    fake.pending = []
    page.clock.fast_forward(15_000)
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
    assert all(method == "GET" for method, _path, _kwargs in fake.calls[before:])
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_poll_countdown_pause_backoff_budget_and_resume(page, connect_server):
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    calls = []

    def status_reply(route):
        calls.append(route.request)
        route.fulfill(
            status=503,
            headers={"Retry-After": "60"},
            json={
                "state": "pending",
                "outcome": "error",
                "retry_after": 30,
                "checked_at": None,
            },
        )

    page.route("**/status", status_reply)
    page.clock.install()
    page.reload()
    page.clock.fast_forward(5_000)
    expect(page.locator("[data-poll-countdown]")).to_contain_text("10 seconds")
    page.evaluate("""() => {
        Object.defineProperty(document, 'hidden', {configurable: true, get: () => true});
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    page.clock.fast_forward(20_000)
    assert not calls
    expect(page.locator("[data-poll-message]")).to_contain_text("background")
    page.evaluate("""() => {
        Object.defineProperty(document, 'hidden', {configurable: true, get: () => false});
        document.dispatchEvent(new Event('visibilitychange'));
    }""")
    expect(page.locator("[data-poll-countdown]")).to_contain_text("15 seconds")
    page.clock.fast_forward(15_000)
    expect(page.locator("[data-poll-message]")).to_contain_text("could not be reached")
    expect(page.locator("[data-poll-countdown]")).to_contain_text("60 seconds")
    assert len(calls) == 1
    page.clock.fast_forward(59_000)
    assert len(calls) == 1
    page.clock.fast_forward(1_000)
    expect(page.locator("[data-poll-countdown]")).to_contain_text("60 seconds")
    assert len(calls) == 2
    page.evaluate("""() => {
        Object.defineProperty(navigator, 'onLine', {configurable: true, get: () => false});
        window.dispatchEvent(new Event('offline'));
    }""")
    expect(page.locator("[data-poll-message]")).to_contain_text("offline")
    page.clock.fast_forward(601_000)
    expect(page.get_by_role("button", name="Resume automatic checks")).to_be_visible()
    assert len(calls) == 2
    page.evaluate("""() => {
        Object.defineProperty(navigator, 'onLine', {configurable: true, get: () => true});
        window.dispatchEvent(new Event('online'));
    }""")
    page.get_by_role("button", name="Resume automatic checks").click()
    expect(page.locator("[data-poll-countdown]")).to_contain_text("15 seconds")
    page.clock.fast_forward(15_000)
    expect(page.locator("[data-poll-countdown]")).to_contain_text("120 seconds")
    assert len(calls) == 3
    assert all(request.method == "POST" for request in calls)
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


@pytest.mark.parametrize("status", [400, 403, 404])
def test_poll_stops_when_session_or_csrf_is_invalid(page, connect_server, status):
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    requests = []

    def invalid_session(route):
        requests.append(route.request)
        route.fulfill(status=status, content_type="text/html", body="Expired session")

    page.route("**/status", invalid_session)
    page.clock.install()
    page.reload()
    page.clock.fast_forward(15_000)
    expect(page.locator("[data-poll-message]")).to_contain_text(
        "refreshing" if status == 400 else "no longer available"
    )
    expect(page.locator("[data-poll-countdown]")).to_have_text("")
    page.clock.fast_forward(120_000)
    assert len(requests) == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_poll_does_not_overlap_and_manual_submission_cancels_request(
    page, connect_server
):
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    requests = []
    page.route("**/status", lambda route: requests.append(route))
    page.clock.install()
    page.reload()
    with page.expect_request("**/status"):
        page.clock.fast_forward(15_000)
    expect(page.locator("[data-poll-message]")).to_have_text(
        "Checking your link with Emby…"
    )
    page.clock.fast_forward(10_000)
    assert len(requests) == 1
    page.evaluate("""document.querySelector('[data-connect-manual-check]').addEventListener('submit',
        event => event.preventDefault(), {once: true})""")
    page.get_by_role("button", name="I've confirmed the email — check link").click(
        no_wait_after=True
    )
    requests[0].abort()
    page.clock.fast_forward(120_000)
    assert len(requests) == 1
    expect(page.locator("[data-poll-countdown]")).to_have_text("")
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


@pytest.mark.parametrize("outcome", ["verified", "expired", "wrong_account", "error"])
@pytest.mark.parametrize("optional_finish", [False, True], ids=["required", "optional"])
def test_pin_sign_in_confirms_exact_user_or_offers_safe_restart(
    page, connect_server, monkeypatch, outcome, optional_finish
):
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    page.set_viewport_size({"width": 390, "height": 844})
    pin_calls = []

    def central(method, path, **kwargs):
        pin_calls.append((method, path))
        if path == "/pin" and method == "POST":
            return {"Pin": "12345", "DeviceId": kwargs["data"]["deviceId"]}
        if path == "/pin" and method == "GET":
            return {"IsConfirmed": True, "IsExpired": outcome == "expired"}
        if path == "/pin/authenticate":
            if outcome == "error":
                raise RuntimeError("PRIVATE-UPSTREAM-RESPONSE")
            return {"AccessToken": "PRIVATE-CONNECT-TOKEN", "UserId": "connect-id"}
        if path == "/servers":
            return [{"SystemId": "family-server", "AccessKey": "PRIVATE-ACCESS-KEY"}]
        raise AssertionError(f"Unexpected Connect call: {method} {path}")

    def local(_client, path, _device, _token=None, **kwargs):
        pin_calls.append((kwargs.get("method", "GET"), path))
        if path == "/System/Info/Public":
            return {"Id": "family-server"}
        if path == "/Connect/Exchange":
            return {
                "AccessToken": "PRIVATE-LOCAL-TOKEN",
                "LocalUserId": "wrong-id" if outcome == "wrong_account" else UID,
            }
        if path == "/Users/Me":
            return {
                "Id": UID,
                "ConnectLinkType": "LinkedUser",
                "ConnectUserName": "connectfamily",
            }
        if path == "/Sessions/Logout":
            return None
        raise AssertionError(f"Unexpected local proof call: {path}")

    monkeypatch.setattr("app.services.emby_connect_pin._central", central)
    monkeypatch.setattr("app.services.emby_connect_pin._local", local)
    if optional_finish:
        optional_details(page, connect_server)
        page.clock.install()
        page.get_by_role("button", name="Finish setup", exact=True).click()
        expect(
            page.get_by_role("button", name="Verify with Emby Connect", exact=True)
        ).to_have_count(0)
    else:
        page.goto(f"{url}{PATH}")
        page.request.post(f"{url}{PATH}", form=PAYLOAD)
        page.reload()
        page.clock.install()
        page.get_by_role("button", name="Verify with Emby Connect", exact=True).click()
    expect(page.locator("[data-connect-pin-code]")).to_have_text("12345")
    expect(
        page.get_by_text(
            "If you haven’t already, accept Emby’s server-access confirmation email before entering this PIN.",
            exact=True,
        )
    ).to_be_visible()
    expect(page.locator("[data-connect-pin-start]")).to_be_hidden()
    pin_link = page.get_by_role("link", name="Open Emby PIN sign-in", exact=True)
    expect(pin_link).to_have_attribute("href", "https://emby.media/pin")
    expect(pin_link).to_have_attribute("target", "_blank")
    assert pin_calls == [("POST", "/pin")]
    assert "PRIVATE-" not in page.content()
    if outcome == "verified":
        _screenshot(page, "connect-pin-verification-phone")
    page.clock.fast_forward(15_000)
    if outcome == "verified":
        expect(
            page.get_by_role("heading", name="Connect link verified")
        ).to_be_visible()
        db.session.expire_all()
        assert EmbyConnectOnboarding.query.one().connect_verified_at is not None
        assert ("POST", "/Sessions/Logout") in pin_calls
    else:
        expected = {
            "expired": "PIN expired",
            "wrong_account": "could not access your invited server account",
            "error": "could not finish",
        }[outcome]
        expect(page.locator("[data-poll-message]")).to_contain_text(expected)
        expect(page.locator("[data-connect-pin]")).to_be_hidden()
        expect(
            page.get_by_role(
                "button",
                name="Finish setup" if optional_finish else "Verify with Emby Connect",
                exact=True,
            )
        ).to_be_visible()
        expect(page.get_by_role("heading", name="Connect link verified")).to_have_count(
            0
        )
        before = len(pin_calls)
        page.clock.fast_forward(60_000)
        assert len(pin_calls) == before
    db.session.expire_all()
    assert EmbyConnectOnboarding.query.one().connect_pin_secret is None
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert "PRIVATE-" not in page.content()
