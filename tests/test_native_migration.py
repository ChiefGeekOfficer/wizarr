"""Native migration checkpoints with isolated, exact-account fake adapters."""

import copy
from datetime import timedelta

import pytest

from app.extensions import db
from app.models import Identity, MediaServer, User, WatchStateLink
from app.native_models import NativeMigrationItem, NativeMigrationJob, utcnow
from app.services import native_migration as service
from app.services.native_media_state import NativeStateError
from tests.test_native_matching import media


class FakeAccount:
    def __init__(self, store, role):
        self.store, self.role = store, role
        self.ref = copy.deepcopy(store[role + "_ref"])

    def close(self):
        self.store["closed"].append(self.role)

    def snapshot(self):
        self.store["reads"].append((self.role, "snapshot"))
        return copy.deepcopy(list(self.store[self.role].values()))

    def item_state(self, item_id):
        self.store["reads"].append((self.role, item_id))
        hook = self.store.get("read_hook")
        if hook:
            hook(self.role, item_id)
        if item_id not in self.store[self.role]:
            raise NativeStateError("Item not available")
        return copy.deepcopy(self.store[self.role][item_id])

    def mark_watched(self, item_id):
        assert self.role == "target", "Plex must remain read only"
        checkpoint = NativeMigrationItem.query.filter_by(target_id=item_id).one()
        assert checkpoint.state == "writing", "A durable intention must precede POST"
        self.store["writes"].append(item_id)
        if self.store.get("write_hook"):
            self.store["write_hook"](item_id)
        if self.store.get("failure") == "before":
            raise NativeStateError("PRIVATE-REMOTE-ERROR-TOKEN")
        self.store[self.role][item_id]["watched"] = True
        if self.store.get("failure") == "after":
            raise NativeStateError("PRIVATE-REMOTE-ERROR-TOKEN")


@pytest.fixture
def accounts(session, monkeypatch):
    person = Identity(primary_username="Family")
    plex = MediaServer(
        name="Plex",
        server_type="plex",
        url="http://source.test",
        api_key="DUMMY-PRIVATE-SOURCE",
    )
    emby = MediaServer(
        name="Emby",
        server_type="emby",
        url="http://target.test",
        api_key="DUMMY-PRIVATE-TARGET",
    )
    source = User(
        username="family_plex",
        email="a@example.test",
        token="None",
        code="source",
        server=plex,
        identity=person,
        identity_link_source="manual",
        remote_user_id="123",
        remote_server_id="plex-server",
    )
    target = User(
        username="family_emby",
        email="b@example.test",
        token="target-user",
        code="target",
        server=emby,
        identity=person,
        identity_link_source="manual",
        remote_user_id="target-user",
        remote_server_id="emby-server",
    )
    session.add_all([person, plex, emby, source, target])
    session.commit()
    store = {
        "source_ref": {"server_id": "plex-server", "user_id": "123"},
        "target_ref": {"server_id": "emby-server", "user_id": "target-user"},
        "source": {"s": media("s")},
        "target": {"t": media("t", watched=False)},
        "reads": [],
        "writes": [],
        "closed": [],
    }

    def open_fake(user):
        assert user.id in (source.id, target.id)
        return FakeAccount(store, "source" if user.id == source.id else "target")

    monkeypatch.setattr(service, "open_account", open_fake)
    return source, target, store


def preview(accounts):
    source, target, _ = accounts
    job = service.queue_preview(source, target)
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "preview"
    return job


def item(job):
    return NativeMigrationItem.query.filter_by(job_id=job.id).one()


def test_preview_has_no_remote_writes_and_requires_explicit_approval(accounts):
    source, target, store = accounts
    job = preview(accounts)
    assert service.summary(job)["pending"] == 1
    assert store["writes"] == []
    service.process_job(job.id)
    assert store["writes"] == []
    assert service.queue_preview(source, target).id == job.id
    service.approve(job)
    assert store["writes"] == []
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "completed" and job.active_key is None
    assert item(job).state == "verified" and store["writes"] == ["t"]
    assert "PRIVATE" not in (job.message or "")


