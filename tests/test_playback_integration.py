"""Integration points for the recurring native sync and the existing portal."""

import time
from datetime import timedelta

import pytest

from app.models import Identity, MediaServer, User
from app.native_models import NativeMigrationJob, utcnow
from app.services import playback_sync, portal_auth
from app.tasks import playback_sync as worker
from tests.test_scheduler_jobs import _registered_jobs


@pytest.fixture
def ready(session):
    person = Identity(primary_username="Lee")
    users = [
        User(
            username="Lee",
            identity=person,
            identity_link_source="manual",
            token=kind,
            code="from-invite",
            remote_user_id=kind,
            remote_server_id=f"{kind}-server",
            email="lee@example.com",
            server=MediaServer(
                name=kind,
                server_type=kind,
                url=f"https://{kind}.example.com",
                api_key="test",
            ),
        )
        for kind in ("plex", "emby", "jellyfin")
    ]
    session.add_all(users)
    session.commit()
    group = playback_sync.create_group(users)
    group.status = "idle"
    group.enabled = group.approved = True
    group.last_success = utcnow() - timedelta(minutes=2)
    group.next_run = utcnow() + timedelta(minutes=3)
    session.commit()
    return group, users


def test_shared_dispatch_skips_in_flight_migrations(app, ready, session, monkeypatch):
    group, users = ready
    jobs, _ = _registered_jobs(app)
    job = jobs["native_migration_pending"]
    assert job["func"] is worker.process_pending and job["max_instances"] == 1
    existing = NativeMigrationJob(
        source_user_id=users[0].id,
        target_user_id=users[1].id,
        identity_id=group.identity_id,
        state="applying",
        source_ref={},
        target_ref={},
        source_config="src",
        target_config="dst",
        lease_until=utcnow() + timedelta(minutes=1),
    )
    session.add(existing)
    group.next_run = utcnow()
    session.commit()
    calls = []
    monkeypatch.setattr(playback_sync, "process_group", calls.append, raising=False)
    job["func"](app)
    assert not calls
    existing.state = "completed"
    session.commit()
    job["func"](app)
    assert calls == [group.id]


def test_worker_error_isolated_and_private(app, ready, monkeypatch, caplog):
    group, _ = ready

    def fail(_):
        raise ValueError("private upstream credentials")

    monkeypatch.setattr(playback_sync, "due_ids", lambda: [group.id])
    monkeypatch.setattr(playback_sync, "process_group", fail, raising=False)
    worker.process_pending(app)
    assert "private upstream" not in caplog.text


def test_notification_can_only_expedite_eligible_groups(
    app, ready, client, session, monkeypatch
):
    group, _ = ready
    path = "/api/playback-sync/notify"
    headers = {"X-Wizarr-Playback-Key": "k" * 40}
    monkeypatch.setitem(app.config, "PLAYBACK_SYNC_WEBHOOK_KEY", "")
    assert client.post(path, headers=headers).status_code == 403
    monkeypatch.setitem(app.config, "PLAYBACK_SYNC_WEBHOOK_KEY", "k" * 40)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert (
        client.post(path, headers={"X-Wizarr-Playback-Key": "invalid"}).status_code
        == 400
    )
    next_run = group.next_run
    for field, value in (
        ("user_paused", True),
        ("enabled", False),
        ("approved", False),
        ("status", "error"),
        ("last_success", utcnow()),
    ):
        old = getattr(group, field)
        setattr(group, field, value)
        session.commit()
        assert client.post(path, headers=headers).status_code == 202
        assert group.next_run == next_run
        setattr(group, field, old)
    session.commit()
    assert (
        client.post(
            path, headers=headers, json={"user_id": 300, "watched": True}
        ).status_code
        == 202
    )
    assert group.next_run <= utcnow()
    assert group.status == "idle" and not group.baseline
    with client.session_transaction() as state:
        state["portal"] = {"email": "anything"}
    assert client.post(path, headers=headers).status_code == 400


