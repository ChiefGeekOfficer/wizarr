"""Automatically reuse exact remote matches without touching watch history."""

import copy
from datetime import UTC, datetime, timedelta

import pytest

from app.models import Settings, User, WatchStateDiscovery, WatchStateLink
from app.services import watchstate_discovery as discovery
from app.services.watchstate_client import WatchStateError
from app.services.watchstate_identity import BackendAccount
from tests.test_watchstate import pair  # noqa: F401


@pytest.fixture
def discovered_pair(pair, monkeypatch):  # noqa: F811
    source, target, api = pair
    api.uuid_reads = []
    api.identity_reads = []
    original_identity = api.identity

    def identity(name):
        api.identity_reads.append(name)
        return original_identity(name)

    def uuid(server_type, url, _token):
        api.uuid_reads.append((server_type, url))
        return {source.server.url: "plex-uuid", target.server.url: "emby-uuid"}.get(
            url, "another-server-uuid"
        )

    monkeypatch.setattr(api, "identity", identity)
    monkeypatch.setattr(api, "server_uuid", uuid, raising=False)
    monkeypatch.setattr(
        api,
        "server_users",
        lambda kind, *_args, **_kwargs: [
            {"id": "42", "name": source.username}
            if kind == "plex"
            else {"id": target.token, "name": target.username}
        ],
        raising=False,
    )
    monkeypatch.setattr(
        discovery,
        "_source_account",
        lambda user, _api, _configs: BackendAccount(
            user.server.server_type,
            "plex-uuid" if user.server.server_type == "plex" else "emby-uuid",
            "42" if user.server.server_type == "plex" else user.token,
            user.server.url,
            "PRIVATE-READ-ONLY-TOKEN",
        ),
    )
    return source, target, api


def complete(source, api, session):
    discovery.enqueue(source)
    discovery.process_pending(api)
    session.expire_all()
    return session.get(WatchStateDiscovery, source.id)


def assert_read_only(api, original):
    assert api.configs == original
    assert api.writes == []
    assert api.patch_calls == []
    assert api.jobs == []


def test_exact_remote_match_is_found_without_selecting_counterpart(
    session, discovered_pair
):
    source, target, api = discovered_pair
    original = copy.deepcopy(api.configs)
    result = complete(source, api, session)
    assert result.state == "matched", result.message
    link = WatchStateLink.query.one()
    assert (link.plex_user_id, link.emby_user_id) == (source.id, target.id)
    assert (link.identity, link.plex_backend, link.emby_backend) == (
        "family",
        "plex_source",
        "emby_target",
    )
    assert (link.plex_remote_id, link.emby_remote_id) == ("42", target.token)
    assert link.state == "ready"
    assert_read_only(api, original)


def test_counterpart_is_not_guessed_by_email_or_username(session, discovered_pair):
    source, target, api = discovered_pair
    target.username = "Renamed completely"
    target.email = "changed@example.net"
    session.commit()
    result = complete(source, api, session)
    assert result.state == "matched", result.message
    assert WatchStateLink.query.one().emby_user_id == target.id


def test_no_remote_match_does_not_create_identity_or_sync(session, discovered_pair):
    source, _target, api = discovered_pair
    api.configs.clear()
    result = complete(source, api, session)
    assert result.state == "missing", result.message
    assert WatchStateLink.query.count() == 0
    assert_read_only(api, {})


def test_partial_remote_identity_requires_explicit_account_choice(
    session, discovered_pair
):
    source, _target, api = discovered_pair
    del api.configs["family"]["emby_target"]
    original = copy.deepcopy(api.configs)
    result = complete(source, api, session)
    assert result.state in ("missing", "ambiguous"), result.message
    assert WatchStateLink.query.count() == 0
    assert_read_only(api, original)


def test_same_remote_user_id_on_another_server_is_not_a_match(session, discovered_pair):
    source, _target, api = discovered_pair
    api.configs["family"]["emby_target"]["uuid"] = "different-emby-server"
    original = copy.deepcopy(api.configs)
    result = complete(source, api, session)
    assert result.state in ("missing", "ambiguous"), result.message
    assert WatchStateLink.query.count() == 0
    assert_read_only(api, original)


def test_duplicate_remote_identities_need_review(session, discovered_pair):
    source, _target, api = discovered_pair
    api.configs["duplicate"] = copy.deepcopy(api.configs["family"])
    original = copy.deepcopy(api.configs)
    result = complete(source, api, session)
    assert result.state == "ambiguous", result.message
    assert WatchStateLink.query.count() == 0
    assert_read_only(api, original)


