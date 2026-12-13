import pytest
from playwright.sync_api import expect

from app.services import announcements
from tests.e2e.test_invitation_email_e2e import capture
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.e2e.test_user_server_invites_e2e import no_external_services  # noqa: F401
from tests.test_invitation_email import CONFIG, FakeSMTP
from tests.test_portal_auth import _user


@pytest.mark.parametrize("width", [390, 1440])
def test_review_notice(invite_admin, app, session, width):  # noqa: F811
    page = invite_admin
    page.set_default_timeout(5000)
    announcements.mail.save_settings(CONFIG)
    session.add_all([_user(), _user("emby")])
    session.commit()
    page.set_viewport_size({"width": width, "height": 920})
    page.get_by_role("link", name="Announcements", exact=True).click()
    page.get_by_text("Use maintenance template").click()
    page.get_by_role("textbox", name="Message", exact=True).fill(
        "This Saturday at 10 PM Eastern, streaming will be unavailable for about 30 minutes.\n\nThanks for your patience!"
    )
    page.get_by_label("Account portal").select_option("1")
    capture(page, f"compose-{width}.png")
    page.get_by_role("button", name="Review announcement").click()
    expect(page.get_by_text("1 email address")).to_be_visible()
    assert not FakeSMTP.messages
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture(page, f"preview-{width}.png")
    page.get_by_role("button", name="Send to 1").click()
    expect(page.get_by_text("Cancel queued emails")).to_be_visible()
    announcements.dispatch(app)
    page.get_by_text("Refresh", exact=True).click()
    expect(page.get_by_text("Accepted", exact=True)).to_be_visible()
    assert len(FakeSMTP.messages) == 1
