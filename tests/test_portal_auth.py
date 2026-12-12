"""An emailed link authenticates only the explicitly approved media rows."""

import re
from datetime import UTC, datetime, timedelta

import pytest

from app.models import Identity, MediaServer, User
from app.services import portal_auth as auth
from app.services import portal_sync

EMAIL = "Alice@example.org"


def _user(platform="jellyfin", **kwargs):
    return User(
        username=f"sample-{platform}",
        token="remote123",
        remote_user_id="remote123",
        code="private-code",
        email=EMAIL,
        notes="private admin comments",
        server=MediaServer(
            name=f"Sample {platform}",
            server_type=platform,
            url=f"https://{platform}.example.org",
            api_key="private-key",
        ),
        **kwargs,
    )


@pytest.fixture
def mailbox(monkeypatch):
    config = {
        "enabled": "true",
        "host": "smtp.example.org",
        "from_email": "server@example.org",
        "public_url": "https://media.example.org/wizarr",
    }
    messages = []
    monkeypatch.setattr(auth.invitation_email, "settings", lambda: config)
    monkeypatch.setattr(auth, "_deliver", lambda msg, *_: messages.append(msg))
    return messages


@pytest.fixture
def approved(session):
    user = _user()
    session.add(user)
    session.commit()
    auth.grant_portal([user], True)
    session.commit()
    return user


def _request(client, mailbox):
    response = client.post("/account", data={"email": EMAIL.lower()})
    assert response.status_code == 200
    assert b"Check your inbox" in response.data
    assert str(mailbox[-1]["To"]) == EMAIL
    link = re.search(
        r"https://media\.example\.org/wizarr/account/confirm\?token=([\w-]+)",
        mailbox[-1].get_content(),
    )
    assert link
    return link[1]


def _login(client, mailbox):
    token = _request(client, mailbox)
    response = client.post("/account/confirm", data={"token": token})
    assert response.status_code == 303
    return token


def test_portal_opt_in_and_generic_responses(session, mailbox, client):
    session.add(_user())
    session.commit()
    denied = client.post("/account", data={"email": EMAIL})
    unknown = client.post("/account", data={"email": "unknown@example.org"})
    assert denied.data == unknown.data
    assert not mailbox


def test_link_one_use_session_isolation_and_logout(approved, mailbox, client):
    token = _request(client, mailbox)
    assert token not in auth.PortalToken.query.one().payload
    confirm = client.get("/account/confirm", query_string={"token": token})
    assert confirm.status_code == 200
    assert confirm.headers["Referrer-Policy"] == "no-referrer"
    assert confirm.headers["Cache-Control"] == "no-store"
    assert client.post("/account/sync/preview").status_code == 403
    assert client.post("/account/confirm", data={"token": token}).status_code == 303
    home = client.get("/account")
    assert b"sample-jellyfin" in home.data
    assert b"private" not in home.data
    with client.session_transaction() as state:
        assert "_user_id" not in state
        assert "portal" in state
        state["portal_email_nonce"] = "old"
    assert client.post("/account/logout").status_code == 303
    assert client.post("/account/password").status_code == 403
    assert client.post("/account/confirm", data={"token": token}).status_code == 400
    with client.session_transaction() as state:
        assert "portal_email_nonce" not in state


def test_untrusted_origin_and_disabled_mail(approved, mailbox, client):
    config = auth.invitation_email.settings()
    for config["public_url"] in ("", "http://mail.example.org"):
        assert b"unavailable" in client.post("/account", data={"email": EMAIL}).data
    config.update(enabled="false", public_url="https://media.example.org")
    assert b"unavailable" in client.post("/account", data={"email": EMAIL}).data
    assert not mailbox


def test_stale_links_and_purpose_separation(approved, mailbox, session, client):
    token = _request(client, mailbox)
    assert auth.consume_token(token, "email") is None
    row = session.get(auth.PortalToken, auth._digest(token))
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert client.post("/account/confirm", data={"token": token}).status_code == 400
    token = _request(client, mailbox)
    approved.remote_user_id = "replacement"
    session.commit()
    assert client.post("/account/confirm", data={"token": token}).status_code == 400


def test_revocation_survives_regrant(approved, mailbox, session, client):
    old = _request(client, mailbox)
    _login(client, mailbox)
    auth.grant_portal([approved], False)
    session.commit()
    auth.grant_portal([approved], True)
    session.commit()
    assert client.post("/account/confirm", data={"token": old}).status_code == 400
    assert client.post("/account/password").status_code == 403


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("email", "new@example.org"),
        ("expires", datetime.now(UTC) - timedelta(days=1)),
        ("is_disabled", True),
        ("is_admin", True),
        ("is_ldap_user", True),
        ("token", "replacement"),
    ],
)
def test_session_revalidates_membership(
    approved, mailbox, session, client, field, value
):
    _login(client, mailbox)
    setattr(approved, field, value)
    session.commit()
    assert client.post("/account/sync/apply").status_code == 403
    assert approved.username.encode() not in client.get("/account").data


def test_expired_session(approved, mailbox, client):
    _login(client, mailbox)
    with client.session_transaction() as state:
        state["portal"] = {**state["portal"], "expires": 0}
    assert client.post("/account/password").status_code == 403


def test_email_matches_do_not_expand_permissions(session):
    identity = Identity()
    first = _user(identity=identity, identity_link_source="manual")
    second = _user("emby", identity=identity, identity_link_source="email")
    session.add_all([first, second])
    session.commit()
    auth.grant_portal([first], True)
    session.commit()
    assert auth.approved_accounts(EMAIL) == [first]
    auth.grant_portal([second], True)
    session.commit()
    assert auth.approved_accounts(EMAIL) == []
    second.identity_link_source = "invitation"
    session.commit()
    assert auth.approved_accounts(EMAIL) == [first, second]


def test_mismatched_password_does_not_call_server(
    approved, mailbox, client, monkeypatch
):
    _login(client, mailbox)
    monkeypatch.setattr(
        portal_sync, "change_password", lambda *_: pytest.fail("unexpected update")
    )
    response = client.post(
        "/account/password",
        data={
            "password": "DoNotEchoMe123",
            "confirm_password": "different",
            "account_ids": str(approved.id),
        },
    )
    assert b"do not match" in response.data
    assert b"DoNotEchoMe123" not in response.data


def test_csrf_enforced_before_consumption(app, approved, mailbox, client, monkeypatch):
    token = _request(client, mailbox)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    for path in [
        "/account",
        "/account/confirm",
        "/account/password",
        "/account/logout",
    ]:
        assert client.post(path, data={"token": token}).status_code == 400
    assert auth.consume_token(token, "login")


def test_signin_requests_limited_across_clients(app, session, mailbox):
    from app import create_app
    from app.extensions import limiter
    from tests.conftest import TestConfig

    class PortalLimitsConfig(TestConfig):
        RATELIMIT_ENABLED = True

    limited = create_app(PortalLimitsConfig)
    limiter.reset()
    try:
        statuses = [
            limited.test_client()
            .post(
                "/account",
                data={"email": address},
                environ_overrides={"REMOTE_ADDR": f"192.0.2.{index}"},
            )
            .status_code
            for index, address in enumerate(
                (EMAIL, EMAIL, EMAIL.lower(), EMAIL.upper())
            )
        ]
        assert statuses == [200, 200, 200, 429]
    finally:
        limiter.reset()
