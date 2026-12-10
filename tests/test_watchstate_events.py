"""Read-only live status must not start syncs or consume all request threads."""

# Imported pytest fixture is injected by parameter name.
# ruff: noqa: F811

import copy
import json
import threading

import pytest

from app.extensions import db
from app.models import MediaServer, User, WatchStateDiscovery, WatchStateLink
from app.services import watchstate, watchstate_discovery
from tests.test_watchstate import pair  # noqa: F401


@pytest.mark.parametrize("suffix", ["status", "events"])
def test_live_status_requires_admin(client, pair, suffix):
    source, _target, api = pair
    response = client.get(f"/users/{source.id}/watchstate/{suffix}")
    assert response.status_code in (302, 401, 403)
    assert api.jobs == api.writes == []


@pytest.mark.parametrize("suffix", ["status", "events"])
def test_live_status_rejects_missing_and_other_platforms(
    admin_client, session, pair, suffix
):
    other = User(
        username="other",
        token="OTHER-TOKEN",
        code="other",
        server=MediaServer(
            name="Jellyfin", server_type="jellyfin", url="http://jellyfin.invalid"
        ),
    )
    session.add(other)
    session.commit()
    other_id = other.id
    assert admin_client.get(f"/users/999999/watchstate/{suffix}").status_code == 404
    assert admin_client.get(f"/users/{other_id}/watchstate/{suffix}").status_code == 404


def test_status_snapshot_is_read_only_and_omits_credentials(
    admin_client, pair, monkeypatch
):
    source, _target, api = pair
    original = copy.deepcopy(api.configs)

    def forbidden(*_args, **_kwargs):
        pytest.fail("A status read must not call WatchState or enqueue discovery")

    monkeypatch.setattr(watchstate, "client", forbidden)
    monkeypatch.setattr(watchstate_discovery, "enqueue", forbidden)
    response = admin_client.get(f"/users/{source.id}/watchstate/status")
    assert response.status_code == 200
    data = response.get_json()
    assert {"html", "active", "needs_check", "retry_after", "version"} <= data.keys()
    assert data["needs_check"] is True
    assert "no-store" in response.headers.get("Cache-Control", "")
    body = response.get_data(as_text=True)
    for secret in (
        "WATCHSTATE-SECRET",
        "PLEX-ADMIN",
        "PLEX-TOKEN",
        "PLEX-CHILD",
        "EMBY-ADMIN",
    ):
        assert secret not in body
    assert WatchStateDiscovery.query.count() == WatchStateLink.query.count() == 0
    assert api.configs == original
    assert api.jobs == api.writes == api.patch_calls == []


def test_status_version_changes_only_when_visible_state_changes(admin_client, pair):
    source, _target, api = pair
    source_id = source.id
    path = f"/users/{source_id}/watchstate/status"
    first = admin_client.get(path).get_json()
    second = admin_client.get(path).get_json()
    assert first["version"] == second["version"]
    watchstate_discovery.enqueue(db.session.get(User, source_id))
    queued = admin_client.get(path).get_json()
    assert queued["active"] is True
    assert queued["job_active"] is False
    assert queued["needs_check"] is False
    assert queued["version"] != first["version"]
    assert api.jobs == api.writes == []


def test_snapshot_escapes_account_text(admin_client, session, pair):
    source, _target, _api = pair
    source.username = '<img src=x onerror="alert(1)">'
    session.commit()
    data = admin_client.get(f"/users/{source.id}/watchstate/status").get_json()
    assert '<img src=x onerror="alert(1)">' not in data["html"]
    assert "&lt;img" in data["html"]


def test_stream_has_proxy_headers_and_no_remote_calls(admin_client, pair, monkeypatch):
    from app.services import watchstate_events as events

    source, _target, api = pair
    source_id = source.id
    monkeypatch.setattr(events, "STREAM_SECONDS", 0)
    response = admin_client.get(f"/users/{source_id}/watchstate/events", buffered=False)
    try:
        assert response.status_code == 200
        assert response.mimetype == "text/event-stream"
        assert "no-store" in response.headers.get("Cache-Control", "")
        assert response.headers.get("X-Accel-Buffering") == "no"
        body = b"".join(response.response).decode()
        assert "event: status" in body
        payload = json.loads(body.split("data: ", 1)[1].split("\n", 1)[0])
        assert "html" in payload and "version" in payload
        assert "WATCHSTATE-SECRET" not in body and "PLEX-ADMIN" not in body
        assert api.jobs == api.writes == api.patch_calls == []
    finally:
        response.close()


