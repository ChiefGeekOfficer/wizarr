"""Admin-only native migration with exact synthetic media accounts and real jobs."""

import copy

import pytest

from app.models import MediaServer, User
from app.native_models import NativeMigrationJob
from app.services import native_migration as migration


def media_item(item_id, *, watched, provider="tt1000001", title="Example Movie"):
    return {
        "id": item_id,
        "title": title,
        "kind": "movie",
        "providers": {"imdb": provider},
        "series_providers": {},
        "season": None,
        "episode": None,
        "watched": watched,
        "progress_ms": 0,
        "playing": False,
        "edition": "",
        "unsupported": False,
        "multi_episode": False,
    }


class FakeNativeAccount:
    """Keep mutations in memory while exercising the production journal worker."""

    def __init__(self, user, items, writes):
        self.ref = {
            "server_id": f"server-{user.server_id}",
            "user_id": user.remote_user_id,
        }
        self.items, self.writes = items, writes

    def snapshot(self):
        return copy.deepcopy(list(self.items.values()))

    def item_state(self, item_id):
        return copy.deepcopy(self.items[item_id])

    def mark_watched(self, item_id):
        self.writes.append((dict(self.ref), item_id))
        self.items[item_id]["watched"] = True

    def close(self):
        pass


def install_fake_accounts(monkeypatch, source, target):
    stores = {
        source.id: {"source-movie": media_item("source-movie", watched=True)},
        target.id: {"target-movie": media_item("target-movie", watched=False)},
    }
    writes = []
    monkeypatch.setattr(
        migration,
        "open_account",
        lambda user: FakeNativeAccount(user, stores[user.id], writes),
    )
    return stores, writes


@pytest.fixture
def native_pair(session, monkeypatch):
    source_server = MediaServer(
        name="Example Plex",
        server_type="plex",
        url="http://plex.invalid",
        api_key="PRIVATE-PLEX-KEY",
    )
    target_server = MediaServer(
        name="Example Emby",
        server_type="emby",
        url="http://emby.invalid",
        api_key="PRIVATE-TARGET-KEY",
    )
    source = User(
        username="Example Viewer",
        email="source@example.test",
        token="PRIVATE-USER-TOKEN",
        code="old",
        server=source_server,
        remote_user_id="42",
    )
    target = User(
        username="Viewer Elsewhere",
        email="different@example.test",
        token="target-account",
        code="old",
        server=target_server,
        remote_user_id="target-account",
    )
    session.add_all([source, target])
    session.commit()
    stores, writes = install_fake_accounts(monkeypatch, source, target)
    return source, target, stores, writes


def preview(client, source, target):
    return client.post(
        f"/users/{source.id}/migration",
        data={"action": "preview", "target_id": target.id, "same_person": "yes"},
    )


@pytest.mark.parametrize("platform", ["emby", "jellyfin"])
def test_preview_apply_works_without_watchstate_and_saves_different_email_person(
    admin_client, native_pair, session, platform
):
    source, target, _stores, writes = native_pair
    target.server.server_type = platform
    session.commit()
    response = preview(admin_client, source, target)
    assert response.status_code == 302
    session.expire_all()
    assert source.identity_id == target.identity_id
    assert source.identity_link_source == target.identity_link_source == "manual"
    assert source.email != target.email
    job = NativeMigrationJob.query.one()
    assert job.state == "preparing" and not writes
    migration.process_job(job.id)
    session.expire_all()
    assert job.state == "preview" and not writes
    page = admin_client.get(f"/users/{source.id}/migration")
    assert (
        b"Prepare preview" in page.data and b"Copy eligible watched states" in page.data
    )
    assert b"People sign in directly to their media servers" in page.data
    assert b"PRIVATE-" not in page.data
    denied = admin_client.post(
        f"/users/{source.id}/migration", data={"action": "apply", "job_id": job.id}
    )
    assert b"Confirm other watch-history sync tools" in denied.data and not writes
    response = admin_client.post(
        f"/users/{source.id}/migration",
        data={"action": "apply", "job_id": job.id, "other_sync_paused": "yes"},
    )
    assert response.status_code == 302 and not writes
    migration.process_job(job.id)
    session.expire_all()
    assert job.state == "completed"
    assert writes == [
        (
            {
                "server_id": f"server-{target.server_id}",
                "user_id": target.remote_user_id,
            },
            "target-movie",
        )
    ]
    status = admin_client.get(f"/users/{source.id}/migration/status")
    assert status.json["active"] is False
    assert f"Marked watched in {platform.title()}" in status.json["html"]
    assert "Finished" in status.json["html"]
    assert "no-store" in status.headers["Cache-Control"]


@pytest.mark.parametrize("suffix", ["", "/status", "/events"])
def test_native_routes_require_admin_session(client, native_pair, suffix):
    source, target, _stores, writes = native_pair
    response = client.get(f"/users/{source.id}/migration{suffix}")
    assert response.status_code in (302, 401)
    assert b"PRIVATE-" not in response.data
    assert preview(client, source, target).status_code in (302, 401)
    assert NativeMigrationJob.query.count() == 0 and not writes


