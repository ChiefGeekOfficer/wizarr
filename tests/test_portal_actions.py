import time
from urllib.parse import parse_qs, urlsplit

import pytest

from app.models import ActivitySession, MediaServer, Settings, User
from app.services import portal_auth as auth
from app.services.portal_extras import portal_extras


@pytest.fixture
def account(session, monkeypatch):
    server = MediaServer(
        name="Home", server_type="jellyfin", url="http://home", api_key="key"
    )
    user = User(
        server=server,
        username="member",
        token="media",
        remote_user_id="media",
        email="member@example.com",
        code="existing",
    )
    session.add(user)
    session.commit()
    monkeypatch.setattr(auth, "portal_available", lambda: True)
    yield user
    session.rollback()
    auth.PortalGrant.query.delete()
    auth.PortalToken.query.delete()
    session.commit()


def _login(client, user):
    with client.session_transaction() as state:
        state["portal"] = {
            "email": user.email,
            "binding": auth.account_binding([user]),
            "expires": time.time() + 600,
        }


def test_grant_and_revocation(admin_client, account, app):
    path = f"/user/{account.id}/portal"
    browser = app.test_client()
    assert b"Enable portal access" in admin_client.get(path).data
    assert (
        admin_client.post(
            path, data={"action": "enable", "binding": "stale"}
        ).status_code
        == 409
    )
    binding = auth.user_binding(account)

    def submit(client, action):
        return client.post(path, data={"action": action, "binding": binding})

    assert b"Revoke portal access" in submit(admin_client, "enable").data
    _login(browser, account)
    assert submit(browser, "revoke").status_code in (302, 401, 403)
    assert auth.portal_granted(account)
    assert submit(admin_client, "revoke").status_code == 200
    assert not auth.portal_granted(account)
    assert browser.post("/account/password").status_code == 403


def test_removed_requests_stay_unavailable_after_upgrade(
    admin_client, account, app, session
):
    # An old enabled setting must not reintroduce the forms or handlers.
    session.add(Settings(key="portal_requests_enabled", value="true"))
    auth.grant_portal([account], True)
    session.commit()
    browser = app.test_client()
    _login(browser, account)
    home = browser.get("/account")
    assert home.status_code == 200 and b"Recent devices" in home.data
    assert b"Request access" not in home.data and b"Send request" not in home.data
    assert browser.post("/account/request").status_code == 404
    assert admin_client.post(f"/users/requests/{account.id}").status_code == 404
    for path in ("/home", "/users", "/settings/general"):
        view = admin_client.get(path, headers={"HX-Request": "true"})
        assert view.status_code == 200
        assert (
            b"portal-requests" not in view.data and b"Review requests" not in view.data
        )
        assert b"portal_requests_enabled" not in view.data


def test_email_requires_confirmation_and_rotates_grant(
    client, account, session, monkeypatch
):
    sent = []
    monkeypatch.setattr(auth, "send_link", lambda email, path, *args: sent.append(path))
    auth.grant_portal([account], True)
    session.commit()
    old = auth.account_binding([account])
    _login(client, account)
    assert (
        client.post("/account/email", data={"email": "new@example.com"}).status_code
        == 303
    )
    token = parse_qs(urlsplit(sent[0]).query)["token"][0]
    assert b"new@example.com" in client.get(sent[0]).data
    assert account.email == "member@example.com"
    assert (
        client.post("/account/email-confirm", data={"token": token}).status_code == 303
    )
    assert account.email == "new@example.com" and auth.portal_granted(account)
    assert old != auth.account_binding([account])
    assert not auth.approved_accounts("member@example.com")
    assert client.post("/account/password").status_code == 403


def test_devices_require_server_and_exact_remote_id(account, session):
    for remote in ("media", "different"):
        session.add(
            ActivitySession(
                server_id=account.server_id,
                session_id=remote,
                user_name=account.username,
                user_id=remote,
                wizarr_user_id=account.id,
                device_name=remote,
                media_title="Film",
                media_type="Movie",
            )
        )
    session.commit()
    assert [d.device_name for d in portal_extras([account])["devices"]] == ["media"]