@pytest.mark.parametrize("provenance", [None, "email", "legacy"])
def test_unconfirmed_person_matches_cannot_prepare_or_write(accounts, provenance):
    source, target, store = accounts
    target.identity_link_source = provenance
    db.session.commit()
    with pytest.raises(ValueError, match="same person"):
        service.queue_preview(source, target)
    assert store["reads"] == store["writes"] == []
    assert NativeMigrationJob.query.count() == 0


def test_person_change_after_preview_blocks_approval(accounts):
    _, target, store = accounts
    job = preview(accounts)
    target.identity = Identity(primary_username="Somebody else")
    db.session.commit()
    with pytest.raises(ValueError, match="same person"):
        service.approve(job)
    assert store["writes"] == []


@pytest.mark.parametrize("changed", ["person", "server", "account"])
def test_changed_exact_scope_after_queue_never_writes(accounts, changed):
    source, target, store = accounts
    job = preview(accounts)
    service.approve(job)
    if changed == "person":
        new = Identity(primary_username="Other person")
        source.identity = target.identity = new
        db.session.commit()
    else:
        store["target_ref"]["server_id" if changed == "server" else "user_id"] = (
            "different"
        )
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review" and store["writes"] == []


@pytest.mark.parametrize(
    "change,state",
    [
        ("source_unwatched", "stale"),
        ("provider", "stale"),
        ("watched", "already"),
        ("progress", "progress"),
        ("playing", "progress"),
    ],
)
def test_items_are_revalidated_against_preview_before_writing(accounts, change, state):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)
    if change == "source_unwatched":
        store["source"]["s"]["watched"] = False
    elif change == "provider":
        store["target"]["t"]["providers"] = {"tmdb": "999"}
    else:
        field = {"watched": "watched", "progress": "progress_ms", "playing": "playing"}[
            change
        ]
        store["target"]["t"][field] = True if change != "progress" else 400
    service.process_job(job.id)
    assert item(job).state == state and store["writes"] == []


@pytest.mark.parametrize(
    "failure,state", [("before", "uncertain"), ("after", "verified")]
)
def test_timeout_is_reconciled_without_repeating_post(accounts, failure, state, caplog):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)
    store["failure"] = failure
    service.process_job(job.id)
    db.session.refresh(job)
    assert item(job).state == state and store["writes"] == ["t"]
    if state == "uncertain":
        assert job.active_key is not None
        for _ in range(2):
            service.recheck(job)
            service.process_job(job.id)
            db.session.refresh(job)
    assert store["writes"] == ["t"]
    assert "PRIVATE-REMOTE-ERROR-TOKEN" not in caplog.text
    assert "PRIVATE" not in (job.message or "")


def test_interrupted_writing_checkpoint_never_resends_when_reclaimed(accounts):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)
    saved = item(job)
    saved.state = "writing"
    job.state = "applying"
    job.lease = "dead-worker"
    job.lease_until = utcnow() - timedelta(seconds=1)
    db.session.commit()
    service.process_job(job.id)
    assert item(job).state == "uncertain" and store["writes"] == []


def test_scheduler_skips_live_leases_and_rotates_long_copies(
    app, accounts, monkeypatch
):
    source, target, _ = accounts
    now = utcnow()
    jobs = [
        NativeMigrationJob(
            source_user=source,
            target_user=target,
            identity_id=source.identity_id,
            source_ref={},
            target_ref={},
            source_config="source",
            target_config="target",
            state="applying",
            updated_at=now - timedelta(minutes=age),
        )
        for age in (4, 1, 3, 2)
    ]
    jobs[0].lease = "another-worker"
    jobs[0].lease_until = now + timedelta(minutes=1)
    db.session.add_all(jobs)
    db.session.commit()
    processed = []
    monkeypatch.setattr(service, "process_job", processed.append)
    service.process_pending(app)
    assert processed == [jobs[2].id, jobs[3].id]


def test_active_lease_prevents_second_worker(accounts):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)
    job.lease = "another-worker"
    job.lease_until = utcnow() + timedelta(minutes=5)
    db.session.commit()
    service.process_job(job.id)
    assert store["writes"] == [] and item(job).state == "pending"


def test_expired_preview_requires_fresh_approval(accounts):
    job = preview(accounts)
    job.preview_at = utcnow() - timedelta(days=2)
    db.session.commit()
    with pytest.raises(ValueError, match="fresh preview"):
        service.approve(job)
    assert accounts[2]["writes"] == []


