"""End-to-end native reconciliation with isolated, in-memory media servers."""

from copy import deepcopy
from datetime import timedelta

import pytest

from app.models import Identity, MediaServer, User
from app.native_models import utcnow
from app.playback_models import PlaybackChange, PlaybackGroup
from app.services import playback_sync as sync
from tests.test_native_matching import media


class Account:
    supports_resume = True
    offline = False
    uncertain = False
    on_read = None

    def __init__(self, platform):
        self.ref = {"server_id": platform, "user_id": platform + "-id"}
        self.item = media(platform, watched=False, duration_ms=600000, last_played=None)
        self.items = [self.item]
        self.writes = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def snapshot(self):
        if self.offline:
            raise OSError("secret api key")
        return deepcopy(self.items)

    def item_state(self, key):
        if self.on_read:
            self.on_read()
        return deepcopy(next(i for i in self.items if i["id"] == key))

    def apply(self, expected, watched, progress_ms):
        assert PlaybackChange.query.filter_by(status="writing").one()
        assert self.item == expected
        self.item.update(watched=watched, progress_ms=progress_ms)
        self.writes.append((watched, progress_ms))
        if self.uncertain:
            raise OSError("secret api key")
        return deepcopy(self.item)


@pytest.fixture
def trio(session, monkeypatch):
    identity = Identity(primary_username="member")
    users = []
    accounts = {}
    for platform in ("plex", "jellyfin", "emby"):
        server = MediaServer(
            name=platform,
            server_type=platform,
            url="https://" + platform,
            api_key="private",
        )
        users.append(
            User(
                server=server,
                identity=identity,
                identity_link_source="manual",
                token="private",
                remote_user_id=platform + "-id",
                username="member",
                code="empty",
            )
        )
        accounts[platform] = Account(platform)
    session.add_all(users)
    session.commit()
    monkeypatch.setattr(sync, "open_account", lambda u: accounts[u.server.server_type])
    yield users, list(accounts.values())
    session.rollback()
    PlaybackChange.query.delete()
    PlaybackGroup.query.delete()
    session.commit()


def _approve(group):
    sync.process_group(group.id)
    assert group.status == "preview", group.message
    sync.approve(group, group.revision)
    sync.process_group(group.id)
    assert group.status == "idle", group.message
    assert group.approved
    sync.set_enabled(group, True)


@pytest.mark.parametrize("origin", [0, 1, 2])
def test_multiway_from_any_server_and_explicit_reset(trio, origin):
    users, accounts = trio
    accounts[origin].item["watched"] = True
    g = sync.create_group(users, sync_unwatched=True)
    assert sync.due_ids() == [g.id]
    with pytest.raises(ValueError):
        sync.set_enabled(g, True)
    sync.process_group(g.id)
    assert g.counts["pending"] == 2
    assert all(not a.writes for a in accounts)
    with pytest.raises(ValueError):
        sync.approve(g, "old")
    sync.approve(g, g.revision)
    with pytest.raises(ValueError):
        sync.approve(g, g.revision)
    sync.process_group(g.id)
    assert g.status == "idle", g.message
    assert g.counts["verified"] == 2 and PlaybackChange.query.count() == 2
    assert all(a.item["watched"] for a in accounts)
    sync.set_enabled(g, True)
    sync.process_group(g.id)
    assert g.counts["verified"] == 0 and PlaybackChange.query.count() == 2
    accounts[(origin + 1) % 3].item["watched"] = False
    sync.request_sync(g)
    sync.process_group(g.id)
    assert all(not a.item["watched"] for a in accounts)
    assert PlaybackChange.query.count() == 4


def test_resume_both_directions_active_play_and_conflicting_edits(trio):
    users, (plex, jelly, _) = trio
    plex.item.update(progress_ms=30000)
    g = sync.create_group(users[:2], sync_resume=True)
    _approve(g)
    assert jelly.writes == [(False, 30000)]
    jelly.item.update(progress_ms=61000, playing=True)
    sync.process_group(g.id)
    assert not plex.writes and g.counts["deferred"] == 1
    jelly.item.update(playing=False)
    sync.request_sync(g)
    sync.process_group(g.id)
    assert plex.writes == [(False, 61000)]
    plex.item.update(progress_ms=20000, last_played=500)
    jelly.item.update(progress_ms=83000, last_played=600)
    sync.request_sync(g)
    sync.process_group(g.id)
    assert g.counts["conflict"] == 1
    assert len(plex.writes) == len(jelly.writes) == 1


@pytest.mark.parametrize(
    "blocked",
    ["edition", "duplicate", "provider", "runtime", "unknown", "progress", "reset"],
)
def test_protected_and_ambiguous_items(trio, blocked):
    users, (_, a, b) = trio
    a.item["watched"] = True
    if blocked == "edition":
        b.item["edition"] = "Cut"
    elif blocked == "duplicate":
        a.items.append(dict(a.item, id="other"))
    elif blocked == "provider":
        a.item["providers"].update(imdb="tt123")
        b.item["providers"].update(imdb="tt456")
    elif blocked == "runtime":
        b.item["duration_ms"] = 400000
    elif blocked == "unknown":
        b.item["providers"] = {}
    elif blocked == "progress":
        b.item["progress_ms"] = 300
    elif blocked == "reset":
        b.item["watched"] = True
    g = sync.create_group(users[1:])
    _approve(g)
    if blocked == "reset":
        b.item["watched"] = False
    sync.process_group(g.id)
    assert not a.writes and not b.writes


