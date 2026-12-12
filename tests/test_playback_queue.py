"""Scheduling, queue visibility and interruption handling for native playback."""

from datetime import timedelta

import pytest
from sqlalchemy import inspect

from app.extensions import db
from app.native_models import NativeMigrationJob, utcnow
from app.playback_models import PlaybackGroup
from app.services import playback_adapters
from app.services import playback_sync as sync
from app.tasks import playback_sync as worker
from tests.test_playback_adapters import library  # noqa: F401
from tests.test_playback_sync import trio  # noqa: F401


def _info(group):
    return sync.queue_info([group])[group.id]


def test_real_queue_age_and_manual_requeue(trio, session):  # noqa: F811
    users, _ = trio
    group = sync.create_group(users[:2])
    group.created_at = utcnow() - timedelta(days=2)
    session.commit()
    assert _info(group)["state"] == "delayed"
    sync.cancel_queued(group)
    assert not group.approved and not group.enabled and not sync.queue_info([group])
    sync.queue_preview(group)
    info = _info(group)
    assert info["state"] == "waiting" and info["cancellable"]
    assert info["position"] == 1 and info["elapsed"] < 10
    sync.process_group(group.id)
    sync.approve(group, group.revision)
    sync.cancel_queued(group)
    sync.process_group(group.id)
    assert group.status == "idle" and not group.signature
    assert not sync.due_ids()


@pytest.mark.parametrize(
    "variable", ["WIZARR_DISABLE_SCHEDULER", "FLASK_SKIP_SCHEDULER"]
)
def test_disabled_diagnostics_and_cancellation(trio, monkeypatch, variable):  # noqa: F811
    users, _ = trio
    group = sync.create_group(users)
    monkeypatch.setenv(variable, "true")
    info = _info(group)
    assert info["state"] == "disabled" and variable in info["message"]
    sync.cancel_queued(group)
    assert not sync.due_ids()


def test_cancellation_loses_to_claimed_job(trio):  # noqa: F811
    users, _ = trio
    group = sync.create_group(users)
    with db.engine.begin() as connection:
        connection.execute(
            db.update(PlaybackGroup)
            .where(PlaybackGroup.id == group.id)
            .values(
                status="running",
                lease="live",
                lease_until=utcnow() + timedelta(minutes=2),
            )
        )
    with pytest.raises(ValueError):
        sync.cancel_queued(group)
    assert group.status == "running" and group.lease == "live"
    assert _info(group)["state"] == "running" and not _info(group)["cancellable"]


def test_missing_lease_recovers_as_preview_only(trio, session):  # noqa: F811
    users, accounts = trio
    group = sync.create_group(users)
    accounts[0].item["watched"] = True
    sync.process_group(group.id)
    sync.approve(group, group.revision)
    group.status = "running"
    group.lease_until = None
    session.commit()
    assert _info(group)["state"] == "recovering"
    sync.process_group(group.id)
    assert group.status == "preview" and not group.approved
    assert all(not a.writes for a in accounts)


def test_copy_blocks_only_same_person(trio, session):  # noqa: F811
    users, _ = trio
    group = sync.create_group(users)
    copy = NativeMigrationJob(
        source_user_id=users[0].id,
        target_user_id=users[1].id,
        identity_id=group.identity_id,
        state="applying",
        source_ref={},
        target_ref={},
        source_config="src",
        target_config="dst",
    )
    session.add(copy)
    session.commit()
    assert _info(group)["state"] == "blocked"
    assert _info(group)["position"] is None
    copy.state = "completed"
    session.commit()
    assert _info(group)["state"] == "waiting"


def test_broken_copy_does_not_starve_preview(app, trio, monkeypatch, session, caplog):  # noqa: F811
    users, _ = trio
    group = sync.create_group(users)
    calls = []

    def fail(_app):
        calls.append("migration")
        raise ValueError("PRIVATE")

    monkeypatch.setattr(worker.native_migration, "process_pending", fail)
    monkeypatch.setattr(sync, "process_group", calls.append)
    worker.process_pending(app)
    assert calls == [group.id, "migration"] and "PRIVATE" not in caplog.text


def test_scan_progress_throttled_and_does_not_expire_attached_users(trio, monkeypatch):  # noqa: F811
    users, (account, *_) = trio
    group = sync.create_group(users)
    seen = []
    clock = [0]
    monkeypatch.setattr(sync, "monotonic", lambda: clock[0])

    def scan():
        # Confirm the progress update is actually visible on a separate connection.
        assert users[0].username
        for n in range(1, 22):
            clock[0] = n
            account.report_progress(n)
            assert "username" not in inspect(users[0]).expired_attributes
            with db.engine.connect() as conn:
                seen.append(
                    conn.scalar(
                        db.select(PlaybackGroup.message).where(
                            PlaybackGroup.id == group.id
                        )
                    )
                )
        return [account.item.copy()]

    monkeypatch.setattr(account, "snapshot", scan)
    sync.process_group(group.id)
    assert group.status == "preview", group.message
    assert len(set(seen)) == 3
    assert "server 1 of 3" in seen[0] and "20 items read" in seen[-1]


def test_real_adapter_progress_excludes_live_reads(library):  # noqa: F811
    events = []
    with playback_adapters.open_account(library.user) as account:
        account.report_progress = events.append
        (item,) = account.snapshot()
        account.item_state(item["id"])
    assert events == [1]