@pytest.mark.parametrize(
    "mode,state",
    [
        ("two_way", "ready"),
        ("map", "processing"),
        ("map", "submitting"),
        ("map", "abandoning"),
    ],
)
def test_archived_watchstate_rows_do_not_block_native_preview(accounts, mode, state):
    source, target, store = accounts
    db.session.add(
        WatchStateLink(
            plex_user=source, emby_user=target, mode=mode, state=state, action="copy"
        )
    )
    db.session.commit()
    job = service.queue_preview(source, target)
    assert job.state == "preparing" and store["writes"] == []
    assert WatchStateLink.query.one().state == state


def test_new_native_preview_cannot_bypass_unresolved_write_journal(accounts):
    source, target, store = accounts
    job = preview(accounts)
    service.approve(job)
    store["failure"] = "before"
    service.process_job(job.id)
    assert service.queue_preview(source, target).id == job.id
    assert store["writes"] == ["t"]


@pytest.mark.parametrize(
    "field", ["remote_user_id", "token", "remote_server_id", "url", "person"]
)
def test_scope_change_during_remote_read_stops_before_post(accounts, field):
    source, target, store = accounts
    job = preview(accounts)
    service.approve(job)

    def change_scope(role, _item_id):
        if role != "target":
            return
        if field == "url":
            target.server.url = "http://replacement.test"
        elif field == "person":
            person = Identity(primary_username="Replacement person")
            source.identity = target.identity = person
        else:
            setattr(target, field, "replacement")
        db.session.commit()

    store["read_hook"] = change_scope
    service.process_job(job.id)
    db.session.refresh(job)
    assert store["writes"] == []
    assert item(job).state == "pending"
    assert job.state == "review"


def test_lease_takeover_during_post_preserves_new_owner_and_write_intent(accounts):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)

    def take_over(_item_id):
        NativeMigrationJob.query.filter_by(id=job.id).update(
            {
                "lease": "replacement-worker",
                "lease_until": utcnow() + timedelta(minutes=5),
                "message": "Replacement owns this job",
            },
            synchronize_session=False,
        )
        db.session.commit()

    store["write_hook"] = take_over
    service.process_job(job.id)
    db.session.refresh(job)
    assert store["writes"] == ["t"]
    assert item(job).state == "writing"
    assert job.lease == "replacement-worker"
    assert job.state == "applying"
    assert job.message == "Replacement owns this job"


def test_expired_lease_during_readback_cannot_checkpoint_or_release_target(accounts):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)

    def expire(_item_id):
        NativeMigrationJob.query.filter_by(id=job.id).update(
            {"lease_until": utcnow() - timedelta(seconds=1)}, synchronize_session=False
        )
        db.session.commit()

    store["write_hook"] = expire
    service.process_job(job.id)
    db.session.refresh(job)
    assert item(job).state == "writing"
    assert job.active_key is not None
    store.pop("write_hook")
    service.process_job(job.id)
    db.session.refresh(job)
    assert item(job).state == "verified"
    assert job.state == "completed"
    assert store["writes"] == ["t"]


@pytest.mark.parametrize("read_error", [False, True])
def test_recheck_reconciles_more_than_one_batch_without_any_post(accounts, read_error):
    _, _, store = accounts
    store["source"] = {
        f"s{i}": media(f"s{i}", providers={"tmdb": str(i + 1)}) for i in range(13)
    }
    store["target"] = {
        f"t{i}": media(f"t{i}", watched=False, providers={"tmdb": str(i + 1)})
        for i in range(13)
    }
    job = preview(accounts)
    NativeMigrationItem.query.filter_by(job_id=job.id).update({"state": "uncertain"})
    job.state = "review"
    db.session.commit()
    service.recheck(job)
    if read_error:

        def fail_read(_role, _item_id):
            raise NativeStateError("Synthetic read failure")

        store["read_hook"] = fail_read
    store["reads"].clear()
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "rechecking"
    assert len(store["reads"]) == 10
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review"
    assert store["writes"] == []
    assert sorted(store["reads"]) == sorted(("target", f"t{i}") for i in range(13))