def test_duplicate_local_counterparts_are_not_arbitrarily_selected(
    session, discovered_pair
):
    source, target, api = discovered_pair
    session.add(
        User(
            username="Duplicate import",
            email=target.email,
            token=target.token,
            server=target.server,
            code="other",
        )
    )
    session.commit()
    result = complete(source, api, session)
    assert result.state == "ambiguous", result.message
    assert WatchStateLink.query.count() == 0


def test_repeated_page_open_uses_cached_discovery_without_network_or_requeue(
    session, discovered_pair
):
    source, _target, api = discovered_pair
    complete(source, api, session)
    reads = len(api.identity_reads)
    for _ in range(4):
        assert discovery.status(source)["needs_check"] is False
        row = discovery.enqueue(source)
        assert row.state == "matched"
        discovery.process_pending(api)
    assert len(api.identity_reads) == reads
    assert WatchStateLink.query.count() == 1
    assert WatchStateDiscovery.query.count() == 1


def test_expired_cache_checks_again_and_reuses_local_mapping(session, discovered_pair):
    source, _target, api = discovered_pair
    row = complete(source, api, session)
    row.checked_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=6)
    row.requested_at = row.checked_at
    session.commit()
    assert discovery.status(source)["needs_check"] is True
    before = WatchStateLink.query.one().id
    row = complete(source, api, session)
    assert row.state == "matched"
    assert WatchStateLink.query.one().id == before


def test_force_refresh_is_throttled_after_recent_check(session, discovered_pair):
    source, _target, api = discovered_pair
    complete(source, api, session)
    reads = len(api.identity_reads)
    discovery.enqueue(source, force=True)
    discovery.process_pending(api)
    assert len(api.identity_reads) == reads


@pytest.mark.parametrize(
    "state,phase", [("importing", "import"), ("review", "uncertain")]
)
def test_discovery_preserves_inflight_and_uncertain_operation_journal(
    session, discovered_pair, state, phase
):
    source, target, api = discovered_pair
    link = WatchStateLink(
        plex_user_id=source.id,
        emby_user_id=target.id,
        state=state,
        phase=phase,
        action="copy",
        command_token="a" * 64,
        command="state:import --user family --select-backend plex_source --force-full -v",
        original_flags={"plex_source": {"import": False, "export": True}},
        message="Existing operation still matters",
    )
    session.add(link)
    session.commit()
    original = {
        key: getattr(link, key)
        for key in (
            "state",
            "phase",
            "action",
            "command_token",
            "command",
            "original_flags",
            "message",
        )
    }
    complete(source, api, session)
    session.refresh(link)
    assert {key: getattr(link, key) for key in original} == original
    assert WatchStateLink.query.count() == 1
    assert api.jobs == []


def test_remote_failure_is_safe_and_retryable_without_creating_a_mapping(
    session, discovered_pair, monkeypatch
):
    source, _target, api = discovered_pair
    monkeypatch.setattr(
        api,
        "identities",
        lambda: (_ for _ in ()).throw(
            WatchStateError("connection", "WatchState is unavailable.")
        ),
    )
    row = complete(source, api, session)
    assert row.state == "error"
    assert "SECRET" not in row.message
    assert WatchStateLink.query.count() == 0
    assert discovery.status(source)["needs_check"] is False


def test_discovery_disabled_has_no_automatic_check(session, discovered_pair):
    source, _target, api = discovered_pair
    Settings.query.filter_by(key="watchstate_enabled").one().value = "false"
    session.commit()
    assert discovery.status(source)["needs_check"] is False
    with pytest.raises(ValueError):
        discovery.enqueue(source)
    assert WatchStateDiscovery.query.count() == 0
    assert api.identity_reads == []


def test_get_page_does_not_start_remote_mutations_or_jobs(
    admin_client, discovered_pair
):
    source, _target, api = discovered_pair
    response = admin_client.get(f"/users/{source.id}/watchstate")
    assert response.status_code == 200
    assert WatchStateDiscovery.query.count() == 0
    assert WatchStateLink.query.count() == 0
    assert api.identity_reads == []
    assert api.jobs == []
    assert api.writes == []


