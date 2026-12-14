"""Central Seerr transport, permissions, approved links and provisioning."""

import re
from types import SimpleNamespace

import pytest

from app.models import Identity
from app.services import portal_auth as auth
from app.services import seerr
from tests.test_portal_auth import EMAIL, _user

BASE = "http://seerr:5055"
KEY = "test-secret-key"
PATH = "/admin/seerr"


@pytest.fixture
def account(session):
    user = _user()
    session.add(user)
    session.commit()
    auth.grant_portal([user], True)
    session.commit()
    return user


@pytest.fixture
def remote(monkeypatch):
    profile = {
        "id": 4,
        "email": EMAIL.lower(),
        "permissions": 32,
        "createdAt": "2024-02-12T00:00:00Z",
        "username": "Alice",
        "plexToken": "ignored",
    }
    state = SimpleNamespace(calls=[], profile=profile, users=[], defaults=32)

    def send(method, url, *, headers, params, json, allow_redirects, timeout):
        assert url.startswith(BASE + "/api/v1/") and timeout and not allow_redirects
        assert headers["X-Api-Key"] == KEY
        uid = headers.get("X-API-User")
        path = url.removeprefix(BASE + "/api/v1")
        state.calls.append((method, path, uid, params, json))
        if path == "/auth/me":
            data = state.profile if uid else {"id": 1, "permissions": 2}
        elif path == "/settings/main":
            data = {"defaultPermissions": state.defaults}
        elif path == "/user" and method == "GET":
            data = {"results": state.users, "pageInfo": {"results": len(state.users)}}
        elif path == "/user":
            # POST omits filtered fields such as email.
            data = {"id": 4, "permissions": 32}
        else:
            data = {"results": []}
        return SimpleNamespace(status_code=200, json=lambda: data)

    monkeypatch.setattr(seerr.outbound, "request", send)
    return state


def test_admin_flow(admin_client, app, account, remote):
    assert app.test_client().get(PATH).status_code != 200
    assert (
        admin_client.post(
            PATH, data={"action": "save", "url": BASE, "key": KEY, "enabled": "yes"}
        ).status_code
        == 303
    )
    assert KEY not in str(seerr.config())
    assert not seerr.auto_provision()
    page = admin_client.get(PATH)
    assert (
        "no-store" in page.headers["Cache-Control"]
        and account.username in page.text
        and KEY not in page.text
    )
    assert (
        "Connected to Seerr" in admin_client.post(PATH, data={"action": "check"}).text
    )
    remote.users = [
        remote.profile,
        {**remote.profile, "id": 1, "email": "owner@example.org"},
        {**remote.profile, "id": 5, "email": "admin@example.org", "permissions": 2},
    ]
    page = admin_client.post(PATH, data={"action": "search", "account": account.id})
    assert "owner@example.org" not in page.text and "admin@example.org" not in page.text
    token = re.search('name="token" value="([^"]+)"', page.text)[1]
    data = {"action": "link", "account": account.id, "token": token}
    assert admin_client.post(PATH, data=data).status_code == 400
    assert (
        admin_client.post(
            PATH, data={**data, "confirmed": "yes", "token": "4"}
        ).status_code
        == 400
    )
    assert admin_client.post(PATH, data={**data, "confirmed": "yes"}).status_code == 303
    link = seerr.SeerrLink.query.one()
    assert link.remote_id == 4
    assert seerr.member([account]).user_id == 4
    verify = {"action": "verify", "account": account.id}
    assert "member #4" in admin_client.post(PATH, data=verify).text
    remote.profile["id"] = 1
    assert admin_client.post(PATH, data=verify).status_code == 400
    assert (
        admin_client.post(
            PATH,
            data={"action": "remove", "person": link.person, "stamp": link.fingerprint},
        ).status_code
        == 303
    )
    assert not seerr.SeerrLink.query.count()


def test_opt_in_and_scoped_requests(account, remote):
    seerr.save(BASE, KEY, active=True, auto=True)
    with pytest.raises(seerr.Unlinked):
        seerr.member([account])
    client = seerr.member([account], provision=True)
    assert client.profile == {"id": 4, "permissions": 32}
    created = [
        data
        for method, path, _, _, data in remote.calls
        if (method, path) == ("POST", "/user")
    ]
    assert len(created) == 1 and created[0]["email"] == EMAIL.lower()
    client.get("/request", {"requestedBy": 1})
    assert remote.calls[-1] == ("GET", "/request", "4", {"requestedBy": 4}, None)
    client.post("/request", {"mediaType": "movie", "mediaId": 123})
    assert remote.calls[-1][2] == "4"
    with pytest.raises(seerr.SeerrError):
        client.get("/user/1/quota")
    with pytest.raises(seerr.SeerrError):
        client.post("/request", {"userId": 1})
    seerr.save(BASE, "", active=False, auto=False)
    with pytest.raises(seerr.SeerrError):
        seerr.member([account])


@pytest.mark.parametrize(
    "change",
    [
        {"id": 1},
        {"id": 7},
        {"permissions": 2},
        {"permissions": 16},
        {"permissions": None},
        {"email": "new@example.org"},
        {"createdAt": "later"},
    ],
)
def test_reject_changed_or_privileged_link(account, remote, change):
    seerr.save(BASE, KEY, active=True, auto=True)
    seerr.member([account], provision=True)
    remote.profile.update(change)
    with pytest.raises(seerr.SeerrError):
        seerr.member([account])