@pytest.mark.parametrize(
    "extra", [{"original_flags": {"restore": True}}, {"phase": "uncertain"}]
)
def test_archived_watchstate_journal_is_preserved_without_blocking_preview(
    accounts, extra
):
    source, target, store = accounts
    db.session.add(
        WatchStateLink(
            plex_user=source,
            emby_user=target,
            mode="map",
            state="failed",
            action="copy",
            **extra,
        )
    )
    db.session.commit()
    job = service.queue_preview(source, target)
    assert job.state == "preparing" and store["writes"] == []
    archived = WatchStateLink.query.one()
    assert all(getattr(archived, key) == value for key, value in extra.items())


def test_native_upgrade_and_rollback_preserve_legacy_people_and_watchstate(tmp_path):
    from flask_migrate import downgrade, upgrade
    from sqlalchemy import create_engine, inspect, text

    from app import create_app
    from app.config import BaseConfig

    database_url = f"sqlite:///{tmp_path / 'native-upgrade.db'}"

    class Config(BaseConfig):
        TESTING = True
        SQLALCHEMY_DATABASE_URI = database_url

    app = create_app(Config)
    engine = create_engine(database_url)
    with app.app_context():
        upgrade(revision="20261211_ws_results")
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO identity (id,primary_username,created_at) VALUES (1,'Existing family','2026-12-01')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO user (id,username,token,code,identity_id,is_disabled,is_ldap_user) VALUES (1,'existing','None','existing',1,0,0)"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invitation (id,code,used,created) VALUES (1,'KEEP',0,'2026-12-01')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO watchstate_link (id,plex_user_id,automatic,state,action,mode,identity,message,created_at,updated_at) VALUES (1,1,0,'ready','map','two_way','family','Keep existing sync','2026-12-01','2026-12-01')"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO invitation_user (invite_id,user_id,used_at) VALUES (1,1,'2026-12-01')"
                )
            )
        upgrade(revision="20261213_native_migration")
        with engine.connect() as conn:
            assert conn.execute(
                text(
                    "SELECT identity_id,identity_link_source,remote_user_id,remote_server_id FROM user WHERE id=1"
                )
            ).one() == (1, None, None, None)
            assert (
                conn.execute(text("SELECT count(*) FROM native_migration_job")).scalar()
                == 0
            )
            assert (
                conn.execute(
                    text("SELECT count(*) FROM native_migration_item")
                ).scalar()
                == 0
            )
            assert conn.execute(
                text("SELECT mode,state FROM watchstate_link WHERE id=1")
            ).one() == ("two_way", "ready")
        for model in (NativeMigrationJob, NativeMigrationItem):
            columns = {
                c["name"] for c in inspect(engine).get_columns(model.__tablename__)
            }
            assert columns == set(model.__table__.columns.keys())
        db.session.remove()
        db.engine.dispose()
        with db.engine.connect() as conn:
            assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1
        downgrade(revision="20261211_ws_results")
        assert "native_migration_job" not in inspect(engine).get_table_names()
        assert "remote_user_id" not in {
            c["name"] for c in inspect(engine).get_columns("user")
        }
        with engine.connect() as conn:
            assert conn.execute(
                text("SELECT username,identity_id FROM user WHERE id=1")
            ).one() == ("existing", 1)
            assert conn.execute(
                text("SELECT plex_user_id,mode,state FROM watchstate_link WHERE id=1")
            ).one() == (1, "two_way", "ready")
            assert (
                conn.execute(text("SELECT code FROM invitation WHERE id=1")).scalar()
                == "KEEP"
            )
            assert conn.execute(
                text("SELECT invite_id,user_id FROM invitation_user")
            ).one() == (1, 1)
    engine.dispose()


def test_safe_failed_precheck_can_be_closed_for_fresh_preview(accounts):
    source, target, store = accounts
    job = preview(accounts)
    service.approve(job)
    saved_target = store["target"].pop("t")
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review" and item(job).state == "failed"
    assert store["writes"] == []
    service.discard(job)
    db.session.refresh(job)
    assert job.state == "discarded" and job.active_key is None
    store["target"]["t"] = saved_target
    new_job = service.queue_preview(source, target)
    assert new_job.id != job.id
    assert store["writes"] == []


