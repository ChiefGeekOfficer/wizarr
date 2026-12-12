"""Admin forms only queue worker jobs and always revalidate the person."""

import re

import pytest

from app.extensions import db
from app.models import Identity, MediaServer, User
from app.playback_models import PlaybackChange, PlaybackGroup
from app.services.playback_sync import create_group

BASE = "/playback-sync"


@pytest.fixture
def playback_people(session):
    person = Identity(primary_username="Aunt Jane")
    accounts = []
    for index, platform in enumerate(("plex", "emby", "jellyfin"), start=1):
        server = MediaServer(
            name="Family " + platform.capitalize(),
            server_type=platform,
            url=f"https://{platform}.invalid",
            api_key="PRIVATE-KEY",
        )
        user = User(
            username=f"jane{index}",
            token="PRIVATE-PLEX" if platform == "plex" else f"member{index}",
            code="existing",
            remote_user_id="123" if platform == "plex" else f"member{index}",
            identity=person,
            identity_link_source="manual",
            server=server,
            email="jane@example.com",
            notes="PRIVATE-NOTES",
        )
        accounts.append(user)
    session.add_all(accounts)
    session.commit()
    yield accounts
    session.rollback()
    PlaybackChange.query.delete()
    PlaybackGroup.query.delete()
    session.commit()


def preview_ready(group):
    # Stand in for one completed worker pass. No media servers are contacted.
    group.status = "preview"
    group.signature = "PRIVATE-SIGNATURE"
    group.message = "Review proposed changes before applying."
    group.counts = {"pending": 2, "matched": 18, "deferred": 1, "skipped": 3}
    group.preview = [
        {
            "title": "The Lighthouse",
            "state": "pending",
            "message": "Watched on Plex.",
            "changes": ["Family Emby · Mark watched", "Family Jellyfin · Mark watched"],
        },
        {
            "title": "The Long Way Home",
            "state": "deferred",
            "message": "Playback in progress.",
            "changes": [],
        },
    ]
    db.session.commit()


def test_admin_only(client, playback_people):
    for path in ("", "/new", "/1"):
        assert client.get(BASE + path).status_code in (302, 401, 403)
    assert client.post(BASE + "/new").status_code in (302, 401, 403)


def test_setup_filters_and_validates_identity(admin_client, playback_people, session):
    first, second, third = playback_people
    third.identity_link_source = "email"
    session.commit()
    options = admin_client.get(BASE)
    assert "Aunt Jane" in options.text and "PRIVATE" not in options.text
    path = BASE + "/new"
    data = {
        "identity_id": first.identity_id,
        "user_ids": [first.id, third.id],
        "minutes": 5,
    }
    page = admin_client.get(path, query_string={"identity_id": first.identity_id}).text
    assert "jane3" in page and "confirm_pair" in page
    assert (
        "Confirm that the selected accounts" in admin_client.post(path, data=data).text
    )
    assert third.identity_link_source == "email"
    for ids in (
        [first.id, first.id],
        [first.id, second.id, "bad"],
    ):
        data["user_ids"] = ids
        assert "Choose two or three eligible" in admin_client.post(path, data=data).text
    data["user_ids"] = [first.id, second.id]
    data["minutes"] = 4
    assert "between 5 and 1440" in admin_client.post(path, data=data).text
    assert PlaybackGroup.query.count() == 0
    data["minutes"] = 10
    response = admin_client.post(path, data=data, follow_redirects=True)
    group = PlaybackGroup.query.one()
    assert "PRIVATE" not in response.text and "Preview queued" in response.text
    assert group.interval_minutes == 10
    assert not (group.enabled or group.sync_resume or group.sync_unwatched)


def test_review_confirmation_and_stale_revision(admin_client, playback_people, session):
    group = create_group(playback_people)
    preview_ready(group)
    path = f"{BASE}/{group.id}"
    fragment = admin_client.get(path, headers={"HX-Request": "true"})
    assert "The Lighthouse" in fragment.text and "PRIVATE" not in fragment.text
    assert (
        "<html" not in fragment.text and "no-store" in fragment.headers["Cache-Control"]
    )
    data = {"action": "approve", "revision": group.revision}
    assert "Confirm this action" in admin_client.post(path, data=data).text
    data["confirm"] = "yes"
    assert admin_client.post(path, data=data).status_code == 303
    assert "This sync has changed" in admin_client.post(path, data=data).text
    session.expire_all()
    assert group.status == "queued" and group.task == "apply"


