"""Retired WatchState settings cannot reactivate UI, jobs, or invitation hooks."""

import threading
from unittest.mock import Mock

import pytest

from app.extensions import register_scheduled_jobs
from app.models import Invitation, Settings, WatchStateLink
from app.services import status_streams, watchstate
from app.services.invites import create_invite
from tests.test_native_migration import accounts  # noqa: F401
from tests.test_scheduler_jobs import FakeScheduler


@pytest.fixture
def archived_settings(session, monkeypatch):
    saved = {
        "watchstate_enabled": "true",
        "watchstate_auto_invites": "true",
        "watchstate_invitation_default": "two_way",
        "watchstate_url": "http://retired-service.invalid",
        "watchstate_api_key": "PRIVATE-ARCHIVED-CREDENTIAL",
    }
    session.add_all(Settings(key=key, value=value) for key, value in saved.items())
    session.commit()
    network = Mock(side_effect=AssertionError("Retired integration must not run"))
    monkeypatch.setattr(watchstate, "client", network)
    monkeypatch.setattr(watchstate, "snapshot_invitation", network)
    return saved, network


@pytest.mark.parametrize(
    "path",
    [
        "/settings/watchstate",
        "/users/1/watchstate",
        "/users/1/watchstate/status",
        "/users/1/watchstate/events",
        "/users/1/watchstate/discover",
    ],
)
@pytest.mark.parametrize("method", ["get", "post"])
def test_retired_http_endpoints_are_not_registered(
    app, admin_client, archived_settings, path, method
):
    assert not any(
        rule.endpoint.startswith("watchstate.") for rule in app.url_map.iter_rules()
    )
    response = getattr(admin_client, method)(path, data={"action": "two_way"})
    assert response.status_code == 404
    assert "PRIVATE-ARCHIVED" not in response.text
    archived_settings[1].assert_not_called()


def test_saved_enabled_setting_cannot_schedule_retired_worker(app, archived_settings):
    scheduler = FakeScheduler()
    register_scheduled_jobs(app, scheduler)
    assert "watchstate_pending" not in scheduler.jobs
    assert "native_migration_pending" in scheduler.jobs
    assert all(
        "watchstate" not in job["func"].__module__ for job in scheduler.jobs.values()
    )
    archived_settings[1].assert_not_called()


def test_stale_invitation_fields_cannot_enable_retired_matching(
    accounts,  # noqa: F811
    archived_settings,
):
    source, target, _ = accounts
    invitation = create_invite(
        {
            "code": "RETIRED01",
            "_creation_key": "retirement-fixture-action",
            "server_ids": [str(target.server_id)],
            "watchstate_mode": "two_way",
            "watchstate_source_email": source.email,
            "recipient_email": "family@example.com",
        },
        source_user_id=source.id,
        source_invite_key="retirement-fixture-request",
    )
    assert invitation.watchstate_mode is None
    assert invitation.watchstate_source_email is None
    assert invitation.source_user_id == source.id
    assert WatchStateLink.query.count() == 0
    archived_settings[1].assert_not_called()
    assert {
        s.key: s.value for s in Settings.query.filter(Settings.key.like("watchstate_%"))
    } == archived_settings[0]


def test_existing_invitation_metadata_and_settings_are_not_erased(
    session, archived_settings
):
    old = Invitation(
        code="ARCHIVED01",
        watchstate_mode="two_way",
        watchstate_source_email="family@example.test",
    )
    session.add(old)
    session.commit()
    assert session.get(Invitation, old.id).watchstate_mode == "two_way"
    assert archived_settings[0]["watchstate_enabled"] == "true"
    archived_settings[1].assert_not_called()


def test_native_sse_capacity_is_independent_and_release_is_idempotent(monkeypatch):
    from app.blueprints.native_migration import routes

    assert routes.acquire is status_streams.acquire
    monkeypatch.setattr(status_streams, "_slots", threading.BoundedSemaphore(1))
    release = status_streams.acquire()
    assert release is not None
    assert status_streams.acquire() is None
    release()
    release()
    second = status_streams.acquire()
    assert second is not None
    second()
