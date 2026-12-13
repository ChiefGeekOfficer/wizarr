"""Only the verified, portal-approved Seerr account can get a local password."""

from types import SimpleNamespace

import pytest

from app.services import portal_auth, seerr
from tests.test_portal_actions import _login
from tests.test_seerr import BASE, KEY, account, remote  # noqa: F401

PUBLIC = "https://requests.example.org/media/"
PATH = "/account/seerr"
NEW = "test password 98217"


@pytest.fixture
def linked(account, remote, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)
    remote.profile["userType"] = 2
    seerr.save(BASE, KEY, active=True, auto=True, public_url=PUBLIC, passwords=True)
    seerr.member([account], provision=True)
    _login(client, account)
    send = seerr.outbound.request
    state = SimpleNamespace(writes=[], enabled=True, status=204, profile=remote.profile)

    def request(method, url, **kwargs):
        if url.endswith("/settings/public"):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "localLogin": state.enabled,
                    "mediaServerLogin": True,
                    "mediaServerType": 1,
                },
            )
        if url.endswith("/settings/password"):
            assert method == "POST" and not kwargs["allow_redirects"]
            assert "X-API-User" not in kwargs["headers"]
            state.writes.append((url, kwargs["json"]))
            return SimpleNamespace(status_code=state.status)
        return send(method, url, **kwargs)

    monkeypatch.setattr(seerr.outbound, "request", request)
    state.form = {
        "stamp": seerr.member([account]).fingerprint,
        "password": NEW,
        "confirm_password": NEW,
        "userId": "1",
    }
    return state


def test_public_link_and_password(client, linked):
    for path in ("/account", PATH):
        page = client.get(path).text
        assert PUBLIC in page and "Open Seerr" in page and BASE not in page
    assert "Save Seerr password" in page
    result = client.post(PATH + "/password", data=linked.form, follow_redirects=True)
    assert "Seerr password saved" in result.text and NEW not in result.text
    assert linked.writes == [
        (BASE + "/api/v1/user/4/settings/password", {"newPassword": NEW})
    ]


def test_plex_can_still_sign_in_without_local_login(client, linked):
    linked.profile["userType"] = 1
    linked.enabled = False
    page = client.get(PATH).text
    assert "Sign in with Plex" in page and "Save Seerr password" not in page
    client.post(PATH + "/password", data=linked.form)
    assert not linked.writes


@pytest.mark.parametrize(
    "case", ["stale", "admin", "restored", "mismatch", "long", "short", "off", "email"]
)
def test_block_unapproved_reset(client, linked, case, session):
    if case == "admin":
        linked.profile["permissions"] = 2
    if case == "stale":
        linked.form["stamp"] = "stale"
    if case == "restored":
        with client.session_transaction() as state:
            state["portal"] = {**state["portal"], "restored": True}
        assert "Verify again" in client.get(PATH).text
    if case == "mismatch":
        linked.form["confirm_password"] = "other"
    if case in ("long", "short"):
        linked.form["password"] = linked.form["confirm_password"] = (
            "é" * 37 if case == "long" else "hello"
        )
    if case == "off":
        seerr.save(BASE, "", active=True, auto=True)
        assert "Open Seerr" not in client.get("/account").text
    if case == "email":
        linked.profile["email"] = "another@example.org"
        link = seerr.SeerrLink.query.one()
        link.fingerprint = seerr._fingerprint(linked.profile, seerr.config())
        linked.form["stamp"] = link.fingerprint
        session.commit()
    client.post(PATH + "/password", data=linked.form)
    assert not linked.writes


def test_no_false_success(client, linked):
    linked.status = 302
    result = client.post(PATH + "/password", data=linked.form, follow_redirects=True)
    assert "Seerr password saved" not in result.text and NEW not in result.text


@pytest.mark.parametrize(
    "url",
    [
        "http://seerr:5055",
        "https://nas.local",
        "https://u:p@requests.example.org",
        "https://example.org/api/v1",
        "https://example.org/?key=x",
    ],
)
def test_reject_private_or_api_url(admin_client, url):
    assert (
        admin_client.post(
            "/admin/seerr", data={"action": "save", "public_url": url}
        ).status_code
        == 400
    )
    assert not seerr.config()
