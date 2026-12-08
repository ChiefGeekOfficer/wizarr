"""Mobile UI against the real Flask app with all Emby HTTP calls mocked."""

import os
import threading
from pathlib import Path

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from app.extensions import db
from app.models import Invitation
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
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
    _screenshot(page, "emby-connect-verified-mobile")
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


def test_pending_check_is_manual_and_shows_busy_feedback(page, connect_server):
    url, (_inv, fake) = connect_server
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    page.reload()
    expect(
        page.get_by_text("This page does not check automatically.", exact=False)
    ).to_be_visible()
    before = len(fake.calls)
    page.clock.install()
    page.clock.fast_forward(120_000)
    assert len(fake.calls) == before  # Waiting does not call Emby or resend mail.

    # Pause navigation after the app's submit handler so its feedback is visible.
    page.evaluate("""document.querySelector('form').addEventListener('submit',
        event => event.preventDefault(), {once: true})""")
    button = page.get_by_role("button", name="I've confirmed the email — check link")
    button.click(no_wait_after=True)
    # Inspect the feedback before allowing the real document submission.
    assert page.evaluate("document.querySelector('button[type=submit]').disabled")
    assert (
        page.evaluate("document.querySelector('button[type=submit]').textContent")
        == "Checking your link…"
    )
    assert (
        page.evaluate("document.querySelector('[data-submit-status]').hidden") is False
    )
    assert (
        page.evaluate(
            "document.querySelector('[data-connect-submit]').getAttribute('aria-busy')"
        )
        == "true"
    )
    fake.pending = []
    page.evaluate("document.querySelector('form').submit()")
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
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
        page.get_by_role("checkbox").check()
        _screenshot(page, "emby-optional-email-mobile")
        page.get_by_role("button", name="Link my Emby Connect account").click()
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


@pytest.mark.parametrize("new_connect_account", [False, True], ids=["existing", "new"])
def test_optional_signup_is_separate_and_link_reuses_local_account(
    page, connect_server, new_connect_account
):
    from app.models import EmbyConnectOnboarding, User

    url, (inv, fake) = connect_server
    inv.emby_account_mode = "optional"
    db.session.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}{PATH}")
    page.request.post(f"{url}{PATH}", form=PAYLOAD)
    page.reload()
    expect(page.get_by_role("button", name="Yes, set up Emby Connect")).to_be_visible()
    _screenshot(page, "connect-choice-phone")
    page.get_by_role("button", name="Yes, set up Emby Connect").click()
    expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
        PAYLOAD["email"]
    )
    account_id = EmbyConnectOnboarding.query.one().id
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert User.query.count() == 1

    signup = page.get_by_role("link", name="Create Emby Connect account", exact=True)
    expect(signup).to_have_attribute("href", "https://emby.media/community/register/")
    expect(signup).to_have_attribute("target", "_blank")
    expect(page.get_by_text("Confirm your email", exact=True)).to_be_visible()
    expect(
        page.get_by_text("Return here and link your account", exact=True)
    ).to_be_visible()
    confirm = page.get_by_role(
        "checkbox",
        name="I have an Emby Connect account and have confirmed its email.",
        exact=True,
    )
    expect(confirm).not_to_be_checked()
    link = page.get_by_role("button", name="Link my Emby Connect account", exact=True)
    page.get_by_label("Emby Connect email", exact=True).fill(PAYLOAD["connect_email"])
    before = len(fake.calls)
    link.click()
    # Browser validation and server validation both reject missing confirmation.
    expect(confirm).not_to_be_checked()
    assert len(fake.calls) == before
    response = page.request.post(
        f"{url}{PATH}",
        form={"action": "link", "connect_email": PAYLOAD["connect_email"]},
    )
    assert response.status == 200
    assert len(fake.calls) == before

    # Keep the separate account provider fully local; following signup must not
    # provision another local user or link an unconfirmed Connect account.
    page.context.route(
        "https://emby.media/community/register/",
        lambda route: route.fulfill(
            content_type="text/html", body="<h1>Separate Emby signup</h1>"
        ),
    )
    signup.scroll_into_view_if_needed()
    with page.expect_popup() as popup_info:
        signup.click()
    popup = popup_info.value
    expect(popup.get_by_role("heading", name="Separate Emby signup")).to_be_visible()
    assert popup.url == "https://emby.media/community/register/"
    assert page.url == f"{url}{PATH}"
    assert len(fake.calls) == before
    popup.close()
    _screenshot(page, "connect-signup-steps-phone")

    confirm.check()
    link.scroll_into_view_if_needed()
    assert link.evaluate("""button => {
        const rect = button.getBoundingClientRect();
        return rect.top >= 0 && rect.bottom <= window.innerHeight &&
            button.contains(document.elementFromPoint(rect.x + rect.width / 2, rect.bottom - 4));
    }""")
    if new_connect_account:
        fake.result.update(IsNewUserInvitation=True, IsPending=True)
    link.click()
    if new_connect_account:
        expect(
            page.get_by_role("heading", name="Finish your Emby Connect signup")
        ).to_be_visible()
        expect(signup).to_be_visible()
        _screenshot(page, "connect-signup-needed-phone")
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
        fake.result.update(IsNewUserInvitation=False, IsPending=False)
        page.get_by_role(
            "button", name="My Connect account is ready — link it", exact=True
        ).click()
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
    _screenshot(page, "connect-verified-phone")
    db.session.expire_all()
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.id == account_id
    assert attempt.external_user_id == UID
    assert attempt.state == "complete"
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == (2 if new_connect_account else 1)
    assert User.query.count() == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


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
    before = len(fake.calls)
    page.clock.install()
    page.clock.fast_forward(120_000)
    assert len(fake.calls) == before
    assert fake.count("/Users/New") == 1
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
