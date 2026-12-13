"""Settings state and server discovery with no remote traffic."""

import pytest
from playwright.sync_api import expect

from app.services import hub_discovery
from tests.e2e.test_auth_flows_csrf_e2e import _submit_login, guarded_url  # noqa: F401
from tests.e2e.test_portal_e2e import capture
from tests.test_portal_auth import _user
from tests.test_seerr import BASE, KEY, remote  # noqa: F401


@pytest.mark.parametrize("width", [390, 1440])
def test_hub_settings_navigation(
    page,
    guarded_url,  # noqa: F811
    session,
    admin_user,
    monkeypatch,
    width,
):
    user = _user("emby")
    user.server.external_url = "https://old.example.org"
    session.add(user)
    session.commit()
    detected = "https://new.example.org"
    monkeypatch.setattr(hub_discovery, "discover", lambda server: detected)
    page.set_default_timeout(6000)
    page.set_viewport_size({"width": width, "height": 950})
    _submit_login(page, guarded_url)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("link", name="Member Hub").click()
    expect(page.locator("[data-result]")).to_contain_text(detected)
    expect(page.locator("[data-preview]")).to_have_text("https://old.example.org")
    capture(page, f"hub-address-{width}.png")
    page.locator("[data-apply]").click()
    expect(page.locator("[data-preview]")).to_have_text(detected)
    page.get_by_text("Save Hub settings", exact=True).click()
    expect(page.get_by_text("Hub settings saved.")).to_be_visible()
    page.reload()
    override = page.get_by_label("Hub address override")
    expect(override).to_have_value(detected)
    detected = "https://another.example.org"
    override.fill("https://manual.example.org")
    page.locator("[data-refresh]").click()
    expect(page.locator("[data-result]")).to_contain_text(detected)
    expect(override).to_have_value("https://manual.example.org")
    page.once("dialog", lambda dialog: dialog.dismiss())
    page.get_by_text("Cancel", exact=True).click()
    expect(override).to_be_visible()
    page.once("dialog", lambda dialog: dialog.accept())
    page.get_by_text("Cancel", exact=True).click()
    expect(page.locator('[data-section="general"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    page.get_by_role("link", name="Seerr requests").click()
    expect(page.locator('[data-panel="seerr"]')).to_be_visible()
    page.get_by_text("Cancel", exact=True).click()
    expect(page.locator('[data-section="general"]')).to_have_attribute(
        "aria-pressed", "true"
    )
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_seerr_retry_keeps_draft(page, guarded_url, admin_user, remote):  # noqa: F811
    _submit_login(page, guarded_url)
    page.get_by_role("button", name="Settings", exact=True).click()
    page.get_by_role("link", name="Seerr requests").click()
    page.get_by_label("Seerr base URL").fill(BASE)
    public = "https://request.example.org"
    page.get_by_label("Public Seerr URL").fill(public)
    key = page.locator('input[name="key"]')
    key.fill(KEY)
    for name in ("enabled", "auto", "passwords"):
        page.locator(f'input[name="{name}"]').check()
    remote.defaults = 16 | 8 | 32
    save = page.get_by_role("button", name="Save settings")
    save.click()
    warning = page.locator("[data-save-error]")
    expect(warning).to_contain_text("Manage Users, Manage Requests")
    expect(warning).to_be_focused()
    expect(key).to_have_value(KEY)
    expect(page.get_by_label("Seerr base URL")).to_have_value(BASE)
    expect(page.get_by_label("Public Seerr URL")).to_have_value(public)
    for name in ("enabled", "auto", "passwords"):
        expect(page.locator(f'input[name="{name}"]')).to_be_checked()
    capture(page, "seerr-permissions.png")
    remote.defaults = None
    save.click()
    expect(warning).to_contain_text("couldn’t verify")
    expect(key).to_have_value(KEY)
    page.locator('input[name="auto"]').uncheck()
    save.click()
    expect(page.get_by_text("Seerr settings saved.")).to_be_visible()
    expect(key).to_have_value("")
    assert KEY not in page.content()