def test_stream_capacity_returns_fallback_and_releases_on_disconnect(
    admin_client, pair, monkeypatch
):
    from app.services import watchstate_events as events

    source, _target, _api = pair
    source_id = source.id
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(events, "_slots", slots)
    first = admin_client.get(f"/users/{source_id}/watchstate/events", buffered=False)
    try:
        assert first.status_code == 200
        assert slots.acquire(blocking=False) is False
        second = admin_client.get(
            f"/users/{source_id}/watchstate/events", buffered=False
        )
        try:
            assert second.status_code == 503
        finally:
            second.close()
        assert (
            admin_client.get(f"/users/{source_id}/watchstate/status").status_code == 200
        )
    finally:
        first.close()
    assert slots.acquire(blocking=False) is True
    slots.release()


def test_unconsumed_stream_releases_capacity_on_response_close(
    app, admin_user, pair, monkeypatch
):
    """WSGI may close a response before its generator starts yielding."""
    from flask import session as browser_session

    from app.services import watchstate_events as events

    source, _target, _api = pair
    source_id, admin_id = source.id, admin_user.get_id()
    slots = threading.BoundedSemaphore(1)
    monkeypatch.setattr(events, "_slots", slots)
    with app.test_request_context(f"/users/{source_id}/watchstate/events"):
        browser_session["_user_id"] = admin_id
        browser_session["_fresh"] = True
        response = app.full_dispatch_request()
        assert response.status_code == 200
        assert slots.acquire(blocking=False) is False
        response.close()
        response.close()  # cleanup callbacks must be safe to call more than once
    assert slots.acquire(blocking=False) is True
    slots.release()


class StreamClock:
    def __init__(self):
        self.elapsed = 0

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.elapsed += seconds


def test_stream_heartbeats_without_repeated_status_and_renews_bounded_lease(
    app, monkeypatch
):
    from app.services import watchstate_events as events

    initial = {"active": True, "version": "unchanged", "html": "safe"}
    clock = StreamClock()
    monkeypatch.setattr(events, "time", clock)
    monkeypatch.setattr(events, "STREAM_SECONDS", 6)
    monkeypatch.setattr(events, "snapshot", lambda _db_id: dict(initial))
    with app.app_context():
        db.session.execute(db.text("SELECT 1"))
        chunks = []
        for chunk in events.stream(123, initial):
            assert not db.session.registry.has(), "No ORM session may survive a yield"
            chunks.append(chunk)
    body = "".join(chunks)
    assert body.count("event: status") == 1
    assert ": heartbeat" in body
    assert body.endswith("event: renew\ndata: {}\n\n")
    assert clock.elapsed == 6


def test_stream_pushes_completed_state_and_stops_without_renew(app, monkeypatch):
    from app.services import watchstate_events as events

    initial = {"active": True, "version": "running", "html": "running"}
    terminal = {"active": False, "version": "complete", "html": "finished"}
    clock = StreamClock()
    monkeypatch.setattr(events, "time", clock)
    monkeypatch.setattr(events, "snapshot", lambda _db_id: terminal)
    with app.app_context():
        chunks = list(events.stream(123, initial))
    assert len(chunks) == 2
    assert '"version": "complete"' in chunks[-1]
    assert all("event: renew" not in chunk for chunk in chunks)
    assert clock.elapsed == events.POLL_SECONDS


def test_snapshot_releases_orm_session_even_when_rendering_fails(app, monkeypatch):
    from app.services import watchstate_events as events

    def fail(_db_id):
        db.session.execute(db.text("SELECT 1"))
        raise RuntimeError("controlled test failure")

    monkeypatch.setattr(events, "page_context", fail)
    with app.app_context():
        with pytest.raises(RuntimeError, match="controlled test failure"):
            events.snapshot(123)
        assert not db.session.registry.has()


def test_snapshot_separates_pending_sync_from_match_discovery(admin_client, pair):
    source, target, api = pair
    source_id = source.id
    watchstate.queue_pair(source, target, "copy")
    data = admin_client.get(f"/users/{source_id}/watchstate/status").get_json()
    assert data["active"] is True
    assert data["job_active"] is True
    assert data["needs_check"] is True
    assert api.jobs == api.writes == []