@pytest.mark.parametrize("action", ["preview", "apply", "resume", "discard", "recheck"])
def test_every_native_write_requires_csrf(
    app, admin_client, native_pair, monkeypatch, action
):
    source, target, _stores, writes = native_pair
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    response = admin_client.post(
        f"/users/{source.id}/migration",
        data={
            "action": action,
            "target_id": target.id,
            "same_person": "yes",
            "job_id": 1,
            "other_sync_paused": "yes",
        },
    )
    assert response.status_code == 400
    assert NativeMigrationJob.query.count() == 0 and not writes


def test_preview_requires_explicit_person_confirmation(admin_client, native_pair):
    source, target, _stores, writes = native_pair
    response = admin_client.post(
        f"/users/{source.id}/migration",
        data={"action": "preview", "target_id": target.id},
    )
    assert b"Confirm these accounts belong to the same person" in response.data
    assert NativeMigrationJob.query.count() == 0 and not writes
    assert source.identity_id is None and target.identity_id is None


@pytest.mark.parametrize("action", ["apply", "resume", "discard", "recheck"])
def test_job_mutations_are_scoped_to_route_account(
    admin_client, native_pair, session, action
):
    source, target, _stores, writes = native_pair
    assert preview(admin_client, source, target).status_code == 302
    job = NativeMigrationJob.query.one()
    stranger = User(
        username="Other Viewer", token="other-id", code="old", server=target.server
    )
    session.add(stranger)
    session.commit()
    response = admin_client.post(
        f"/users/{stranger.id}/migration",
        data={"action": action, "job_id": job.id, "other_sync_paused": "yes"},
    )
    assert response.status_code == 404 and not writes
    status = admin_client.get(f"/users/{stranger.id}/migration/status")
    assert "Reading both libraries" not in status.json["html"]


def test_failed_group_merge_never_queues_native_work(
    admin_client, native_pair, monkeypatch
):
    from app.blueprints.native_migration import routes

    source, target, _stores, writes = native_pair
    from app.services.identity_linking import link_user_accounts

    assert link_user_accounts([source.id, target.id])
    monkeypatch.setattr(routes, "link_user_accounts", lambda *_: False)
    response = preview(admin_client, source, target)
    assert response.status_code in (200, 400)
    assert NativeMigrationJob.query.count() == 0 and not writes


def test_terminal_sse_snapshot_is_account_scoped_and_closes(admin_client, native_pair):
    source, target, _stores, writes = native_pair
    assert preview(admin_client, source, target).status_code == 302
    job = NativeMigrationJob.query.one()
    migration.process_job(job.id)
    response = admin_client.get(f"/users/{source.id}/migration/events")
    assert response.status_code == 200
    assert response.mimetype == "text/event-stream"
    assert b"event: status" in response.data and b'"active": false' in response.data
    assert b"PRIVATE-" not in response.data and not writes


def test_status_bounds_item_rows_but_counts_entire_migration(
    admin_client, native_pair, session
):
    from app.native_models import NativeMigrationItem

    source, target, _stores, writes = native_pair
    assert preview(admin_client, source, target).status_code == 302
    job = NativeMigrationJob.query.one()
    job.state = "completed"
    job.active_key = None
    session.add_all(
        NativeMigrationItem(
            job_id=job.id,
            source_id=f"item-{index}",
            title=f"Synthetic title {index}",
            kind="movie",
            source_fingerprint={},
            state="verified",
        )
        for index in range(125)
    )
    session.commit()
    payload = admin_client.get(f"/users/{source.id}/migration/status").json
    assert payload["html"].count("<li ") == 100
    assert "Synthetic title 99" in payload["html"]
    assert "Synthetic title 100" not in payload["html"]
    assert "(125)" in payload["html"]
    assert "Counts include every item" in payload["html"]
    assert not payload["active"] and not writes


def test_status_displays_only_latest_five_jobs(admin_client, native_pair, session):
    from datetime import timedelta

    from app.native_models import utcnow

    source, target, _stores, writes = native_pair
    assert preview(admin_client, source, target).status_code == 302
    original = NativeMigrationJob.query.one()
    original.state = "completed"
    original.active_key = None
    original.message = "Oldest hidden migration"
    original.created_at = utcnow() - timedelta(days=10)
    session.add_all(
        NativeMigrationJob(
            source_user_id=source.id,
            target_user_id=target.id,
            identity_id=original.identity_id,
            source_ref=original.source_ref,
            target_ref=original.target_ref,
            source_config=original.source_config,
            target_config=original.target_config,
            state="completed",
            message=f"Recent migration {index}",
            created_at=utcnow() - timedelta(days=index),
        )
        for index in range(5)
    )
    session.commit()
    payload = admin_client.get(f"/users/{source.id}/migration/status").json
    assert "Oldest hidden migration" not in payload["html"]
    for index in range(5):
        assert f"Recent migration {index}" in payload["html"]
    assert not writes


