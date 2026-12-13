"""Conflicting grants never take a working portal away from its owner."""

import re

import pytest

from app.models import Identity
from app.services import portal_auth as auth
from tests.test_account_merge import review
from tests.test_portal_auth import EMAIL, _login, _user, mailbox  # noqa: F401


@pytest.fixture
def accounts(session):
    first, second = _user("emby"), _user()
    second.email = EMAIL.lower()
    session.add_all([first, second])
    session.flush()
    auth.grant_portal([first], True)
    session.commit()
    return first, second


def _path(user):
    return f"/user/{user.id}/portal"


def _enable(admin, user, **kwargs):
    return admin.post(
        _path(user),
        data={"action": "enable", "binding": auth.user_binding(user)},
        **kwargs,
    )


def _legacy(session, accounts):
    auth.grant_portal(list(accounts), True)
    session.commit()


def _resolution(admin, user):
    page = admin.get("/users/merge?conflicts=1")
    assert page.status_code == 200
    token = re.search(r'name="revision"\s+value="([^"]+)"', page.text)
    assert token
    return {
        "action": "revoke",
        "resolve": "1",
        "binding": auth.user_binding(user),
        "revision": token[1],
    }


def test_block_second_approval_preserves_login_and_existing_proof(
    admin_client,
    accounts,
    mailbox,  # noqa: F811
    app,
):
    first, second = accounts
    before = auth.account_binding([first])
    page = admin_client.get(_path(second))
    assert "already approved" in page.text and "Review merge" in page.text
    assert 'role="switch"' not in page.text
    assert _enable(admin_client, second).status_code == 409
    stale = _enable(admin_client, second, headers={"HX-Request": "true"})
    assert "already approved" in stale.text and not auth.portal_granted(second)
    assert auth.account_binding([first]) == before
    browser = app.test_client()
    _login(browser, mailbox)
    home = browser.get("/account")
    assert first.username in home.text and second.username not in home.text


def test_existing_conflict_can_be_merged(admin_client, accounts, session, mailbox, app):  # noqa: F811
    first, second = accounts
    _legacy(session, accounts)
    assert "Portal sign-in blocked" in admin_client.get("/users/table?q=unrelated").text
    assert "Review portal conflicts" in admin_client.get(_path(first)).text
    assert "Review merge" in admin_client.get("/users/merge?conflicts=1").text
    browser = app.test_client()
    denied = browser.post("/account", data={"email": EMAIL})
    unknown = browser.post("/account", data={"email": "missing@example.org"})
    assert denied.data == unknown.data and not mailbox
    assert (
        admin_client.post(
            "/users/merge", data=review(admin_client, *accounts)
        ).status_code
        == 303
    )
    assert not auth.portal_conflicts()
    _login(app.test_client(), mailbox)
    assert auth.approved_accounts(EMAIL) == list(accounts)


def test_resolve_checks_whole_conflict(admin_client, accounts, session):
    first, second = accounts
    _legacy(session, accounts)
    stale = _resolution(admin_client, second)
    auth.grant_portal([first], True)
    session.commit()
    assert admin_client.post(_path(second), data=stale).status_code == 409
    result = admin_client.post(
        _path(second), data=_resolution(admin_client, second), follow_redirects=True
    )
    assert "No portal conflicts" in result.text
    assert auth.approved_accounts(EMAIL) == [first]
    assert "Portal sign-in blocked" not in admin_client.get("/users/table").text


def test_same_server_conflict_offers_revocation_only(admin_client, accounts, session):
    first, second = accounts
    second.server = first.server
    second.remote_user_id = second.token = "another"
    session.commit()
    assert "Review merge" not in admin_client.get(_path(second)).text
    _legacy(session, accounts)
    page = admin_client.get("/users/merge?conflicts=1")
    assert "same server" in page.text and "Review merge" not in page.text
    assert "Turn off portal access" in page.text


def test_explicit_links_allowed_but_email_links_blocked(
    admin_client, accounts, session
):
    first, second = accounts
    first.identity = second.identity = Identity()
    first.identity_link_source = second.identity_link_source = "email"
    session.flush()
    auth.grant_portal([first], True)
    session.commit()
    assert _enable(admin_client, second).status_code == 409
    first.identity_link_source = second.identity_link_source = "manual"
    session.commit()
    assert _enable(admin_client, second).status_code == 200
    assert auth.approved_accounts(EMAIL) == list(accounts)
    assert not auth.portal_conflicts()


def test_return_to_old_address_cannot_reactivate_grant(admin_client, accounts, session):
    first, second = accounts
    original = second.email
    _legacy(session, accounts)
    for address in ["changed@example.org", original]:
        assert (
            admin_client.post(f"/user/{second.id}", data={"email": address}).status_code
            == 200
        )
        assert auth.approved_accounts(EMAIL) == [first]
    assert not auth.portal_granted(second)


def test_disabled_grant_cannot_be_taken_over(admin_client, accounts, session):
    first, second = accounts
    first.is_disabled = True
    session.commit()
    assert not auth.portal_conflicts()
    assert _enable(admin_client, second).status_code == 409
    first.is_disabled = False
    session.commit()
    assert auth.approved_accounts(EMAIL) == [first]


def test_old_review_cannot_revoke_last_working_approval(
    admin_client, accounts, session
):
    first, second = accounts
    _legacy(session, accounts)
    stale = _resolution(admin_client, first)
    assert (
        admin_client.post(
            _path(second), data=_resolution(admin_client, second)
        ).status_code
        == 303
    )
    assert admin_client.post(_path(first), data=stale).status_code == 409
    assert auth.approved_accounts(EMAIL) == [first]