def test_no_automatic_existing_link(account, remote):
    seerr.save(BASE, KEY, active=True, auto=True)
    remote.users = [remote.profile]
    with pytest.raises(seerr.SeerrError, match="existing"):
        seerr.member([account], provision=True)
    assert not seerr.SeerrLink.query.count()
    assert not any(call[0] == "POST" for call in remote.calls)


def test_secrets_and_unsafe_defaults(remote, session):
    seerr.save(BASE, KEY, active=True, auto=False)
    before = len(remote.calls)
    for url in (
        "http://169.254.169.254",
        "https://somewhere.example.org",
        "https://account:password@example.org",
    ):
        with pytest.raises(seerr.SeerrError):
            seerr.save(url, "", active=True, auto=True)
    assert len(remote.calls) == before
    remote.defaults = 2
    with pytest.raises(seerr.SeerrError):
        seerr.save(BASE, "", active=True, auto=True)
    assert not seerr.auto_provision()


def test_link_bound_to_approval(account, remote, session):
    seerr.save(BASE, KEY, active=True, auto=True)
    seerr.member([account], provision=True)
    auth.grant_portal([account], True)
    session.commit()
    with pytest.raises(seerr.SeerrError, match="changed"):
        seerr.member([account])
    auth.grant_portal([account], False)
    session.commit()
    with pytest.raises(seerr.SeerrError):
        seerr.member([account])


def test_shared_identity(account, remote, session):
    other = _user("emby")
    other.email = "secondary@example.org"
    account.identity = other.identity = Identity(primary_username="Alice")
    account.identity_link_source = other.identity_link_source = "manual"
    session.add(other)
    session.flush()
    auth.grant_portal([account, other], True)
    session.commit()
    seerr.save(BASE, KEY, active=True, auto=True)
    with pytest.raises(seerr.SeerrError, match="shared sign-in"):
        seerr.member([account], provision=True)
    auth.share_sign_in([account, other], account)
    session.commit()
    client = seerr.member(auth.approved_accounts(other.email), provision=True)
    assert client.user_id == seerr.member(auth.approved_accounts(EMAIL)).user_id
    assert seerr.SeerrLink.query.one().email == EMAIL.lower()


def test_failed_save_never_echoes_key(admin_client, remote):
    form = {
        "action": "save",
        "url": BASE,
        "public_url": "https://request.example.org",
        "key": KEY,
        "auto": "yes",
        "enabled": "yes",
        "passwords": "yes",
    }
    remote.defaults = 2 | 32
    response = admin_client.post(PATH, data=form, headers={"HX-Target": "tab-body"})
    assert response.status_code == 400 and response.mimetype == "text/plain"
    assert "Admin" in response.text and KEY not in response.text
    response = admin_client.post(PATH, data=form)
    assert response.status_code == 400 and KEY not in response.text
    assert BASE in response.text and form["public_url"] in response.text
    assert "Re-enter the API key" in response.text
    assert not seerr.config()


def test_existing_account_activation_queues_one_review_and_links(
    admin_client, app, account, remote, session, monkeypatch
):
    from app.services import enrollment_mail, seerr_reviews
    from app.services.enrollment import Enrollment
    from tests.test_portal_actions import _login

    monkeypatch.setattr(auth, "portal_available", lambda: True)
    enrollment_mail.set_recipients("admin@example.org")
    seerr.save(BASE, KEY, active=True, auto=True)
    remote.users = [remote.profile]
    browser = app.test_client()
    _login(browser, account)
    for _ in range(2):
        result = browser.post("/account/discover/activate")
        assert result.status_code == 200
        assert "Account link pending" in result.text
    assert "Activate requests" not in browser.get("/account/discover").text
    row = Enrollment.query.one()
    assert row.state == "seerr_review" and not row.server_id
    mail = enrollment_mail.EnrollmentMail.query.one()
    assert mail.event == "seerr" and mail.recipient == "admin@example.org"
    assert "Seerr" in admin_client.get("/admin/inbox").text
    detail = f"/admin/inbox/{row.id}"
    assert "Review Seerr match" in admin_client.get(detail).text
    assert admin_client.post(detail, data={"action": "approve"}).status_code == 400
    page = admin_client.get(f"{PATH}?review={row.id}")
    assert "Alice · #4" in page.text and "data-active-member" in page.text
    token = re.search('name="token" value="([^"]+)"', page.text)[1]
    result = admin_client.post(
        PATH,
        data={
            "action": "link",
            "token": token,
            "account": account.id,
            "confirmed": "yes",
        },
    )
    assert result.status_code == 303
    session.expire_all()
    assert row.state == "seerr_linked" and not seerr_reviews.pending([account])
    assert "Linked" in admin_client.get(detail).text
    assert seerr.member([account]).user_id == 4
    assert not any(c[0] == "POST" for c in remote.calls)


def test_seerr_review_requires_current_access_and_can_be_dismissed(
    admin_client, account, remote, session
):
    from app.services import seerr_reviews

    seerr.save(BASE, KEY, active=True, auto=True)
    remote.users = [remote.profile]
    with pytest.raises(seerr.ReviewPending):
        seerr.member([account], provision=True)
    row = seerr_reviews.pending([account])
    auth.grant_portal([account], False)
    session.commit()
    remote.calls.clear()
    assert admin_client.get(f"{PATH}?review={row.id}").status_code == 400
    assert not remote.calls
    assert (
        admin_client.post(
            f"/admin/inbox/{row.id}", data={"action": "dismiss"}
        ).status_code
        == 303
    )
    session.expire_all()
    assert row.state == "seerr_closed"