def test_portal_control_requires_all_native_members_and_current_approval(
    client, session, ready, monkeypatch
):
    group, users = ready
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)

    def login(accounts):
        portal_auth.grant_portal(accounts, True)
        session.commit()
        with client.session_transaction() as state:
            state["portal"] = {
                "email": accounts[0].email,
                "binding": portal_auth.account_binding(accounts),
                "expires": time.time() + 600,
            }

    def action(name, group_id=None):
        return client.post(
            "/account/playback",
            data={
                "group_id": group_id or group.id,
                "revision": group.revision,
                "action": name,
            },
        )

    login(users[1:2])
    assert action("pause").status_code == 403
    login(users[1:])
    assert b"Check watch history now" in client.get("/account").data
    assert action("pause", group.id + 1).status_code == 403
    assert action("check").status_code == 303
    assert group.next_run <= utcnow()
    assert action("pause").status_code == 303
    assert group.user_paused and not group.next_run
    assert action("resume").status_code == 303
    assert not group.user_paused and group.next_run
    users[0].remote_user_id = "reassigned"
    session.commit()
    assert action("check").status_code == 403


def test_three_servers_through_admin_worker_and_http(
    app, session, admin_client, monkeypatch
):
    """Only the HTTP boundary is simulated, including account-specific Plex tokens."""
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    import requests

    from app.playback_models import PlaybackChange, PlaybackGroup
    from tests.test_playback_adapters import ADMIN, Library

    libraries = {kind: Library(kind) for kind in ("plex", "emby", "jellyfin")}
    owner = SimpleNamespace(id=99, users=lambda: [SimpleNamespace(id=42)])
    monkeypatch.setattr("app.services.media.plex._get_plex_account", lambda _key: owner)

    def dispatch(_session, method, url, **kwargs):
        host = urlsplit(url).netloc
        kind = host.split(".")[0]
        return libraries[kind].request(
            method, url.replace(f"{kind}.example.com", "home.test"), **kwargs
        )

    monkeypatch.setattr(requests.Session, "request", dispatch)
    person = Identity(primary_username="Kim")
    users = [
        User(
            username="Kim",
            identity=person,
            identity_link_source="manual",
            code="member",
            token="42",
            remote_user_id="42",
            remote_server_id="server",
            server=MediaServer(
                name=kind,
                server_type=kind,
                url=f"https://{kind}.example.com",
                api_key=ADMIN,
            ),
        )
        for kind in libraries
    ]
    session.add_all(users)
    session.commit()
    result = admin_client.post(
        "/playback-sync/new",
        data={
            "identity_id": person.id,
            "user_ids": [u.id for u in users],
            "minutes": 5,
            "sync_resume": "yes",
            "sync_unwatched": "yes",
        },
    )
    assert result.status_code == 303
    group = PlaybackGroup.query.filter_by(identity_id=person.id).one()

    def post(action):
        assert (
            admin_client.post(
                result.location,
                data={"action": action, "revision": group.revision, "confirm": "yes"},
            ).status_code
            == 303
        )

    def run(status="idle"):
        worker.process_pending(app)
        session.expire_all()
        assert group.status == status, group.message

    libraries["plex"].offset = 600000
    run("preview")
    assert group.counts["pending"] == 2 and not any(
        lib.writes for lib in libraries.values()
    )
    post("approve")
    run()
    assert {lib.offset for lib in libraries.values()} == {600000}
    libraries["emby"].watched = True
    libraries["emby"].offset = 0
    post("enable")
    run()
    assert all(lib.watched for lib in libraries.values())
    libraries["jellyfin"].watched = False
    post("sync")
    run()
    assert not any(lib.watched for lib in libraries.values())
    post("sync")
    run()
    assert group.counts["pending"] == group.counts["verified"] == 0
    assert sum(len(lib.writes) for lib in libraries.values()) == 6
    assert (
        PlaybackChange.query.filter_by(group_id=group.id, status="verified").count()
        == 6
    )
