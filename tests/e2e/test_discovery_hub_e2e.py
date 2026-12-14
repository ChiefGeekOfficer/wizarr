"""Cross-mailbox Hub flow through the real Seerr client, with no external calls."""

import re
from types import SimpleNamespace

import pytest
from playwright.sync_api import expect

from app.models import User
from app.services import portal_auth, seerr, title_links
from tests.e2e.test_auth_flows_csrf_e2e import guarded_url  # noqa: F401
from tests.e2e.test_portal_e2e import capture, portal_inbox  # noqa: F401
from tests.test_seerr import BASE, KEY, remote  # noqa: F401


@pytest.mark.parametrize("width", [390, 1440])
def test_shared_discovery(page, guarded_url, portal_inbox, session, monkeypatch, width):  # noqa: F811
    primary, alternate = User.query.order_by(User.id).all()
    primary.server.external_url = "https://emby.example.org"
    alternate.server.external_url = "https://jellyfin.example.org"
    alternate.email = "second@example.org"
    portal_auth.grant_portal([alternate], True)
    session.flush()
    portal_auth.share_sign_in([primary, alternate], primary)
    session.commit()
    created, requests = [], []
    title = {
        "id": 123,
        "mediaType": "movie",
        "title": "The Last Observatory",
        "releaseDate": "2026-10-03",
        "voteAverage": 8.1,
        "overview": "Two astronomers race to record the last signal from a distant star.",
    }
    profile = {
        "id": 42,
        "userType": 2,
        "email": primary.email,
        "permissions": 32,
        "createdAt": "2025-01-01",
    }

    resets = []

    def respond(method, url, *, headers, json, params, **kwargs):
        assert headers["X-Api-Key"] == "secret-key"
        uid = headers.get("X-API-User")
        path = url.split("/api/v1")[1]

        def ok(body):
            return SimpleNamespace(status_code=200, json=lambda: body)

        if path == "/auth/me":
            assert uid in (None, "42")
            return ok(profile if uid else {"id": 1})
        if path == "/settings/main":
            return ok({"defaultPermissions": 32})
        if path == "/user":
            if method == "POST":
                created.append(json["email"])
                return ok(profile)
            return ok({"results": []})
        if path == "/user/42/settings/password":
            assert method == "POST" and uid is None
            resets.append(json)
            return SimpleNamespace(status_code=204)
        assert uid == "42"
        if path == "/settings/public":
            return ok({"localLogin": True})
        if path == "/user/42/quota":
            return ok(
                {
                    key: {"remaining": 4, "limit": 5, "days": 7, "restricted": False}
                    for key in ("movie", "tv")
                }
            )
        if path == "/discover/trending":
            return ok(
                {
                    "results": [
                        title,
                        {
                            "id": 234,
                            "name": "Night Sky",
                            "mediaType": "tv",
                            "mediaInfo": {"status": 4},
                        },
                        {
                            "id": 235,
                            "title": "Harbor Lights",
                            "mediaType": "movie",
                            "mediaInfo": {"status": 5},
                        },
                        {
                            "id": 236,
                            "name": "Out of Orbit",
                            "mediaType": "tv",
                            "mediaInfo": {"status": 3},
                        },
                        {
                            "id": 237,
                            "title": "Slow Signal",
                            "mediaType": "movie",
                            "mediaInfo": {"status": 2},
                        },
                    ],
                    "totalPages": 1,
                }
            )
        if path == "/tv/234":
            return ok(
                {
                    "id": 234,
                    "name": "Night Sky",
                    "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
                    "mediaInfo": {
                        "status": 4,
                        "seasons": [{"seasonNumber": 1, "status": 5}],
                    },
                }
            )
        if path == "/search":
            assert params["query"] == "Observatory"
            return ok({"results": [title], "totalPages": 1})
        if path == "/movie/123":
            return ok(title)
        assert path == "/request"
        if method == "POST":
            requests.append(json)
            return ok({"id": 99})
        assert params["requestedBy"] == 42
        return ok(
            {
                "results": [
                    {
                        "type": "movie",
                        "status": 2,
                        "requestedBy": {"id": 42},
                        "media": {"tmdbId": 123, "status": 3},
                    }
                ],
                "pageInfo": {"pages": 1},
            }
        )

    monkeypatch.setattr(seerr.outbound, "request", respond)
    seerr.save(
        "http://seerr:5055",
        "secret-key",
        active=True,
        auto=True,
        public_url="https://requests.example.org",
        passwords=True,
    )
    page.set_default_timeout(5000)
    page.set_viewport_size({"width": width, "height": 900})

    def sign_in(email):
        page.goto(f"{guarded_url}/account")
        page.get_by_label("Email address").fill(email)
        page.get_by_role("button", name="Send sign-in code").click()
        expect(page.get_by_label("6-digit code")).to_be_visible()
        page.get_by_label("6-digit code").fill(
            re.search(r"\b[0-9]{6}\b", portal_inbox[-1])[0]
        )
        page.get_by_role("button", name="Sign in", exact=True).click()
        expect(page.locator(".hub-service")).to_have_count(2)

    sign_in(alternate.email)
    expect(page.get_by_role("link", name="Open Seerr")).to_have_attribute(
        "href", "https://requests.example.org"
    )
    page.get_by_role("link", name="Seerr sign-in & password").click()
    page.locator('form[action$="/discover/activate"] button').click()
    expect(page.get_by_text(primary.email, exact=True)).to_be_visible()
    capture(page, f"seerr-login-{width}.png")
    page.get_by_label("New Seerr password", exact=True).fill(
        "test-only-random-password"
    )
    page.get_by_label("Confirm new password", exact=True).fill(
        "test-only-random-password"
    )
    page.get_by_role("button", name="Save Seerr password").click()
    expect(page.get_by_text("Seerr password saved.", exact=False)).to_be_visible()
    assert resets == [{"newPassword": "test-only-random-password"}]
    page.get_by_role("link", name="Browse in the Hub").click()
    expect(page.locator(".dc-grid a")).to_have_count(5)
    capture(page, f"discover-{width}.png")
    page.locator('a[href$="/discover/tv/234"]').click()
    expect(page.get_by_label("Season 1", exact=False)).to_be_disabled()
    page.get_by_label("Season 2").check()
    capture(page, f"discover-seasons-{width}.png")
    page.get_by_role("link", name="Discover", exact=True).click()
    page.get_by_role("searchbox").fill("Observatory")
    page.get_by_role("button", name="Search").click()
    expect(page.locator(".dc-grid a")).to_have_count(1)
    page.locator('a[href$="/discover/movie/123"]').first.click()
    capture(page, f"discovery-movie-{width}.png")
    page.get_by_role("button", name="Request movie").click()
    expect(page.get_by_text("The Last Observatory", exact=True).first).to_be_visible()
    assert requests == [{"mediaId": 123, "mediaType": "movie", "is4k": False}]
    page.get_by_role("button", name="Sign out").click()
    sign_in(primary.email)
    page.get_by_role("link", name="My requests", exact=True).click()
    expect(page.get_by_text("The Last Observatory", exact=True).first).to_be_visible()
    capture(page, f"discovery-history-{width}.png")

    title["mediaInfo"] = {"status": 7, "status4k": 5}
    monkeypatch.setattr(
        title_links,
        "resolve",
        lambda choice, item: guarded_url + "/account#" + choice["platform"],
    )
    detail = guarded_url + "/account/discover/movie/123"
    page.goto(detail)
    expect(page.get_by_text("Available in 4K")).to_be_visible()
    expect(page.get_by_text("Request movie")).to_have_count(0)
    page.locator(".dc-play summary").click()
    expect(page.get_by_role("button", name="Play on Jellyfin")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    capture(page, f"play-choices-{width}.png")
    page.get_by_role("button", name="Play on Jellyfin").click()
    page.wait_for_url(guarded_url + "/account#jellyfin")
    page.get_by_role("button", name="Sign out").click()
    sign_in(alternate.email)
    page.goto(detail)
    expect(page.locator(".dc-play > button")).to_contain_text("Jellyfin")
    assert created == [primary.email]
    assert "secret-key" not in page.content()


@pytest.mark.parametrize("width", [390, 1440])
def test_link_existing_member(page, guarded_url, portal_inbox, remote, width):  # noqa: F811
    """An existing Seerr member keeps their original request identity."""
    remote.users = [remote.profile]
    remote.profile.update(email="jane@example.org", username="Jane")
    page.set_default_timeout(5000)
    page.set_viewport_size({"width": width, "height": 900})
    page.goto(f"{guarded_url}/login")
    page.fill("#username", "testadmin")
    page.fill("#password", "TestPass123")
    page.click("#password-login")
    page.wait_for_url(lambda url: "/login" not in url)
    page.goto(f"{guarded_url}/settings/")
    page.get_by_role("link", name="Seerr requests").click()
    page.get_by_label("Seerr base URL").fill(BASE)
    page.get_by_label("Public Seerr URL").fill("https://requests.example.org")
    page.locator('input[name="passwords"]').check()
    page.locator('input[name="key"]').fill(KEY)
    page.locator('input[name="enabled"]').check()
    page.get_by_role("button", name="Save settings").click()
    expect(page.get_by_label("Public Seerr URL")).to_have_value(
        "https://requests.example.org"
    )
    expect(page.locator('input[name="passwords"]')).to_be_checked()
    page.get_by_role("button", name="Portal members").click()
    page.get_by_label("Find a member").fill("jane")
    page.get_by_role("button", name="Find in Seerr").click()
    expect(page.locator("[data-member] [data-review]")).to_be_focused()
    expect(page.locator("[data-review]")).to_be_in_viewport()
    expect(page.get_by_label("Find a member")).to_have_value("jane")
    expect(page.get_by_text("Jane · #4", exact=False)).to_be_visible()
    capture(page, f"inline-match-{width}.png", full_page=False)
    capture(page, f"link-seerr-{width}.png")
    page.locator('input[name="confirmed"]').check()
    page.get_by_role("button", name="Link account").click()
    expect(page.get_by_role("button", name="Remove link")).to_be_visible()
    expect(page.get_by_label("Find a member")).to_have_value("jane")
    expect(page.locator("[data-member] [class*=ps-green]")).to_be_in_viewport()
    assert not any(call[0] == "POST" for call in remote.calls)
    assert KEY not in page.content()
    assert seerr.SeerrLink.query.one().remote_id == 4
