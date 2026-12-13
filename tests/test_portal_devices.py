"""Browser trust is opt-in, limited to one approval and never a fresh login."""

from datetime import UTC, datetime, timedelta

import pytest
from flask_migrate import downgrade, upgrade
from sqlalchemy import create_engine, inspect

from app.services import portal_auth as auth
from app.services.portal_devices import COOKIE, PortalDevice
from tests.test_migrations import migration_app, temp_db  # noqa: F401
from tests.test_portal_auth import _user, approved, mailbox  # noqa: F401


def _sign_in(client, account, remember=True):
    token = auth.issue_token(
        {
            "purpose": "login",
            "email": account.email,
            "binding": auth.account_binding([account]),
        }
    )
    data = {"token": token}
    if remember:
        data["remember"] = "1"
    response = client.post(
        "/account/confirm",
        data=data,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"},
    )
    assert response.status_code == 303
    return response


def _expire(client):
    with client.session_transaction() as state:
        state["portal"] = {**state["portal"], "expires": 0}


def test_opt_in_and_cookie_only_restores_limited_session(
    app,
    client,
    approved,  # noqa: F811
    mailbox,  # noqa: F811
    session,
):
    _sign_in(client, approved, remember=False)
    assert not client.get_cookie(COOKIE)
    assert PortalDevice.query.count() == 0

    response = _sign_in(client, approved)
    value = client.get_cookie(COOKIE).value
    header = next(
        h for h in response.headers.getlist("Set-Cookie") if h.startswith(COOKIE)
    )
    for attribute in (
        "Secure",
        "HttpOnly",
        "Max-Age=2592000",
        "SameSite=Lax",
        "Path=/",
    ):
        assert attribute in header
    device = PortalDevice.query.one()
    expires = device.expires_at
    assert device.digest == auth._digest(value)
    assert device.label == "Chrome · Windows"
    _expire(client)
    assert client.post("/account/password").status_code == 403
    restored = client.get("/account")
    assert approved.username.encode() in restored.data
    assert b"Trusted browsers" in restored.data
    assert b"Verify again" in restored.data
    assert b"Change sign-in email" not in restored.data
    assert b"password-dialog-" not in restored.data
    with client.session_transaction() as state:
        assert state["portal"]["restored"] and "_user_id" not in state
    assert client.get_cookie(COOKIE).value != value
    session.refresh(device)
    assert device.expires_at == expires
    replay = app.test_client()
    replay.set_cookie(COOKIE, value)
    assert approved.username.encode() not in replay.get("/account").data
    for action in (
        "password",
        "sync/apply",
        "sync/preview",
        "email",
        "email-confirm",
        f"devices/{device.id}/remove",
    ):
        assert client.post("/account/" + action).status_code == 403
    assert not mailbox
    assert (
        client.post(
            "/account", data={"action": "verify_again", "email": "other@example.org"}
        ).status_code
        == 200
    )
    assert len(mailbox) == 1 and str(mailbox[0]["To"]) == approved.email
    assert not client.get_cookie(COOKIE)
    assert PortalDevice.query.count() == 0


def test_remove_other_browser_revokes_an_active_session(
    app,
    client,
    approved,  # noqa: F811
    mailbox,  # noqa: F811
    session,
):
    _sign_in(client, approved)
    device_id = PortalDevice.query.one().id
    with client.session_transaction() as state:
        assert "restored" not in state["portal"]
    unrelated = _user(platform="emby")
    unrelated.email = "another@example.org"
    session.add(unrelated)
    session.commit()
    auth.grant_portal([unrelated], True)
    session.commit()
    other = app.test_client()
    _sign_in(other, unrelated, remember=False)
    remove = f"/account/devices/{device_id}/remove"
    assert other.post(remove).status_code == 404
    assert device_id.encode() not in other.get("/account").data
    manager = app.test_client()
    _sign_in(manager, approved, remember=False)
    assert device_id.encode() in manager.get("/account").data
    assert manager.post(remove).status_code == 303
    assert client.post("/account/password").status_code == 403
    assert approved.username.encode() not in client.get("/account").data


@pytest.mark.parametrize(
    "reason", ["logout", "expired", "revoked", "removed", "relogin"]
)
def test_remembered_cookie_cannot_outlive_approval(
    reason,
    app,
    client,
    session,
    approved,  # noqa: F811
    mailbox,  # noqa: F811
):
    _sign_in(client, approved)
    token = client.get_cookie(COOKIE).value
    device = PortalDevice.query.one()
    if reason == "logout":
        _expire(client)
        assert client.post("/account/logout").status_code == 303
        assert not client.get_cookie(COOKIE)
    elif reason == "removed":
        assert client.post(f"/account/devices/{device.id}/remove").status_code == 303
        assert not client.get_cookie(COOKIE)
    elif reason == "expired":
        device.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    elif reason == "revoked":
        auth.grant_portal([approved], False)
        session.commit()
        auth.grant_portal([approved], True)
        session.commit()
    else:
        _sign_in(client, approved, remember=False)
        assert not client.get_cookie(COOKIE)
    replay = app.test_client()
    replay.set_cookie(COOKIE, token)
    assert approved.username.encode() not in replay.get("/account").data


def test_device_migration_round_trip(migration_app, temp_db):  # noqa: F811
    with migration_app.app_context():
        engine = create_engine(temp_db)
        upgrade(revision="20261218_portal_devices")
        assert inspect(engine).has_table("portal_device")
        downgrade(revision="20261217_playback_sync")
        assert not inspect(engine).has_table("portal_device")
        engine.dispose()