def test_uncertain_update_cannot_be_closed_or_release_target_lock(accounts):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)
    store["failure"] = "before"
    service.process_job(job.id)
    db.session.refresh(job)
    with pytest.raises(ValueError, match="uncertain write"):
        service.discard(job)
    assert job.active_key is not None and item(job).state == "uncertain"
    assert store["writes"] == ["t"]


@pytest.mark.parametrize("state", ["preview", "review", "blocked"])
def test_expired_terminal_lease_can_be_closed_without_remote_writes(accounts, state):
    job = preview(accounts)
    job.state = state
    job.lease = "crashed-worker"
    job.lease_until = utcnow() - timedelta(seconds=1)
    item(job).state = "failed"
    db.session.commit()
    before_reads = list(accounts[2]["reads"])
    service.discard(job)
    db.session.refresh(job)
    assert job.state == "discarded" and job.active_key is None
    assert job.lease is None and job.lease_until is None
    assert accounts[2]["writes"] == [] and accounts[2]["reads"] == before_reads


@pytest.mark.parametrize("deadline", ["future", "unknown"])
def test_live_or_unknown_terminal_lease_cannot_be_closed(accounts, deadline):
    job = preview(accounts)
    job.state = "review"
    job.lease = "live-worker"
    job.lease_until = utcnow() + timedelta(minutes=1) if deadline == "future" else None
    db.session.commit()
    with pytest.raises(ValueError, match="Wait for this migration"):
        service.discard(job)
    db.session.refresh(job)
    assert job.state == "review" and job.active_key is not None
    assert job.lease == "live-worker" and accounts[2]["writes"] == []


@pytest.mark.parametrize("state", ["writing", "uncertain"])
def test_expired_terminal_lease_does_not_release_uncertain_write(accounts, state):
    job = preview(accounts)
    job.state = "review"
    job.lease = "crashed-worker"
    job.lease_until = utcnow() - timedelta(seconds=1)
    item(job).state = state
    db.session.commit()
    with pytest.raises(ValueError, match="uncertain write"):
        service.discard(job)
    db.session.refresh(job)
    assert job.state == "review" and job.active_key is not None
    assert job.lease == "crashed-worker" and accounts[2]["writes"] == []


@pytest.mark.parametrize("change", ["lease", "write_intent"])
def test_close_cas_rechecks_lease_and_write_intentions(accounts, monkeypatch, change):
    from sqlalchemy.orm import Query

    job = preview(accounts)
    job.state = "review"
    job.lease = "expired-worker"
    job.lease_until = utcnow() - timedelta(seconds=1)
    db.session.commit()
    original_update = Query.update

    def interleave(query, values, **kwargs):
        if values.get("state") == "discarded":
            if change == "lease":
                original_update(
                    NativeMigrationJob.query.filter_by(id=job.id),
                    {
                        "lease": "replacement-worker",
                        "lease_until": utcnow() + timedelta(minutes=5),
                    },
                    synchronize_session=False,
                )
            else:
                original_update(
                    NativeMigrationItem.query.filter_by(job_id=job.id),
                    {"state": "writing"},
                    synchronize_session=False,
                )
        return original_update(query, values, **kwargs)

    monkeypatch.setattr(Query, "update", interleave)
    with pytest.raises(ValueError, match="migration changed"):
        service.discard(job)
    db.session.refresh(job)
    assert job.state == "review" and job.active_key is not None
    if change == "lease":
        assert job.lease == "replacement-worker"
    else:
        assert item(job).state == "writing"
    assert accounts[2]["writes"] == []


@pytest.mark.parametrize(
    ("role", "stage"),
    [
        ("source", "Reading the Plex library"),
        ("target", "Reading the destination library"),
    ],
)
def test_preview_reports_failing_library_without_exposing_credentials(
    accounts, monkeypatch, caplog, role, stage
):
    source, target, store = accounts
    job = service.queue_preview(source, target)
    original = FakeAccount.snapshot

    def snapshot(account):
        if account.role == role:
            raise NativeStateError("The media server returned an unreadable response.")
        return original(account)

    monkeypatch.setattr(FakeAccount, "snapshot", snapshot)
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "blocked"
    assert stage in job.message
    assert "unreadable response" in job.message
    assert "No watched states were changed" in job.message
    assert store["writes"] == []
    assert "DUMMY-PRIVATE" not in caplog.text + job.message