def test_preview_change_replans_and_race_aborts(trio):
    users, (a, b, _) = trio
    a.item.update(watched=True)
    g = sync.create_group(users[:2])
    sync.process_group(g.id)
    sync.approve(g, g.revision)
    a.item.update(last_played=40)
    sync.process_group(g.id)
    assert g.status == "preview" and not b.writes
    sync.approve(g, g.revision)
    a.on_read = lambda: a.item.update(playing=True)
    sync.process_group(g.id)
    assert g.status == "error" and not b.writes


def test_unavailable_server_and_user_pause(trio):
    users, (a, b, c) = trio
    g = sync.create_group(users)
    _approve(g)
    b.item["watched"] = True
    c.offline = True
    sync.process_group(g.id)
    assert g.status == "error" and "secret" not in g.message
    assert g.next_run > utcnow()
    assert not a.writes
    sync.set_paused(g, True)
    assert not sync.due_ids()
    with pytest.raises(ValueError):
        sync.queue_preview(g)
    c.offline = False
    sync.set_paused(g, False)
    sync.process_group(g.id)
    assert g.status == "idle" and a.writes == [(True, 0)]


@pytest.mark.parametrize(
    "reason", ["admin", "implicit", "disabled", "identity", "remote", "missing"]
)
def test_binding_revalidation(trio, session, reason):
    users, (a, b, _) = trio
    g = sync.create_group(users[:2])
    _approve(g)
    a.item.update(watched=True)
    if reason == "admin":
        users[0].is_admin = True
    elif reason == "implicit":
        users[0].identity_link_source = "email"
    elif reason == "disabled":
        users[1].is_disabled = True
    elif reason == "identity":
        users[1].identity_id = None
    elif reason == "remote":
        a.ref["server_id"] = "other"
    else:
        session.delete(users[0])
    session.commit()
    sync.process_group(g.id)
    assert g.status == "error" and not b.writes


@pytest.mark.parametrize("stale", [True, False])
def test_rollback_is_fresh_and_pauses_automatic(trio, stale):
    users, (a, b, _) = trio
    a.item["watched"] = True
    g = sync.create_group(users[:2])
    _approve(g)
    change = PlaybackChange.query.one()
    sync.rollback(g, change.id)
    if stale:
        b.item["last_played"] = 200
    sync.process_group(g.id)
    assert not g.enabled and not g.approved
    if stale:
        assert g.status == "error" and b.item["watched"]
    else:
        assert g.status == "idle" and not b.item["watched"]
        assert change.status == "reverted"


def test_ambiguous_write_no_blind_retry(trio):
    users, (a, b, _) = trio
    g = sync.create_group(users[:2])
    _approve(g)
    a.item["watched"] = True
    b.uncertain = True
    sync.process_group(g.id)
    assert g.status == "error" and not g.enabled and not g.approved
    assert "secret" not in g.message
    assert PlaybackChange.query.one().status == "uncertain"
    sync.process_group(g.id)
    assert len(b.writes) == 1


def test_lease_recovery_and_mass_guard(trio, session):
    users, (a, b, _) = trio
    g = sync.create_group(users[:2])
    _approve(g)
    g.status = "running"
    g.task = "auto"
    g.lease = "previous"
    g.lease_until = utcnow() + timedelta(seconds=60)
    session.commit()
    assert sync.due_ids() == []
    g.lease_until = utcnow() - timedelta(seconds=1)
    session.commit()
    for n in range(101):
        for who in (a, b):
            who.items.append(
                dict(
                    who.item,
                    id=str(n),
                    watched=who is a,
                    providers={"tmdb": str(n + 500)},
                )
            )
    sync.process_group(g.id)
    assert g.status == "preview" and not g.approved
    assert g.counts["pending"] == 101
    assert not b.writes


def test_missing_peer_cannot_create_a_new_baseline(trio):
    users, (a, b, c) = trio
    g = sync.create_group(users, sync_unwatched=True)
    _approve(g)
    a.item.update(watched=True)
    c.items = []
    sync.process_group(g.id)
    assert not b.writes and g.counts["skipped"] == 1
    c.items = [c.item]
    sync.request_sync(g)
    sync.process_group(g.id)
    assert b.writes == c.writes == [(True, 0)]


def test_independent_rewatch_conflicts_with_played_reset(trio):
    users, (a, b, _) = trio
    a.item.update(watched=True)
    g = sync.create_group(users[:2], sync_unwatched=True)
    _approve(g)
    a.item.update(watched=False)
    b.item.update(last_played=400)
    sync.process_group(g.id)
    assert g.counts["conflict"] == 1 and b.item["watched"]


def test_partial_fanout_failure_requires_explicit_review(trio):
    users, (a, b, c) = trio
    g = sync.create_group(users)
    _approve(g)
    a.item.update(watched=True)

    def race():
        if b.writes:
            c.item.update(playing=True)

    c.on_read = race
    sync.process_group(g.id)
    assert g.status == "error" and not g.enabled and not g.approved
    assert b.item["watched"] and not c.item["watched"]


def test_large_auto_plan_requires_approval(trio, monkeypatch):
    users, (a, b, c) = trio
    g = sync.create_group(users)
    _approve(g)
    monkeypatch.setattr(sync, "_AUTO_LIMIT", 1)
    a.item.update(watched=True)
    sync.process_group(g.id)
    assert g.status == "preview" and not g.enabled and not g.approved
    assert not b.writes and not c.writes