@pytest.mark.parametrize("platform", ["emby", "jellyfin"])
@pytest.mark.parametrize("saved_id", [False, True])
def test_legacy_hyphenated_account_uuid_survives_verified_migration(
    admin_client, native_pair, session, monkeypatch, platform, saved_id
):
    source, target, stores, writes = native_pair
    legacy = "AA112233-4455-6677-8899-AABBCCDDEEFF"
    canonical = "aa112233445566778899aabbccddeeff"
    target.server.server_type = platform
    target.token = legacy
    target.remote_user_id = legacy if saved_id else None
    session.commit()

    def open_account(user):
        adapter = FakeNativeAccount(user, stores[user.id], writes)
        if user.id == target.id:
            adapter.ref["user_id"] = canonical
        return adapter

    monkeypatch.setattr(migration, "open_account", open_account)
    assert preview(admin_client, source, target).status_code == 302
    job = NativeMigrationJob.query.one()
    migration.process_job(job.id)
    session.refresh(job)
    assert job.state == "preview"
    migration.approve(job)
    migration.process_job(job.id)
    session.refresh(job)
    assert job.state == "completed"
    assert writes[0][0]["user_id"] == canonical


@pytest.mark.parametrize(
    ("ordinary_state", "review_state"),
    [("pending", "ambiguous"), ("ambiguous", "uncertain")],
)
def test_preview_details_prioritize_metadata_conflicts_beyond_first_hundred(
    admin_client, native_pair, session, ordinary_state, review_state
):
    from app.native_models import NativeMigrationItem

    source, target, _stores, _writes = native_pair
    preview(admin_client, source, target)
    job = NativeMigrationJob.query.one()
    migration.process_job(job.id)
    for index in range(105):
        session.add(
            NativeMigrationItem(
                job_id=job.id,
                source_id=f"extra-{index}",
                title=f"Ordinary item {index}",
                kind="movie",
                source_fingerprint={},
                state=ordinary_state,
            )
        )
    session.add(
        NativeMigrationItem(
            job_id=job.id,
            source_id="metadata-conflict",
            title="Example conflicting movie",
            kind="movie",
            source_fingerprint={},
            state=review_state,
            message="Conflicting provider IDs; review this item's metadata.",
        )
    )
    session.commit()
    response = admin_client.get(f"/users/{source.id}/migration")
    assert response.status_code == 200
    assert b"Example conflicting movie" in response.data
    assert b"Conflicting provider IDs" in response.data


def test_account_probe_does_not_render_unrecognized_adapter_error(
    admin_client, native_pair, monkeypatch
):
    from app.services.native_media_state import NativeStateError

    source, target, _stores, writes = native_pair

    def fail(_user):
        raise NativeStateError("PRIVATE-TOKEN remote.example.test?token=SECRET")

    monkeypatch.setattr(migration, "open_account", fail)
    response = preview(admin_client, source, target)
    assert response.status_code == 200
    assert b"PRIVATE-TOKEN" not in response.data
    assert b"SECRET" not in response.data
    assert not writes
    assert NativeMigrationJob.query.count() == 0


def test_resume_requires_confirmation_and_keeps_same_job(
    admin_client, native_pair, session
):
    source, target, _stores, writes = native_pair
    assert preview(admin_client, source, target).status_code == 302
    job = NativeMigrationJob.query.one()
    migration.process_job(job.id)
    job.state = "review"
    session.commit()
    path = f"/users/{source.id}/migration"
    response = admin_client.get(path)
    assert b"Resume remaining copy" in response.data
    response = admin_client.post(path, data={"action": "resume", "job_id": job.id})
    assert b"Confirm other watch-history sync tools" in response.data
    session.refresh(job)
    assert job.state == "review" and not writes
    response = admin_client.post(
        path, data={"action": "resume", "job_id": job.id, "other_sync_paused": "yes"}
    )
    assert response.status_code == 302 and not writes
    session.refresh(job)
    assert job.state == "queued" and NativeMigrationJob.query.count() == 1
    migration.process_job(job.id)
    session.refresh(job)
    assert job.state == "completed" and len(writes) == 1


def test_expired_review_explains_why_resume_is_unavailable(
    admin_client, native_pair, session
):
    from datetime import timedelta

    from app.native_models import utcnow

    source, target, _stores, writes = native_pair
    preview(admin_client, source, target)
    job = NativeMigrationJob.query.one()
    migration.process_job(job.id)
    job.state = "review"
    job.preview_at = utcnow() - timedelta(hours=25)
    session.commit()
    path = f"/users/{source.id}/migration"
    response = admin_client.get(path)
    assert b"Resume remaining copy" not in response.data
    assert b"older than 24 hours" in response.data
    response = admin_client.post(
        path, data={"action": "resume", "job_id": job.id, "other_sync_paused": "yes"}
    )
    assert b"older than 24 hours" in response.data
    session.refresh(job)
    assert job.state == "review" and not writes