@pytest.mark.parametrize("error", [RuntimeError, ValueError, NativeStateError])
def test_preview_diagnostics_never_publish_arbitrary_exception_text(
    accounts, monkeypatch, caplog, error
):
    source, target, store = accounts
    job = service.queue_preview(source, target)

    def snapshot(_account):
        raise error("PRIVATE-TOKEN https://private.example.test/media?token=SECRET")

    monkeypatch.setattr(FakeAccount, "snapshot", snapshot)
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "blocked"
    assert "Reading the Plex library" in job.message
    assert "PRIVATE" not in job.message + caplog.text
    assert "SECRET" not in job.message + caplog.text
    assert store["writes"] == []


@pytest.mark.parametrize("checkpoint", ["writing", "uncertain"])
def test_existing_fingerprint_can_verify_interrupted_update_after_upgrade(
    accounts, checkpoint
):
    _, _, store = accounts
    job = preview(accounts)
    saved = item(job)
    # This is exactly the old deployed fingerprint schema, before conflict metadata.
    saved.source_fingerprint = {
        key: value
        for key, value in saved.source_fingerprint.items()
        if key not in ("provider_candidates", "metadata_conflict")
    }
    saved.target_fingerprint = {
        key: value
        for key, value in saved.target_fingerprint.items()
        if key not in ("provider_candidates", "metadata_conflict")
    }
    saved.state = checkpoint
    job.state = "applying" if checkpoint == "writing" else "review"
    store["target"]["t"].update(
        watched=True, metadata_conflict=False, provider_candidates={}
    )
    db.session.commit()
    if checkpoint == "uncertain":
        service.recheck(job)
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "completed" and job.active_key is None
    assert item(job).state == "verified"
    assert store["writes"] == []


def test_new_metadata_conflict_after_preview_never_writes(accounts):
    _, _, store = accounts
    job = preview(accounts)
    service.approve(job)
    store["target"]["t"].update(
        providers={}, metadata_conflict=True, provider_candidates={"tmdb": ["1", "2"]}
    )
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review" and item(job).state == "stale"
    assert store["writes"] == []


def test_resume_preserves_verified_items_and_copies_only_remaining(
    accounts, monkeypatch
):
    source, _target, store = accounts
    for i in range(12):
        store["source"][f"s{i}"] = media(f"s{i}", providers={"tmdb": str(200 + i)})
        store["target"][f"t{i}"] = media(
            f"t{i}", providers={"tmdb": str(200 + i)}, watched=False
        )
    job = preview(accounts)
    service.approve(job)
    service.process_job(job.id)
    assert len(store["writes"]) == 10
    verified_before = set(store["writes"])
    real_open = service.open_account

    def unavailable(user):
        if user.id == source.id:
            raise NativeStateError("The server could not be reached.")
        return real_open(user)

    monkeypatch.setattr(service, "open_account", unavailable)
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review" and service.summary(job)["pending"] == 3
    assert service.resume_reason(job) is None
    monkeypatch.setattr(service, "open_account", real_open)
    service.resume(job)
    assert len(store["writes"]) == 10
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "completed" and len(store["writes"]) == 13
    assert len(set(store["writes"])) == 13
    assert verified_before <= set(store["writes"])
    assert service.summary(job)["verified"] == 13
    with pytest.raises(ValueError, match="paused copy"):
        service.resume(job)


@pytest.mark.parametrize(
    "change",
    [
        "old",
        "no_preview",
        "unreserved",
        "lease",
        "unknown_lease",
        "writing",
        "uncertain",
        "verified",
        "person",
        "server",
        "remote",
    ],
)
def test_resume_blocks_unsafe_or_expired_state(accounts, change):
    source, target, store = accounts
    job = preview(accounts)
    job.state = "review"
    if change == "old":
        job.preview_at = utcnow() - timedelta(hours=25)
    elif change == "no_preview":
        job.preview_at = None
    elif change == "unreserved":
        job.active_key = None
    elif change in ("lease", "unknown_lease"):
        job.lease = "worker"
        job.lease_until = utcnow() + timedelta(minutes=1) if change == "lease" else None
    elif change in ("writing", "uncertain", "verified"):
        item(job).state = change
    elif change == "person":
        target.identity_link_source = "email"
    elif change == "server":
        target.server.url = "http://changed.invalid"
    elif change == "remote":
        source.remote_user_id = "456"
    db.session.commit()
    with pytest.raises(ValueError):
        service.resume(job)
    db.session.refresh(job)
    assert job.state == "review" and not store["writes"]


