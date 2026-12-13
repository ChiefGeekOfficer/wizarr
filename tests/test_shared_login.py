"""Different mailbox owners see one dashboard only after explicit review."""

from datetime import timedelta

import pytest

from app.native_models import utcnow
from app.services import announcements
from app.services import portal_auth as auth
from app.tasks.portal_reminders import send_expiry_reminders
from tests.test_account_merge import review
from tests.test_portal_auth import EMAIL, _user, mailbox  # noqa: F401
from tests.test_portal_devices import _expire
from tests.test_portal_login import _challenge
from tests.test_portal_plex import _change
from tests.test_portal_reminders import reminders  # noqa: F401

ALTERNATE = "other@example.org"


@pytest.fixture
def pair(session):
    emby, jellyfin = _user("emby"), _user()
    jellyfin.email = ALTERNATE
    session.add_all([emby, jellyfin])
    session.flush()
    auth.grant_portal([emby, jellyfin], True)
    session.commit()
    return emby, jellyfin


def _review(admin, pair, primary=None):
    data = review(admin, *pair)
    if primary:
        data["share_primary"] = primary.id
    assert admin.post("/users/merge", data=data).status_code == 303


def test_opt_in_and_opt_out(admin_client, pair):
    emby, jellyfin = pair
    _review(admin_client, pair)
    assert auth.approved_accounts(EMAIL) == [emby]
    assert auth.approved_accounts(ALTERNATE) == [jellyfin]
    assert "Review portal access" in admin_client.get(f"/user/{emby.id}/details").text
    data = review(admin_client, emby, confirm_group=1)
    data["share_primary"] = jellyfin.id
    assert admin_client.post("/users/merge", data=data).status_code == 303
    assert auth.approved_accounts(EMAIL) == [emby, jellyfin]
    assert auth.approved_accounts(ALTERNATE) == [jellyfin, emby]
    assert (
        "Shared sign-in is on" in admin_client.get(f"/users/merge?uids={emby.id}").text
    )
    _review(admin_client, pair)
    assert auth.approved_accounts(EMAIL) == [emby]
    assert auth.approved_accounts(ALTERNATE) == [jellyfin]


@pytest.mark.parametrize("address", [EMAIL, ALTERNATE])
def test_shared_login_delivery_and_device_revocation(
    app,
    admin_client,
    session,
    pair,
    address,
    mailbox,  # noqa: F811
):
    emby, jellyfin = pair
    _review(admin_client, pair, emby)
    browser = app.test_client()
    code, _ = _challenge(browser, mailbox, email=address.upper())
    assert str(mailbox[-1]["To"]) == address
    assert (
        browser.post("/account/code", data={"code": code, "remember": "1"}).status_code
        == 303
    )
    page = browser.get("/account").text
    assert all(u.username in page for u in pair)
    assert "Shared sign-in" in page
    _expire(browser)
    assert all(u.username in browser.get("/account").text for u in pair)
    with browser.session_transaction() as state:
        assert state["portal"]["email"] == address
    other = app.test_client()
    _, token = _challenge(other, mailbox, email=ALTERNATE)
    auth.grant_portal([jellyfin], False)
    session.commit()
    auth.grant_portal([jellyfin], True)
    session.commit()
    assert emby.username not in browser.get("/account").text
    assert other.post("/account/confirm", data={"token": token}).status_code == 400
    assert auth.approved_accounts(ALTERNATE) == [jellyfin]
    assert auth.approved_accounts(EMAIL) == [emby]


def test_shared_communications_use_primary(app, admin_client, session, pair, reminders):  # noqa: F811
    emby, jellyfin = pair
    emby.expires = utcnow() + timedelta(days=1)
    session.commit()
    _review(admin_client, pair, jellyfin)
    addresses, _ = announcements.audience(None, [u.id for u in pair])
    assert addresses == {ALTERNATE: (ALTERNATE, [emby.id, jellyfin.id])}
    assert list(announcements.audience(emby.server_id)[0]) == [ALTERNATE]
    send_expiry_reminders(app)
    assert [r[1] for r in reminders] == [ALTERNATE]
    jellyfin.is_disabled = True
    session.commit()
    assert auth.communication_email(emby) == EMAIL
    assert auth.approved_accounts(EMAIL) == [emby]
    assert not auth.approved_accounts(ALTERNATE)


def test_shared_change_only_replaces_signed_in_mailbox(
    app,
    admin_client,
    pair,
    mailbox,  # noqa: F811
    monkeypatch,
):
    emby, jellyfin = pair
    _review(admin_client, pair, emby)
    browser = app.test_client()
    code, _ = _challenge(browser, mailbox, email=ALTERNATE)
    assert browser.post("/account/code", data={"code": code}).status_code == 303
    new = "changed@example.org"
    _change(browser, new, monkeypatch)
    assert auth.approved_accounts(EMAIL) == [emby]
    assert not auth.approved_accounts(ALTERNATE)
    assert auth.approved_accounts(new) == [jellyfin]


def test_unapproved_or_unrelated_primary_does_not_merge(admin_client, session, pair):
    emby, jellyfin = pair
    auth.grant_portal([jellyfin], False)
    session.commit()
    data = review(admin_client, *pair)
    assert (
        admin_client.post(
            "/users/merge", data=dict(data, share_primary=99999)
        ).status_code
        == 400
    )
    assert (
        admin_client.post(
            "/users/merge", data=dict(data, share_primary=jellyfin.id)
        ).status_code
        == 409
    )
    assert not emby.identity_id and not jellyfin.identity_id
    assert auth.approved_accounts(EMAIL) == [emby]
    assert not auth.approved_accounts(ALTERNATE)


def test_old_codes_and_links_cannot_survive_a_sharing_review(
    admin_client,
    app,
    pair,
    mailbox,  # noqa: F811
):
    primary, _ = pair
    _review(admin_client, pair, primary)
    desktop, phone = app.test_client(), app.test_client()
    code, _ = _challenge(desktop, mailbox, email=ALTERNATE)
    _, token = _challenge(phone, mailbox, email=EMAIL)
    _review(admin_client, pair)
    _review(admin_client, pair, primary)
    assert desktop.post("/account/code", data={"code": code}).status_code == 400
    assert phone.post("/account/confirm", data={"token": token}).status_code == 400


def test_shared_plex_override_and_conflicting_address(session, admin_client, pair):
    emby, jellyfin = pair
    plex = _user("plex")
    plex.email = "plex@example.org"
    session.add(plex)
    session.flush()
    auth.grant_portal([plex], True)
    grant = session.get(auth.PortalGrant, plex.id)
    grant.contact_email = "portal@example.org"
    auth.grant_portal([plex], True)
    session.commit()
    _review(admin_client, [emby, jellyfin, plex], plex)
    assert auth.communication_email(emby) == grant.contact_email
    assert not auth.approved_accounts(plex.email)
    assert auth.approved_accounts(grant.contact_email) == [plex, emby, jellyfin]
    other = _user("emby")
    other.email = ALTERNATE
    session.add(other)
    session.flush()
    auth.grant_portal([other], True)
    session.commit()
    assert not auth.approved_accounts(ALTERNATE)
    assert auth.approved_accounts(EMAIL) == [emby]
    assert auth.approved_accounts(grant.contact_email) == [plex]