def test_autodiscovery_post_requires_admin_and_csrf(
    app, admin_client, discovered_pair, monkeypatch
):
    source, _target, api = discovered_pair
    path = f"/users/{source.id}/watchstate/discover"
    assert app.test_client().post(path).status_code in (302, 401, 403)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert admin_client.post(path).status_code == 400
    assert WatchStateDiscovery.query.count() == 0
    assert api.jobs == []


def test_autodiscovery_post_queues_then_returns_cached_result_without_remote_write(
    admin_client, session, discovered_pair
):
    source, _target, api = discovered_pair
    path = f"/users/{source.id}/watchstate/discover"
    response = admin_client.post(path, headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert response.json["state"] == "queued"
    assert api.identity_reads == []
    discovery.process_pending(api)
    response = admin_client.post(path, headers={"Accept": "application/json"})
    assert response.status_code == 200
    assert response.json["state"] == "matched"
    assert WatchStateDiscovery.query.count() == 1
    assert WatchStateLink.query.count() == 1
    assert api.writes == []
    assert api.jobs == []


def test_opening_emby_user_discovers_exact_existing_plex_counterpart(
    session, discovered_pair, monkeypatch
):
    source, target, api = discovered_pair
    monkeypatch.setattr(
        discovery,
        "list_plex_candidates",
        lambda _user: [{"id": "42", "name": source.username, "email": source.email}],
    )
    result = complete(target, api, session)
    assert result.state == "matched", result.message
    link = WatchStateLink.query.one()
    assert link.plex_user_id == source.id
    assert link.emby_user_id == target.id
    assert api.jobs == []
    assert api.writes == []


def test_missing_match_does_not_adopt_a_same_email_local_user(session, discovered_pair):
    source, target, api = discovered_pair
    api.configs["family"]["emby_target"]["user"] = "different-remote-user"
    # Identical names/emails remain insufficient when the authoritative IDs differ.
    target.username = source.username
    target.email = source.email
    session.commit()
    result = complete(source, api, session)
    assert result.state == "ambiguous", result.message
    assert WatchStateLink.query.count() == 0


def test_source_or_connection_changes_invalidate_cached_match(session, discovered_pair):
    source, _target, api = discovered_pair
    complete(source, api, session)
    assert discovery.status(source)["needs_check"] is False
    source.server.url = "http://changed-plex.invalid"
    session.commit()
    assert discovery.status(source)["needs_check"] is True


def test_unavailable_connection_gives_terminal_retryable_discovery_status(
    session, discovered_pair
):
    source, _target, _api = discovered_pair
    discovery.enqueue(source)
    discovery.connection_failed()
    row = session.get(WatchStateDiscovery, source.id)
    assert row.state == "error"
    assert row.checked_at is not None
    assert discovery.status(source)["active"] is False
    assert discovery.status(source)["needs_check"] is False


def test_deleted_source_removes_discovery_cache_without_orphan_work(
    session, discovered_pair
):
    source, _target, api = discovered_pair
    discovery.enqueue(source)
    session.delete(source)
    session.commit()
    discovery.process_pending(api)
    assert WatchStateDiscovery.query.count() == 0
    assert api.identity_reads == []


@pytest.mark.parametrize("state,phase", [("review", None), ("error", "failed")])
def test_automatic_lookup_preserves_last_sync_outcome(
    session, discovered_pair, state, phase
):
    source, target, api = discovered_pair
    link = WatchStateLink(
        plex_user_id=source.id,
        emby_user_id=target.id,
        identity="family",
        plex_backend="plex_source",
        emby_backend="emby_target",
        state=state,
        phase=phase,
        action="copy",
        command_token="b" * 64,
        command="state:export --user family --select-backend emby_target --force-full -v",
        message="Last sync needs attention; some items were not verified.",
    )
    session.add(link)
    session.commit()
    complete(source, api, session)
    session.refresh(link)
    assert link.state == state
    assert link.message == "Last sync needs attention; some items were not verified."
    assert link.command_token == "b" * 64


def test_ambiguous_refresh_removes_stale_ready_sync_controls(session, discovered_pair):
    source, _target, api = discovered_pair
    row = complete(source, api, session)
    row.checked_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=6)
    row.requested_at = row.checked_at
    session.commit()
    api.configs["duplicate"] = copy.deepcopy(api.configs["family"])
    row = complete(source, api, session)
    assert row.state == "ambiguous"
    link = WatchStateLink.query.one()
    assert link.state == "review"
    assert link.identity is None
    assert link.plex_backend is None
    assert link.emby_backend is None