@pytest.mark.parametrize(
    "change", ["lease", "write_intent", "expiry", "binding", "no_pending"]
)
def test_resume_cas_rechecks_racing_changes(accounts, monkeypatch, change):
    from sqlalchemy.orm import Query

    job = preview(accounts)
    job.state = "review"
    job.lease = "dead-worker"
    job.lease_until = utcnow() - timedelta(minutes=1)
    db.session.commit()
    original_update = Query.update

    def interleave(query, values, **kwargs):
        if values.get("state") == "queued":
            if change in ("write_intent", "no_pending"):
                original_update(
                    NativeMigrationItem.query.filter_by(job_id=job.id),
                    {"state": "writing" if change == "write_intent" else "verified"},
                    synchronize_session=False,
                )
            else:
                changes = (
                    {
                        "lease": "new-worker",
                        "lease_until": utcnow() + timedelta(minutes=5),
                    }
                    if change == "lease"
                    else {"preview_at": utcnow() - timedelta(hours=25)}
                    if change == "expiry"
                    else {"source_config": "changed"}
                )
                original_update(
                    NativeMigrationJob.query.filter_by(id=job.id),
                    changes,
                    synchronize_session=False,
                )
        return original_update(query, values, **kwargs)

    monkeypatch.setattr(Query, "update", interleave)
    with pytest.raises(ValueError, match="migration changed"):
        service.resume(job)
    db.session.refresh(job)
    assert job.state == "review" and not accounts[2]["writes"]


def test_resume_rechecks_freshness_at_worker_time(accounts):
    job = preview(accounts)
    job.state = "review"
    db.session.commit()
    service.resume(job)
    job.preview_at = utcnow() - timedelta(hours=25)
    db.session.commit()
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review" and not accounts[2]["writes"]
    assert item(job).state == "pending"


def test_interrupted_update_is_reconciled_before_lower_id_pending_item(accounts):
    _source, _target, store = accounts
    store["source"]["s2"] = media("s2", providers={"tmdb": "200"})
    store["target"]["t2"] = media("t2", providers={"tmdb": "200"}, watched=False)
    job = preview(accounts)
    service.approve(job)
    items = (
        NativeMigrationItem.query.filter_by(job_id=job.id)
        .order_by(NativeMigrationItem.id)
        .all()
    )
    items[1].state = "writing"
    db.session.commit()
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "review" and not store["writes"]
    assert items[0].state == "pending" and items[1].state == "uncertain"
    assert (
        service.resume_reason(job)
        == "Verify interrupted updates before resuming the remaining copy."
    )


def test_resume_refreshes_cached_account_bindings(accounts):
    source, _target, store = accounts
    job = preview(accounts)
    job.state = "review"
    db.session.commit()
    assert job.source_user.remote_user_id == "123"
    User.query.filter_by(id=source.id).update(
        {"remote_user_id": "987"}, synchronize_session=False
    )
    with pytest.raises(ValueError, match="binding"):
        service.resume(job)
    assert job.state == "review" and not store["writes"]


def test_readonly_recheck_can_verify_target_during_plex_outage(accounts, monkeypatch):
    source, _target, store = accounts
    job = preview(accounts)
    item(job).state = "uncertain"
    job.state = "review"
    store["target"]["t"]["watched"] = True
    db.session.commit()
    real_open = service.open_account
    opened = []

    def only_target(user):
        opened.append(user.id)
        if user.id == source.id:
            raise AssertionError("Plex must not be contacted for target readback")
        return real_open(user)

    monkeypatch.setattr(service, "open_account", only_target)
    service.recheck(job)
    service.process_job(job.id)
    db.session.refresh(job)
    assert job.state == "completed" and item(job).state == "verified"
    assert opened == [job.target_user_id] and not store["writes"]


