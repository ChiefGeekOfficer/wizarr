"""Exercise enrollment in separate member and administrator sessions with CSRF."""

import re

import pytest
from playwright.sync_api import expect

from app.models import Library, MediaServer
from tests.e2e.test_auth_flows_csrf_e2e import _submit_login, guarded_url  # noqa: F401
from tests.e2e.test_portal_e2e import capture, portal_inbox  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401


@pytest.mark.parametrize("width,approve", [(390, False), (1440, True)])
def test_member_enrollment(
    page,
    browser,
    session,
    guarded_url,  # noqa: F811
    portal_inbox,  # noqa: F811
    width,
    approve,
):
    server = MediaServer(
        name="Family Plex",
        server_type="plex",
        verified=True,
        url="https://plex.invalid",
        api_key="private-api-key",
    )
    session.add(Library(server=server, name="Movies", external_id="123"))
    session.commit()
    sid = server.id
    page.set_viewport_size({"width": width, "height": 960})
    page.goto(f"{guarded_url}/account")
    page.get_by_label("Email address").fill("jane@example.org")
    page.get_by_role("button", name="Send sign-in code").click()
    expect(page.get_by_role("heading", name="Check your inbox")).to_be_visible()
    link = re.search(r"/account/confirm\?token=[\w-]+", portal_inbox[0])
    assert link
    page.goto(guarded_url + link.group())
    page.get_by_role("button", name="Sign in to my account").click()
    expect(page.get_by_role("heading", name="My account")).to_be_visible()
    expect(page.locator("#more-services")).to_have_count(0)
    admin = browser.new_page(viewport={"width": width, "height": 960})
    try:
        _submit_login(admin, guarded_url)
        admin.goto(f"{guarded_url}/admin/enrollment")
        admin.locator("[name=recipients]").fill("admin@example.org")
        admin.locator(f"[name=mode_{sid}]").select_option("request")
        admin.locator(f"[name=libraries_{sid}]").check()
        admin.locator(f"[name=duration_{sid}]").fill("30")
        admin.get_by_role("button", name="Save settings").click()
        notice = admin.locator(".settings-feedback")
        expect(notice).to_contain_text("Enrollment settings saved.")
        expect(notice).to_be_in_viewport()
        capture(admin, f"save-notice-{width}.png", full_page=False)
        notice.get_by_role("button", name="Dismiss").click()
        expect(notice).to_have_count(0)
        capture(admin, f"enrollment-settings-{width}.png")
        page.reload()
        expect(page.locator("#more-services article")).to_have_count(1)
        capture(page, f"services-{width}.png")
        page.get_by_role("button", name="Request access").click()
        expect(page.get_by_text("Pending approval", exact=True)).to_be_visible()
        admin.goto(f"{guarded_url}/admin/inbox")
        capture(admin, f"inbox-{width}.png")
        admin.get_by_role("link", name="Review", exact=True).click()
        capture(admin, f"decision-{width}.png")
        admin.get_by_role(
            "button", name="Approve request" if approve else "Decline request"
        ).click()
        page.reload()
        expect(
            page.get_by_role(
                "button", name="Continue setup" if approve else "Request access"
            )
        ).to_be_visible()
        if approve:
            page.route("https://**/*", lambda route: route.abort())
            page.get_by_role("button", name="Continue setup").click()
            expect(page).to_have_url(re.compile(r"/j/[^/]+$"))
            expect(page.locator("body")).to_contain_text("Plex")
        else:
            expect(
                page.get_by_text("Your last request was declined.", exact=False)
            ).to_be_visible()
        assert "private-" not in page.content()
    finally:
        admin.close()