@pytest.mark.parametrize(
    "profiles",
    [
        [{"id": "42", "name": "Family", "email": "other@example.com"}],
        [{"id": "42", "name": "Other", "email": "family@example.com"}],
        [
            {"id": "42", "name": "Family", "email": "family@example.com"},
            {"id": "43", "name": "Family", "email": "family@example.com"},
        ],
    ],
)
def test_plex_source_resolution_refuses_partial_or_duplicate_profile_matches(
    pair,  # noqa: F811
    monkeypatch,
    profiles,
):
    source, _target, api = pair
    monkeypatch.setattr(api, "server_uuid", lambda *_: "plex-uuid", raising=False)
    monkeypatch.setattr(discovery, "list_plex_candidates", lambda _user: profiles)
    with pytest.raises(WatchStateError, match="exact Plex account"):
        discovery._source_account(source, api, api.configs)


def test_plex_source_resolution_uses_verified_remote_numeric_id(pair, monkeypatch):  # noqa: F811
    source, _target, api = pair
    monkeypatch.setattr(api, "server_uuid", lambda *_: "plex-uuid", raising=False)
    monkeypatch.setattr(
        discovery,
        "list_plex_candidates",
        lambda _user: [{"id": "42", "name": source.username, "email": source.email}],
    )
    account = discovery._source_account(source, api, api.configs)
    assert account.user_id == "42"
    assert account.server_id == "plex-uuid"
    assert account.token == ""


def test_saved_plex_numeric_id_still_requires_current_server_membership(
    session,
    pair,  # noqa: F811
    monkeypatch,
):
    source, target, api = pair
    session.add(
        WatchStateLink(
            plex_user_id=source.id,
            emby_user_id=target.id,
            plex_remote_id="42",
            plex_server_uuid="plex-uuid",
            state="ready",
        )
    )
    session.commit()
    monkeypatch.setattr(api, "server_uuid", lambda *_: "plex-uuid", raising=False)
    monkeypatch.setattr(
        discovery,
        "list_plex_candidates",
        lambda _user: [{"id": "99", "name": source.username, "email": source.email}],
    )
    with pytest.raises(WatchStateError, match="exact Plex account"):
        discovery._source_account(source, api, api.configs)


def test_remote_read_cannot_overwrite_copy_queued_during_discovery(
    session, discovered_pair, monkeypatch
):
    from app.services import watchstate

    source, target, api = discovered_pair
    complete(source, api, session)
    link = WatchStateLink.query.one()
    row = session.get(WatchStateDiscovery, source.id)
    row.checked_at = row.requested_at = datetime.now(UTC).replace(
        tzinfo=None
    ) - timedelta(minutes=6)
    session.commit()
    original = api.identity
    calls = 0

    def identity(name):
        nonlocal calls
        calls += 1
        result = original(name)
        if calls == 2:
            watchstate.queue_pair(source, target, "copy")
        return result

    monkeypatch.setattr(api, "identity", identity)
    complete(source, api, session)
    session.refresh(link)
    assert link.state == "queued"
    assert link.action == "copy"
    assert api.writes == api.jobs == []


def test_plex_source_and_counterpart_share_title_and_email_matching(
    session,
    pair,  # noqa: F811
    monkeypatch,
):
    source, _target, api = pair
    source.username = "Family Display"
    source.email = "FAMILY@EXAMPLE.COM"
    session.commit()
    monkeypatch.setattr(api, "server_uuid", lambda *_: "plex-uuid", raising=False)
    profiles = [
        {
            "id": "42",
            "name": "different_login",
            "title": " family display ",
            "email": "family@example.com",
        }
    ]
    monkeypatch.setattr(discovery, "list_plex_candidates", lambda _user: profiles)
    account = discovery._source_account(source, api, api.configs)
    assert account.user_id == "42"
    backend = {"type": "plex", "uuid": "plex-uuid", "user": "42"}
    assert discovery._counterpart(api, backend).id == source.id
    duplicate = User(
        username="different_login",
        email=source.email,
        server_id=source.server_id,
        token="other-local-id",
        code="other",
    )
    session.add(duplicate)
    session.commit()
    assert discovery._counterpart(api, backend) is None
    session.delete(duplicate)
    session.commit()
    profiles[0]["email"] = ""
    assert discovery._counterpart(api, backend) is None
    with pytest.raises(WatchStateError):
        discovery._source_account(source, api, api.configs)