@pytest.mark.parametrize(
    "saved_state", ["verified", "already", "failed", "stale", "progress"]
)
def test_resume_never_resets_nonpending_item_states(accounts, saved_state):
    _source, _target, store = accounts
    store["source"]["s2"] = media("s2", providers={"tmdb": "200"})
    store["target"]["t2"] = media("t2", providers={"tmdb": "200"}, watched=False)
    job = preview(accounts)
    first = NativeMigrationItem.query.filter_by(job_id=job.id, target_id="t").one()
    first.state = saved_state
    job.state = "review"
    db.session.commit()
    service.resume(job)
    service.process_job(job.id)
    db.session.refresh(first)
    assert first.state == saved_state and store["writes"] == ["t2"]


@pytest.mark.parametrize(
    "outcome",
    [
        "preview",
        "completed",
        "review",
        "blocked",
        "resume_after_error",
        "resume_after_recheck",
    ],
)
def test_terminal_commit_already_releases_lease_for_live_status(
    accounts, monkeypatch, outcome
):
    source, target, store = accounts
    if outcome == "resume_after_recheck":
        store["source"]["s2"] = media("s2", providers={"tmdb": "200"})
        store["target"]["t2"] = media("t2", providers={"tmdb": "200"}, watched=False)
    job = (
        service.queue_preview(source, target)
        if outcome in ("preview", "blocked")
        else preview(accounts)
    )
    if outcome == "resume_after_recheck":
        NativeMigrationItem.query.filter_by(
            job_id=job.id, target_id="t"
        ).one().state = "uncertain"
        store["target"]["t"]["watched"] = True
        job.state = "review"
        db.session.commit()
        service.recheck(job)
    elif outcome not in ("preview", "blocked"):
        service.approve(job)
    if outcome in ("blocked", "resume_after_error"):

        def unavailable(_user):
            raise NativeStateError("Configured Plex server: response timed out.")

        monkeypatch.setattr(service, "open_account", unavailable)
    elif outcome == "review":
        store["target"]["t"]["providers"] = {"tmdb": "changed"}

    original_commit = db.session.commit
    published = []

    def observe_commit():
        original_commit()
        row = (
            db.session.query(
                NativeMigrationJob.state,
                NativeMigrationJob.lease,
                NativeMigrationJob.lease_until,
            )
            .filter_by(id=job.id)
            .one()
        )
        if row.state not in (*service.ACTIVE, "rechecking"):
            # Observe the first published terminal state, before finally runs.
            published.append(tuple(row))
            if outcome.startswith("resume_after"):
                db.session.expire_all()
                published[-1] += (service.resume_reason(job),)

    with monkeypatch.context() as observer:
        observer.setattr(db.session, "commit", observe_commit)
        service.process_job(job.id)
    expected = (
        "review"
        if outcome in ("review", "resume_after_error", "resume_after_recheck")
        else outcome
    )
    assert published and all(row[:3] == (expected, None, None) for row in published)
    if outcome.startswith("resume_after"):
        assert all(row[3] is None for row in published)
        assert not store["writes"]


def test_active_batch_keeps_lease_until_final_cleanup(accounts, monkeypatch):
    _source, _target, store = accounts
    for index in range(10):
        store["source"][f"s{index}"] = media(
            f"s{index}", providers={"tmdb": str(200 + index)}
        )
        store["target"][f"t{index}"] = media(
            f"t{index}", providers={"tmdb": str(200 + index)}, watched=False
        )
    job = preview(accounts)
    service.approve(job)
    original_commit = db.session.commit
    observed = []

    def observe_commit():
        original_commit()
        if service.summary(job)["verified"] == 10:
            row = (
                db.session.query(NativeMigrationJob.state, NativeMigrationJob.lease)
                .filter_by(id=job.id)
                .one()
            )
            observed.append(tuple(row))

    with monkeypatch.context() as observer:
        observer.setattr(db.session, "commit", observe_commit)
        service.process_job(job.id)
    assert any(state == "applying" and lease for state, lease in observed)
    assert observed[-2][0] == "applying" and observed[-2][1]
    assert observed[-1] == ("applying", None)
