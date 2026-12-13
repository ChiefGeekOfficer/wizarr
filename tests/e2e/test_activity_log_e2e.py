"""Dashboard access to the searchable, private log."""

import pytest
from playwright.sync_api import expect

from app.services import audit
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401
from tests.test_portal_auth import _user


@pytest.mark.parametrize("width", [390, 1440])
def test_filter_activity(invite_admin, session, width):  # noqa: F811
    page = invite_admin
    user = _user()
    session.add(user)
    session.commit()
    audit.portal("Magic link sign-in", [user])
    audit.portal(
        "Code sign-in", [user], outcome="Failed", reason="Invalid or expired code"
    )
    page.set_viewport_size({"width": width, "height": 860})
    page.get_by_role("link", name="Activity log").click()
    expect(page.locator(".audit li")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.get_by_label("Result").select_option("Failed")
    page.get_by_role("button", name="Filter").click()
    expect(page.locator(".audit li")).to_have_count(1)
    expect(page.get_by_text("Invalid or expired code")).to_be_visible()
    page.locator("summary").click()
    page.get_by_label("Keep events for").select_option("30")
    page.get_by_role("button", name="Save retention").click()
    expect(page.locator("summary")).to_contain_text("30 days")