def test_schedule_controls_undo_and_removal(admin_client, playback_people, session):
    group = create_group(playback_people)
    group.status = "idle"
    group.approved = True
    item = PlaybackChange(
        group_id=group.id,
        user_id=playback_people[0].id,
        item_id="m1",
        media_key="abc",
        title="A Film",
        status="verified",
        reversible=True,
        before={"watched": False, "progress_ms": 83000},
        after={"watched": True, "progress_ms": 0},
    )
    session.add(item)
    session.commit()
    path = f"{BASE}/{group.id}"
    assert "0:01:23" in admin_client.get(path).text

    def submit(name, **options):
        session.expire_all()
        data = {"action": name, "revision": group.revision, "confirm": "yes", **options}
        return admin_client.post(path, data=data)

    for action in ("enable", "sync", "pause"):
        assert submit(action).status_code == 303
    assert submit("rollback", change_id=item.id + 100).status_code == 404
    assert submit("rollback", change_id=item.id).status_code == 303
    session.expire_all()
    assert group.task == "rollback" and not group.enabled
    group.status = "idle"
    group.user_paused = True
    session.commit()
    assert "Paused by user" in admin_client.get(path).text
    assert "Confirm this action" in submit("remove", confirm="no").text
    assert submit("remove").status_code == 303
    assert PlaybackGroup.query.count() == 0


def test_bulk_preview_is_paged_and_polling_omits_it(
    admin_client, playback_people, session
):
    group = create_group(playback_people)
    preview_ready(group)
    group.preview = [dict(group.preview[0], title=f"Title {i:03}") for i in range(51)]
    session.commit()
    path = f"{BASE}/{group.id}"
    first = admin_client.get(path).text
    assert "Title 049" in first and "Title 050" not in first
    last = admin_client.get(path + "?review=2").text
    assert "Page 2 of 2" in last and "Title 050" in last
    group.status = "running"
    session.commit()
    assert (
        "Title 000" not in admin_client.get(path, headers={"HX-Request": "true"}).text
    )


def _suggested(admin_client, users, session):
    for user in users:
        user.identity_link_source = "email"
    session.commit()
    identity = users[0].identity_id
    assert "Aunt Jane" in admin_client.get(BASE).text
    page = admin_client.get(f"{BASE}/new?identity_id={identity}").text
    assert "PRIVATE" not in page
    token = re.search(r'name="pairing_token"\s+value="([^"]+)"', page)[1]
    return {
        "identity_id": identity,
        "user_ids": [u.id for u in users[:2]],
        "minutes": 5,
        "confirm_pair": "yes",
        "pairing_token": token,
    }


def test_confirm_email_pair_in_place(admin_client, playback_people, session):
    first, second, other = playback_people
    data = _suggested(admin_client, playback_people, session)
    response = admin_client.post(BASE + "/new", data=data)
    assert response.status_code == 303
    assert first.identity_link_source == second.identity_link_source == "manual"
    assert other.identity_link_source == "email"
    group = PlaybackGroup.query.one()
    assert set(group.user_ids) == {first.id, second.id}
    assert group.task == "preview" and not group.approved and not group.enabled
    assert admin_client.post(BASE + "/new", data=data).location == response.location
    assert PlaybackGroup.query.count() == 1


@pytest.mark.parametrize("change", ["tamper", "rename", "other", "missing", "invalid"])
def test_confirmation_is_bound_to_reviewed_accounts(
    admin_client, playback_people, session, change
):
    data = _suggested(admin_client, playback_people, session)
    user = playback_people[0]
    if change == "tamper":
        data["pairing_token"] += "extra"
    elif change == "rename":
        user.username = "reassigned"
    elif change == "other":
        user.identity = Identity(primary_username="Elsewhere")
    elif change == "missing":
        data.pop("pairing_token")
    else:
        data["minutes"] = 0
    session.commit()
    assert admin_client.post(BASE + "/new", data=data).status_code == 200
    assert PlaybackGroup.query.count() == 0
    assert all(u.identity_link_source == "email" for u in playback_people)


def test_reasons_and_refresh_stay_on_setup(
    admin_client, playback_people, session, monkeypatch
):
    first, second, third = playback_people
    first.remote_user_id = None
    second.is_disabled = True
    third.is_admin = True
    session.commit()
    path = f"{BASE}/new?identity_id={first.identity_id}"
    html = admin_client.get(path).text
    assert "Missing server user ID" in html and "Account disabled" in html
    assert "Administrator accounts" in html and "Prepare preview" not in html
    assert "PRIVATE" not in html
    seen = []

    def sync(server, force):
        assert force
        seen.append(server.id)
        return server.id != first.server_id

    monkeypatch.setattr("app.blueprints.playback_sync.sync_users", sync)
    result = admin_client.post(
        f"{BASE}/{first.identity_id}/refresh", follow_redirects=True
    )
    assert "Could not confirm" in result.text
    assert sorted(seen) == sorted(u.server_id for u in playback_people)
    assert PlaybackGroup.query.count() == 0


def test_list_updates_and_cancel_before_claim(admin_client, playback_people, session):
    group = create_group(playback_people)
    fragment = admin_client.get(
        BASE + "?partial=groups", headers={"HX-Request": "true"}
    ).text
    assert 'id="playback-groups"' in fragment and 'id="playback-person"' not in fragment
    path = f"{BASE}/{group.id}"
    data = {"action": "cancel", "revision": group.revision}
    assert "Confirm this action" in admin_client.post(path, data=data).text
    assert group.status == "queued"
    assert admin_client.post(path, data=dict(data, confirm="yes")).status_code == 303
    assert group.status == "idle" and not group.approved
