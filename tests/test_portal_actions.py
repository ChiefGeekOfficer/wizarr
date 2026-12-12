import time
from urllib.parse import parse_qs, urlsplit

import pytest

from app.models import ActivitySession, MediaServer, Settings, User
from app.services import portal_auth as auth
from app.services.portal_extras import PortalRequest, portal_extras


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
    PortalRequest.query.delete()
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
    assert browser.post("/account/request").status_code == 403


def test_request_review_and_isolation(admin_client, account, app, session):
    browser = app.test_client()
    session.add(Settings(key="portal_requests_enabled", value="true"))
    auth.grant_portal([account], True)
    session.commit()
    _login(browser, account)
    data = {"user_id": account.id, "kind": "extension", "details": "Another month"}
    path = "/account/request"
    assert (
        browser.post(path, data=dict(data, user_id=account.id + 1)).status_code == 403
    )
    assert browser.post(path, data=data).status_code == 303
    assert browser.post(path, data=dict(data, details="Duplicate")).status_code == 303
    item = PortalRequest.query.one()
    assert item.details == "Another month"
    assert (
        b"Another month"
        in admin_client.get("/users", headers={"HX-Request": "true"}).data
    )
    review = f"/users/requests/{account.id}"
    choice = {"reference": item.reference, "status": "completed"}
    assert browser.post(review, data=choice).status_code in (302, 401, 403)
    assert admin_client.post(review, data=choice).status_code == 200
    assert item.status == "completed" and account.expires is None
    assert browser.post(path, data=data).status_code == 303
    assert admin_client.post(review, data=choice).status_code == 409


def test_requests_are_opt_in_and_preserved_when_disabled(
    admin_client, account, app, session
):
    browser = app.test_client()
    auth.grant_portal([account], True)
    session.commit()
    _login(browser, account)
    path = "/account/request"
    request = {"user_id": account.id, "kind": "server", "details": "Family server"}
    assert b"Request access" not in browser.get("/account").data
    assert browser.post(path, data=request).status_code == 403
    assert PortalRequest.query.count() == 0
    headers = {"HX-Request": "true"}
    form = {"server_name": "Wizarr", "expiry_action": "disable"}

    def configure(enabled):
        data = form.copy()
        if enabled:
            data["portal_requests_enabled"] = "y"
        response = admin_client.post("/settings/general", headers=headers, data=data)
        assert response.status_code == 200
        assert b"Allow portal access requests" in response.data

    configure(True)
    assert b"Send request" in browser.get("/account").data
    assert browser.post(path, data=request).status_code == 303
    configure(False)
    assert browser.post(path, data=request).status_code == 403
    assert b"Review requests" in admin_client.get("/home", headers=headers).data
    assert b"Family server" in admin_client.get("/users", headers=headers).data
    body = browser.get("/account").data
    assert b"Awaiting review" in body and b"Send request" not in body
    choice = {"reference": PortalRequest.query.one().reference, "status": "declined"}
    assert (
        admin_client.post(f"/users/requests/{account.id}", data=choice).status_code
        == 200
    )
    assert b"Review requests" not in admin_client.get("/home", headers=headers).data
    assert b"Declined" in browser.get("/account").data
    assert browser.post(path, data=request).status_code == 403
    assert PortalRequest.query.one().status == "declined"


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
    assert client.post("/account/request").status_code == 403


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
