"""Portal approvals survive equivalent media user IDs, never reassignment."""

from unittest.mock import Mock

import pytest

from app.models import MediaServer, User
from app.services import portal_auth as auth
from app.services.media.emby import EmbyClient
from app.services.media.jellyfin import JellyfinClient

TOKEN = "AA112233-4455-6677-8899-AABBCCDDEEFF"
CANONICAL = TOKEN.replace("-", "").lower()


@pytest.fixture(params=[JellyfinClient, EmbyClient])
def member(session, request):
    cls = request.param
    server = MediaServer(
        name="Family",
        server_type=cls._server_type,
        url="https://media.local",
        api_key="test",
    )
    user = User(
        username="Jane",
        email="jane@example.org",
        server=server,
        token=TOKEN,
        remote_user_id=CANONICAL,
        code="existing",
    )
    session.add(user)
    session.commit()
    auth.grant_portal([user], True)
    session.commit()
    client = cls.__new__(cls)
    client.server_id = server.id
    client.get = Mock()
    client.get.return_value.json.return_value = [{"Id": CANONICAL, "Name": "Jane"}]
    return user, client


def test_approval_survives_refresh_and_local_edits(session, member, admin_client):
    user, client = member
    nonce = session.get(auth.PortalGrant, user.id).nonce
    client.list_users()
    assert user.token == CANONICAL
    response = admin_client.post(
        f"/user/{user.id}", data={"notes": "Updated", "expires": "2099-01-01T00:00"}
    )
    assert response.status_code == 200
    session.expire_all()
    assert user.notes == "Updated"
    assert auth.approved_accounts(user.email) == [user]
    assert session.get(auth.PortalGrant, user.id).nonce == nonce


def test_changed_email_requires_explicit_review(session, member, admin_client):
    user, client = member
    user.email = "new@example.org"
    session.commit()
    client.list_users()
    assert auth.approved_accounts(user.email) == []
    assert auth.portal_grant_state(user) == "stale"
    path = f"/user/{user.id}/portal"
    for url in (path, f"/user/{user.id}/details"):
        page = admin_client.get(url)
        assert b"Account or server details changed" in page.data
        assert b'aria-checked="false"' in page.data
    page = admin_client.post(
        path, data={"action": "enable", "binding": auth.user_binding(user)}
    )
    assert b"Account or server details changed" not in page.data
    assert auth.portal_granted(user)


def test_refresh_never_restores_revoked_grant(session, member):
    user, client = member
    auth.grant_portal([user], False)
    session.commit()
    client.list_users()
    assert auth.portal_grant_state(user) == "off"
