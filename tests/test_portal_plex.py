"""Plex contact verification is isolated from the media identity."""

from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from app.native_models import utcnow
from app.services import portal_auth as auth
from app.services import portal_sync
from app.tasks.portal_reminders import send_expiry_reminders
from tests.test_account_merge import review
from tests.test_portal_auth import EMAIL, _login, _user, mailbox  # noqa: F401
from tests.test_portal_devices import _expire
from tests.test_portal_login import _challenge
from tests.test_portal_reminders import reminders  # noqa: F401

CONTACT = "verified@example.org"


@pytest.fixture
def plex(session):
    account = _user("plex")
    session.add(account)
    session.commit()
    return account


def _change(browser, address, monkeypatch):
    messages = []
    with monkeypatch.context() as m:
        m.setattr(
            auth, "send_link", lambda email, path, *args: messages.append((email, path))
        )
        assert (
            browser.post("/account/email", data={"email": address}).status_code == 303
        )
    assert messages[0][0] == address
    token = parse_qs(urlsplit(messages[0][1]).query)["token"][0]
    assert (
        browser.post("/account/email-confirm", data={"token": token}).status_code == 303
    )


def test_admin_approval_and_read_only_plex(admin_client, plex, app, mailbox):  # noqa: F811
    browser = app.test_client()
    path = f"/user/{plex.id}/portal"
    assert (
        f"portal-toggle-{plex.id}" in admin_client.get(f"/user/{plex.id}/details").text
    )
    browser.post("/account", data={"email": EMAIL})
    assert not mailbox
    assert (
        admin_client.post(
            path, data={"action": "enable", "binding": auth.user_binding(plex)}
        ).status_code
        == 200
    )
    browser = app.test_client()
    _login(browser, mailbox)
    home = browser.get("/account")
    assert plex.username in home.text
    assert "Media password" not in home.text
    assert not portal_sync.password_accounts([plex])
    with pytest.raises(portal_sync.PortalSyncError):
        portal_sync.change_password([plex], [plex.id], "ignored sample password")
    assert (
        admin_client.post(
            path, data={"action": "revoke", "binding": auth.user_binding(plex)}
        ).status_code
        == 200
    )
    assert plex.username not in browser.get("/account").text


def test_verified_contact_survives_restore_and_blocks_collision(
    app,
    session,
    plex,
    mailbox,  # noqa: F811
    monkeypatch,
    admin_client,
):
    auth.grant_portal([plex], True)
    session.commit()
    browser = app.test_client()
    _login(browser, mailbox)
    _change(browser, CONTACT, monkeypatch)
    assert plex.email == EMAIL
    assert auth.portal_email(plex) == CONTACT
    assert not auth.approved_accounts(EMAIL)
    assert auth.approved_accounts(CONTACT) == [plex]
    assert CONTACT in admin_client.get(f"/user/{plex.id}/portal").text
    code, _ = _challenge(browser, mailbox, email=CONTACT)
    assert str(mailbox[-1]["To"]) == CONTACT
    assert (
        browser.post("/account/code", data={"code": code, "remember": "1"}).status_code
        == 303
    )
    _expire(browser)
    assert CONTACT in browser.get("/account").text
    browser.post("/account", data={"action": "verify_again"})
    assert str(mailbox[-1]["To"]) == CONTACT
    second = _user()
    second.email = CONTACT
    session.add(second)
    session.commit()
    assert auth.approval_blockers(second) == [plex]
    assert (
        admin_client.post(
            f"/user/{second.id}/portal",
            data={"action": "enable", "binding": auth.user_binding(second)},
        ).status_code
        == 409
    )
    auth.grant_portal([second], True)
    session.commit()
    assert not auth.approved_accounts(CONTACT)
    assert list(auth.portal_conflicts().values()) == [[plex, second]]
    assert CONTACT in admin_client.get("/users/merge?conflicts=1").text
    data = review(admin_client, plex, second)
    assert admin_client.post("/users/merge", data=data).status_code == 303
    assert auth.approved_accounts(CONTACT) == [plex, second]
    assert plex.email == EMAIL and second.email == CONTACT


def test_expiry_uses_verified_contact(app, session, plex, reminders):  # noqa: F811
    plex.expires = utcnow() + timedelta(days=1)
    auth.grant_portal([plex], True)
    session.commit()
    session.get(auth.PortalGrant, plex.id).contact_email = CONTACT
    auth.grant_portal([plex], True)
    session.commit()
    send_expiry_reminders(app)
    assert [r[1] for r in reminders] == [CONTACT]
    plex.email = "changed@example.org"
    session.commit()
    assert auth.portal_grant_state(plex) == "stale"
    assert not auth.approved_accounts(CONTACT)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("email", None),
        ("is_admin", True),
        ("is_disabled", True),
        ("expires", utcnow() - timedelta(days=1)),
    ],
)
def test_ineligible_plex_is_excluded(plex, field, value):
    setattr(plex, field, value)
    assert not auth.portal_eligible(plex)


def test_mixed_email_change_preserves_plex_login(
    app,
    session,
    plex,
    admin_client,
    mailbox,  # noqa: F811
    monkeypatch,
):
    native = _user("emby")
    session.add(native)
    session.commit()
    data = review(admin_client, plex, native)
    data["approve"] = [plex.id, native.id]
    assert admin_client.post("/users/merge", data=data).status_code == 303
    browser = app.test_client()
    _login(browser, mailbox)
    _change(browser, CONTACT, monkeypatch)
    assert native.email == CONTACT
    assert plex.email == EMAIL
    assert auth.approved_accounts(CONTACT) == [plex, native]
    assert auth.approved_accounts(EMAIL) == []
    assert portal_sync.password_accounts([plex, native]) == [native]
    auth.grant_portal([plex], False)
    session.commit()
    assert auth.portal_email(plex) == EMAIL
    assert auth.approved_accounts(CONTACT) == [native]
