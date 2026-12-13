"""A matching email suggests a merge without granting access."""

import re

import pytest

from app.models import Identity
from app.services import portal_auth as auth
from tests.test_portal_auth import EMAIL, _user


@pytest.fixture
def pair(session):
    a, b = _user("emby"), _user()
    b.email = None
    session.add_all([a, b])
    session.flush()
    auth.grant_portal([a], True)
    session.commit()
    return a, b


def review(client, *users, **options):
    data = {"uids": [u.id for u in users], **options}
    response = client.get("/users/merge", query_string=data)
    assert response.status_code == 200
    token = re.search(r'name="review"\s+value="([^"]+)"', response.text)
    assert token
    return {**data, "review": token[1], "verified": "yes"}


def test_match_review_and_separation(session, admin_client, pair):
    a, b = pair
    save = admin_client.post(f"/user/{b.id}", data={"email": EMAIL, "inline": "1"})
    assert "Matching email" in admin_client.get(save.headers["X-Merge-Review"]).text
    cards = admin_client.get("/users/table").text
    assert cards.count('class="sr-only link-check"') == 2
    assert "Suggested merges" in cards
    assert "sample-jellyfin" in admin_client.get("/users/merge").text
    assert "sample-jellyfin" not in admin_client.get(f"/user/{a.id}/details").text
    assert auth.approved_accounts(EMAIL) == [a]
    data = review(admin_client, a, b)
    response = admin_client.post("/users/merge", data=dict(data, approve=b.id))
    assert response.status_code == 303
    assert "Accounts merged" in admin_client.get(response.location).text
    assert a.identity_id == b.identity_id and a.identity_id
    assert auth.approved_accounts(EMAIL) == [a, b]
    assert (
        admin_client.get("/users/table").text.count('class="sr-only link-check"') == 1
    )
    assert "sample-jellyfin" in admin_client.get(f"/user/{a.id}/details").text
    assert "sample-jellyfin" in admin_client.get(f"/user/{a.id}").text
    detach = review(admin_client, a, b, detach=b.id)
    assert admin_client.post("/users/merge", data=detach).status_code == 303
    assert b.identity_id is None and a.identity_id
    assert auth.approved_accounts(EMAIL) == [a]
    assert not auth.portal_granted(b)
    assert b.email == EMAIL


def test_search_and_no_implicit_portal_access(session, admin_client, pair):
    a, b = pair
    b.email = "other@example.org"
    session.commit()
    assert b.username in admin_client.get(f"/users/merge?uids={a.id}&q=jelly").text
    assert (
        admin_client.post("/users/merge", data=review(admin_client, a, b)).status_code
        == 303
    )
    assert auth.portal_granted(a) and not auth.portal_granted(b)
    assert b.email == "other@example.org"


def test_stale_or_tampered_review(session, admin_client, pair):
    a, b = pair
    data = review(admin_client, a, b)
    assert (
        admin_client.post("/users/merge", data=dict(data, approve=999)).status_code
        == 400
    )
    assert (
        admin_client.post("/users/merge", data=dict(data, verified="")).status_code
        == 400
    )
    b.email = EMAIL
    session.commit()
    assert admin_client.post("/users/merge", data=data).status_code == 409
    assert not a.identity_id and not b.identity_id


def test_server_conflict(session, admin_client, pair):
    a, b = pair
    b.server = a.server
    b.token = "second"
    b.remote_user_id = "second"
    session.commit()
    response = admin_client.post("/users/merge", data=review(admin_client, a, b))
    assert response.status_code == 409 and "same server" in response.text
    assert a.identity_id is None and b.identity_id is None


def test_existing_automatic_group_can_be_confirmed(session, admin_client, pair):
    a, b = pair
    a.identity = b.identity = Identity(primary_email=EMAIL)
    a.identity_link_source = b.identity_link_source = "email"
    b.email = EMAIL
    session.commit()
    assert "Review existing links" in admin_client.get(f"/users/merge?uids={a.id}").text
    assert auth.portal_grant_state(a) == "stale"
    data = review(admin_client, a, b)
    assert (
        admin_client.post(
            "/users/merge", data=dict(data, approve=[a.id, b.id])
        ).status_code
        == 303
    )
    assert auth.approved_accounts(EMAIL) == [a, b]
    assert a.identity_link_source == b.identity_link_source == "manual"


def test_merge_preserves_existing_group_and_filters(session, admin_client, pair):
    a, b = pair
    a.identity = Identity(nickname="Family")
    a.identity_link_source = "manual"
    c = _user("plex", identity=a.identity, identity_link_source="invitation")
    session.add(c)
    session.commit()
    data = review(admin_client, b, c)
    assert admin_client.post("/users/merge", data=data).status_code == 303
    assert a.identity_id == b.identity_id == c.identity_id
    assert b.identity.nickname == "Family"
    assert c.identity_link_source == "invitation"
    filtered = admin_client.get(f"/users/table?server={b.server_id}").text
    assert all(u.server.name in filtered for u in (a, b, c))


def test_conflicting_approval_rolls_back_merge(session, admin_client, pair):
    a, b = pair
    b.email = EMAIL
    third = _user("jellyfin")
    session.add(third)
    session.flush()
    auth.grant_portal([third], True)
    session.commit()
    data = review(admin_client, a, b)
    r = admin_client.post("/users/merge", data=dict(data, approve=b.id))
    assert r.status_code == 409
    assert "Another approved person" in r.text
    assert not a.identity_id and not b.identity_id
    assert auth.portal_granted(a) and not auth.portal_granted(b)


def test_playback_members_cannot_be_detached(session, admin_client, pair):
    from app.playback_models import PlaybackGroup

    a, b = pair
    a.identity = b.identity = Identity()
    session.flush()
    session.add(
        PlaybackGroup(identity_id=a.identity_id, user_ids=[a.id, b.id], binding="test")
    )
    session.commit()
    data = review(admin_client, a, b, detach=b.id)
    r = admin_client.post("/users/merge", data=data)
    assert r.status_code == 409 and "playback sync" in r.text
    assert a.identity_id == b.identity_id
