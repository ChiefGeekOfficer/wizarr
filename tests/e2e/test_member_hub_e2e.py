"""A three-service household can revisit guides with no invitation context."""

import json
import re

import pytest
from playwright.sync_api import expect

from app.models import Connection, Settings, User, WizardStep
from app.services import hub, playback_sync, portal_auth
from tests.e2e.test_auth_flows_csrf_e2e import guarded_url  # noqa: F401
from tests.e2e.test_portal_e2e import capture, portal_inbox  # noqa: F401
from tests.test_portal_auth import _user


@pytest.mark.parametrize("width", [390, 1440])
def test_hub(page, guarded_url, portal_inbox, session, width):  # noqa: F811
    users = User.query.order_by(User.id).all()
    for user in users:
        platform = user.server.server_type
        user.server.external_url = f"https://{platform}.example.org"
        user.server.connections.append(
            Connection(
                name="Seerr",
                connection_type="overseerr",
                url="https://requests.example.org",
            )
        )
    plex = _user("plex")
    plex.username = "Jane"
    plex.server.name = "Plex"
    plex.email = users[0].email
    plex.identity = users[0].identity
    plex.identity_link_source = "manual"
    plex.set_accessible_libraries(["Movies", "TV", "Documentaries"])
    session.add(plex)
    session.add(
        Settings(
            key=hub.KEY,
            value=json.dumps(
                {
                    "name": "Terawhat Hub",
                    "resources": [
                        {"name": "Service status", "url": "https://status.example.org"}
                    ],
                }
            ),
        )
    )
    session.add(
        WizardStep(
            server_type="emby",
            position=1,
            title="TV setup",
            visibility="portal",
            markdown="Open the **Emby** app on your TV.",
        )
    )
    session.flush()
    portal_auth.grant_portal([plex], True)
    session.commit()
    group = playback_sync.create_group([*users, plex])
    group.status = "idle"
    group.approved = group.enabled = True
    session.commit()
    page.set_viewport_size({"width": width, "height": 930})
    page.goto(f"{guarded_url}/account")
    page.get_by_label("Email address").fill("jane@example.org")
    page.get_by_role("button", name="Send sign-in code").click()
    expect(page.get_by_label("6-digit code")).to_be_visible()
    page.get_by_label("6-digit code").fill(
        re.search(r"\b[0-9]{6}\b", portal_inbox[0])[0]
    )
    page.get_by_role("button", name="Sign in", exact=True).click()
    expect(page.locator(".hub-service")).to_have_count(3)
    expect(page.get_by_role("link", name="Seerr")).to_have_count(1)
    expect(page.get_by_role("link", name="Service status")).to_have_attribute(
        "href", "https://status.example.org"
    )
    expect(page.locator("#watch-history")).to_contain_text("Plex")
    expect(page.get_by_role("link", name="Reset Plex password")).to_have_attribute(
        "href", "https://app.plex.tv/auth#?resetPassword"
    )
    expect(page.locator(".hub-password")).to_have_count(2)
    for primary, other in (users, users[::-1]):
        dialog = page.locator(f"#password-dialog-{primary.id}")
        targets = dialog.locator("input[name=account_ids]")
        expect(targets).to_have_count(2)
        expect(targets.first).to_have_value(str(primary.id))
        expect(targets.last).to_have_value(str(other.id))
        expect(targets.last).not_to_be_checked()
    capture(page, f"hub-{width}.png")
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    page.get_by_role("button", name="Copy address").first.click()
    expect(page.get_by_text("Copied", exact=True)).to_be_visible()
    assert page.evaluate("navigator.clipboard.readText()") == "https://emby.example.org"
    page.get_by_role("link", name="Setup guide").first.click()
    expect(page.get_by_role("heading", name="TV setup")).to_be_visible()
    capture(page, f"guide-{width}.png")
    page.get_by_role("link", name="My services").click()
    page.get_by_role("button", name="Toggle color theme").click()
    expect(page.locator("html")).to_have_class("dark")
    capture(page, f"hub-dark-{width}.png")
