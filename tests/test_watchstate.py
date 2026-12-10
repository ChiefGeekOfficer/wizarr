"""Durable orchestration, invite boundaries and honest synchronization status."""

import copy
import shlex
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models import Identity, Invitation, MediaServer, Settings, User, WatchStateLink
from app.services import watchstate as service
from app.services.watchstate_client import WatchStateError
from app.services.watchstate_identity import BackendAccount
from app.services.watchstate_identity import resolve_accounts as real_resolve_accounts
from tests.test_watchstate_identity import MemoryWatchState

SUCCESS_IMPORT = (
    "Imported 'family' play states: 8 added, 2 updated, 0 failed (movies); "
    "11 added, 3 updated, 0 failed (episodes).\n"
    "Import process completed in '15.407's for all users."
)


class FakeWatchState(MemoryWatchState):
    def __init__(self, configs=None):
        super().__init__(configs)
        self.jobs = []
        self.outputs = {}
        self.patch_calls = []
        self.lose_submit_response = False

    def check_version(self):
        return "1.11.1"

    def update_sync(self, identity, name, *, import_enabled, export_enabled):
        self.patch_calls.append((identity, name, import_enabled, export_enabled))
        self.configs[identity][name]["import"]["enabled"] = import_enabled
        self.configs[identity][name]["export"]["enabled"] = export_enabled

    def commands(self):
        return copy.deepcopy(self.jobs)

    def start_command(self, command):
        token = f"{len(self.jobs) + 1:064x}"
        self.jobs.append(
            {
                "token": token,
                "command": command,
                "status": "queued",
                "exit_code": None,
                "outcome": None,
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
        if self.lose_submit_response:
            raise WatchStateError(
                "connection", "Connection lost after accepting command"
            )
        return {"token": token}

    def complete(self, output=None, exit_code=0):
        if output is None:
            args = shlex.split(self.jobs[-1]["command"])
            identity = args[args.index("--user") + 1]
            backends = [
                args[i + 1]
                for i, value in enumerate(args)
                if value == "--select-backend"
            ]
            output = (
                "\n".join(
                    f"Importing '{identity}@{name}' metadata & play state changes."
                    for name in backends
                )
                + "\n"
                + SUCCESS_IMPORT
            )
        self.jobs[-1].update(
            status="completed",
            exit_code=exit_code,
            outcome="success" if exit_code == 0 else "failure",
        )
        self.outputs[self.jobs[-1]["token"]] = output

    def command_output(self, token):
        return self.outputs[token]

    def tasks(self):
        return [
            {
                "name": "import",
                "enabled": True,
                "command": "state:import",
                "args": "-v",
                "timer": "*/5 * * * *",
                "next_run": "2030-01-01T00:00:00Z",
            },
            {
                "name": "export",
                "enabled": True,
                "command": "state:export",
                "args": "-v",
                "timer": "*/5 * * * *",
                "next_run": "2030-01-01T00:00:00Z",
            },
        ]

    def cancel_command(self, token):
        job = next(job for job in self.jobs if job["token"] == token)
        job.update(status="completed", outcome="cancelled", exit_code=130)


@pytest.fixture
def pair(session, monkeypatch):
    plex_server = MediaServer(
        name="Family Plex",
        server_type="plex",
        url="http://plex.invalid",
        api_key="PLEX-ADMIN",
    )
    emby_server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="http://emby.invalid",
        api_key="EMBY-ADMIN",
    )
    source = User(
        username="Family",
        email="family@example.com",
        token="PLEX-TOKEN",
        code="original",
        server=plex_server,
    )
    destination = User(
        username="FamilyEmby",
        email="family@example.com",
        token="exact-emby-id",
        code="new",
        server=emby_server,
    )
    session.add_all([source, destination])
    session.commit()
    service.save_config(
        {
            "url": "http://watchstate.invalid",
            "api_key": "WATCHSTATE-SECRET",
            "enabled": "on",
            "default_mode": "map",
            "auto_invites": "on",
        }
    )
    plex = BackendAccount("plex", "plex-uuid", "42", plex_server.url, "PLEX-CHILD")
    emby = BackendAccount(
        "emby", "emby-uuid", destination.token, emby_server.url, "EMBY-ADMIN"
    )
    fake = FakeWatchState(
        {"family": {"plex_source": plex.payload(), "emby_target": emby.payload()}}
    )
    monkeypatch.setattr(service, "client", lambda: fake)
    monkeypatch.setattr(
        "app.services.watchstate_identity.resolve_accounts",
        lambda *_args, **_kwargs: (plex, emby),
    )
    return source, destination, fake


def refreshed(session, link):
    session.expire_all()
    return session.get(WatchStateLink, link.id)


def test_api_key_is_encrypted_and_public_configuration_omits_it(pair):
    stored = Settings.query.filter_by(key="watchstate_key").one().value
    assert stored != "WATCHSTATE-SECRET"
    assert "WATCHSTATE-SECRET" not in repr(service.config())
    assert "key" not in service.config()


def test_queue_deduplicates_repeated_actions_for_active_pair(pair):
    source, destination, fake = pair
    first = service.queue_pair(source, destination, "copy")
    second = service.queue_pair(destination, source, "copy")
    assert first.id == second.id
    assert WatchStateLink.query.count() == 1
    assert first.state == "queued"
    assert fake.jobs == []


def test_inspect_existing_mapping_preserves_all_remote_settings(app, session, pair):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "inspect")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "ready"
    assert link.identity == "family"
    assert link.plex_remote_id == "42"
    assert link.emby_remote_id == "exact-emby-id"
    assert fake.configs == before
    assert fake.jobs == []


def test_one_time_copy_runs_import_then_scoped_export_and_restores_flags(
    app, session, pair
):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "importing", link.message
    assert (
        fake.jobs[0]["command"]
        == "state:import --user family --select-backend plex_source --force-full -v"
    )
    assert fake.configs["family"]["emby_target"]["export"]["enabled"] is False
    fake.complete()
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "exporting", link.message
    assert (
        fake.jobs[1]["command"]
        == "state:export --user family --select-backend emby_target --force-full -v --jsonl"
    )
    fake.complete("Export mode ended for 'family: emby_target' in '1.2's.")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "ready"
    assert "One-time sync completed" in link.message
    assert link.message == service.COPY_COMPLETED_MESSAGE
    assert "Export counts are unavailable" in service.result_view(link)["message"]
    assert link.result_details["import"]["status"] == "completed"
    assert link.result_details["import"]["counts"]["movies_failed"] == 0
    assert link.result_details["export"]["status"] == "completed"
    assert "counts" not in link.result_details["export"]
    assert fake.configs == before


def test_two_way_imports_both_histories_before_enabling_exports(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "two_way")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "importing", link.message
    assert (
        "--select-backend plex_source --select-backend emby_target"
        in fake.jobs[0]["command"]
    )
    for backend in fake.configs["family"].values():
        assert backend["import"]["enabled"] is True
        assert backend["export"]["enabled"] is False
    fake.complete()
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "ready", link.message
    assert link.mode == "two_way"
    for backend in fake.configs["family"].values():
        assert backend["import"]["enabled"] is True
        assert backend["export"]["enabled"] is True


def test_two_way_with_disabled_schedule_requires_review_instead_of_claiming_ready(
    app, session, pair, monkeypatch
):
    source, destination, fake = pair
    tasks = fake.tasks()
    tasks[1]["enabled"] = False
    monkeypatch.setattr(fake, "tasks", lambda: tasks)
    link = service.queue_pair(source, destination, "two_way")
    service.process_pending(app)
    fake.complete()
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "review"
    assert link.mode == "two_way"
    assert "schedule" in link.message
    assert "could not be confirmed" in link.message


def test_disabled_user_can_still_pause_sync(app, session, pair):
    source, destination, fake = pair
    source.is_disabled = True
    for backend in fake.configs["family"].values():
        backend["import"]["enabled"] = True
        backend["export"]["enabled"] = True
    session.commit()
    link = service.queue_pair(source, destination, "pause")
    service.process_pending(app)
    assert refreshed(session, link).state == "ready"
    for backend in fake.configs["family"].values():
        assert backend["import"]["enabled"] is False
        assert backend["export"]["enabled"] is False


@pytest.mark.parametrize(
    "output",
    [
        "Command state:import is already running.",
        "Imported 'family' play states: 8 added, 2 updated, 1 failed (movies); 11 added, 3 updated, 0 failed (episodes).",
        "ERROR failed to fetch media state",
    ],
)
def test_exit_zero_with_skipped_work_or_item_errors_never_starts_export(
    app, session, pair, output
):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    assert refreshed(session, link).state == "importing"
    fake.complete(output)
    service.process_pending(app)
    assert refreshed(session, link).state in ("error", "review")
    assert len(fake.jobs) == 1
    assert fake.configs == before


def test_existing_running_sync_delays_submission_without_duplicate_job(
    app, session, pair
):
    source, destination, fake = pair
    fake.jobs.append(
        {"token": "a" * 64, "command": "state:import", "status": "running"}
    )
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    assert refreshed(session, link).state == "processing"
    assert len(fake.jobs) == 1
    service.process_pending(app)
    assert len(fake.jobs) == 1


def test_lost_submission_response_never_replays_command(app, session, pair):
    source, destination, fake = pair
    fake.lose_submit_response = True
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "review"
    assert link.phase == "uncertain"
    assert len(fake.jobs) == 1
    service.process_pending(app)
    assert len(fake.jobs) == 1
    with pytest.raises(ValueError, match="previous command"):
        service.queue_pair(source, destination, "copy")


def test_interrupted_submission_journal_never_creates_second_job(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    link.state = "submitting"
    link.phase = "import"
    session.commit()
    service.process_pending(app)
    assert refreshed(session, link).state == "review"
    assert link.phase == "uncertain"
    assert fake.jobs == []


def test_transient_status_failure_keeps_tracking_same_job(
    app, session, pair, monkeypatch
):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    token = refreshed(session, link).command_token
    original = fake.commands

    def unavailable():
        raise WatchStateError("connection", "WatchState could not be reached.")

    monkeypatch.setattr(fake, "commands", unavailable)
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "importing"
    assert link.command_token == token
    assert len(fake.jobs) == 1
    monkeypatch.setattr(fake, "commands", original)
    fake.complete()
    service.process_pending(app)
    assert refreshed(session, link).state == "exporting"
    assert len(fake.jobs) == 2


def test_ambiguous_submission_can_recover_exact_job_without_resubmitting(
    app, session, pair
):
    source, destination, fake = pair
    fake.lose_submit_response = True
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link = refreshed(session, link)
    service.queue_recovery(link, "recover", fake.jobs[0]["token"])
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "importing"
    assert link.command_token == fake.jobs[0]["token"]
    assert len(fake.jobs) == 1


def test_recovery_rejects_token_for_another_command(app, session, pair):
    source, destination, fake = pair
    fake.lose_submit_response = True
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link = refreshed(session, link)
    fake.jobs.append(
        {
            "token": "b" * 64,
            "command": "state:import --user someone_else --select-backend plex --force-full",
            "status": "running",
        }
    )
    service.queue_recovery(link, "recover", "b" * 64)
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "review"
    assert link.phase == "uncertain"
    assert "does not match" in link.message
    assert len(fake.jobs) == 2


def test_recovery_rejects_old_identical_command(app, session, pair):
    source, destination, fake = pair
    fake.lose_submit_response = True
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link = refreshed(session, link)
    fake.jobs[0]["created_at"] = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    service.queue_recovery(link, "recover", fake.jobs[0]["token"])
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "review"
    assert link.phase == "uncertain"
    assert len(fake.jobs) == 1


def test_account_mapping_changed_during_import_never_exports_to_replacement(
    app, session, pair
):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    assert refreshed(session, link).state == "importing"
    fake.configs["family"]["emby_target"]["user"] = "someone-else"
    fake.complete()
    service.process_pending(app)
    assert refreshed(session, link).state in ("error", "review")
    assert len(fake.jobs) == 1


def test_deleted_user_keeps_job_journal_and_stops_before_export(app, session, pair):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link_id = link.id
    token = refreshed(session, link).command_token
    session.delete(destination)
    session.commit()
    session.expire_all()
    saved = session.get(WatchStateLink, link_id)
    assert saved is not None
    assert saved.emby_user_id is None
    assert saved.command_token == token
    assert saved.original_flags
    service.process_pending(app)
    service.process_pending(app)
    saved = refreshed(session, saved)
    assert saved.state in ("error", "review")
    assert len(fake.jobs) == 1
    assert fake.configs == before


def test_abandon_refuses_running_job_then_restores_flags_after_it_finishes(
    app, session, pair
):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    fake.lose_submit_response = True
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    link = refreshed(session, link)
    service.queue_recovery(link, "abandon")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.phase == "uncertain"
    assert "still queued or running" in link.message
    fake.complete()
    service.queue_recovery(link, "abandon")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.phase is None
    assert link.command_token is None
    assert link.original_flags is None
    assert fake.configs == before
    assert len(fake.jobs) == 1


def test_overlapping_backend_prefix_never_starts_a_sync(app, session, pair):
    source, destination, fake = pair
    fake.configs["family"]["plex_source_extra"] = {
        "type": "plex",
        "uuid": "other-uuid",
        "user": "55",
        "import": {"enabled": False},
        "export": {"enabled": False},
    }
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    assert refreshed(session, link).state == "error"
    assert fake.jobs == []


def test_automatic_two_way_default_preserves_an_existing_mapping(app, session, pair):
    source, destination, fake = pair
    fake.configs["family"]["plex_source"]["import"]["enabled"] = True
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "two_way", automatic=True)
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "ready"
    assert link.action == "inspect"
    assert fake.configs == before
    assert fake.jobs == []


def test_automatic_two_way_resumes_after_its_new_mapping_was_created(
    app, session, pair, monkeypatch
):
    source, destination, fake = pair
    fake.configs = {}
    link = service.queue_pair(source, destination, "two_way", automatic=True)
    original = service._check_mapping

    def interrupted(api, current, create=False):
        result = original(api, current, create=create)
        if create:
            raise SystemExit("Simulated process restart after remote mapping commit")
        return result

    monkeypatch.setattr(service, "_check_mapping", interrupted)
    with pytest.raises(SystemExit):
        service.process_pending(app)
    assert len(fake.configs) == 1
    monkeypatch.setattr(service, "_check_mapping", original)
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "importing", link.message
    assert link.action == "two_way"
    assert len(fake.jobs) == 1


def test_disabled_invitation_source_does_not_block_other_jobs(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "inspect")
    source_server, destination_server = source.server, destination.server
    other = User(
        username="Disabled",
        email="disabled@example.com",
        token="disabled",
        code="old",
        server=source_server,
        is_disabled=True,
    )
    other_emby = User(
        username="DisabledEmby",
        email="disabled@example.com",
        token="disabled-emby",
        code="new",
        server=destination_server,
    )
    session.add_all([other, other_emby])
    session.flush()
    invitation = Invitation(
        code="DISABLED",
        source_user_id=other.id,
        watchstate_mode="map",
        watchstate_source_email=other.email,
        used=True,
    )
    invitation.servers = [destination.server]
    invitation.users = [other_emby]
    session.add(invitation)
    session.commit()
    service.process_pending(app)
    assert refreshed(session, link).state == "ready"
    invalid = WatchStateLink.query.filter_by(plex_user_id=other.id).one()
    assert invalid.state == "review"
    assert fake.jobs == []


def test_invite_snapshot_preserves_mode_and_does_not_enable_old_invites(pair):
    source, destination, _fake = pair
    fields = service.snapshot_invitation(
        {"recipient_email": "family@example.com"}, source.id, [destination.server]
    )
    assert fields == {
        "watchstate_mode": "map",
        "watchstate_source_email": "family@example.com",
    }
    old = Invitation(code="OLDINVITE")
    assert old.watchstate_mode is None
    assert (
        service.snapshot_invitation({}, None, [destination.server])["watchstate_mode"]
        is None
    )


def test_auto_matching_rejects_unlimited_invites(pair):
    source, destination, _fake = pair
    with pytest.raises(ValueError, match="single-use"):
        service.snapshot_invitation(
            {"recipient_email": source.email, "unlimited": "on"},
            source.id,
            [destination.server],
        )


def test_accepted_invite_creates_one_mapping_without_blocking_account_completion(
    session, pair
):
    source, destination, _fake = pair
    invitation = Invitation(
        code="MIGRATION",
        source_user_id=source.id,
        watchstate_mode="map",
        watchstate_source_email=source.email,
        used=True,
    )
    invitation.servers = [destination.server]
    invitation.users = [destination]
    session.add(invitation)
    session.commit()
    service.discover_invites()
    service.discover_invites()
    link = WatchStateLink.query.one()
    assert link.action == "create"
    assert link.state == "queued"
    assert link.plex_user_id == source.id
    assert link.emby_user_id == destination.id
    assert invitation.used is True


def test_forwarded_invite_or_changed_email_requires_manual_pair_review(session, pair):
    source, destination, fake = pair
    destination.email = "other-person@example.com"
    invitation = Invitation(
        code="FORWARDED",
        source_user_id=source.id,
        watchstate_mode="two_way",
        watchstate_source_email=source.email,
        used=True,
    )
    invitation.servers = [destination.server]
    invitation.users = [destination]
    session.add(invitation)
    session.commit()
    service.discover_invites()
    link = WatchStateLink.query.one()
    assert link.state == "review"
    assert fake.jobs == []
    assert fake.writes == []


@pytest.mark.parametrize("method", ["get", "post"])
def test_watchstate_routes_require_administrator(client, pair, method):
    source, _destination, fake = pair
    for path in ("/settings/watchstate", f"/users/{source.id}/watchstate"):
        response = getattr(client, method)(path)
        assert response.status_code in (302, 401)
    assert fake.jobs == []
    assert fake.writes == []


def test_admin_user_page_renders_actions_without_exposing_credentials(
    admin_client, pair
):
    source, destination, fake = pair
    response = admin_client.get(f"/users/{source.id}/watchstate")
    assert response.status_code == 200
    assert "Looking for an existing match" in response.text
    assert "watchstate-discovery" in response.text
    assert "Select an account" not in response.text
    assert "Create watch-history match" not in response.text
    for secret in (
        "WATCHSTATE-SECRET",
        "PLEX-ADMIN",
        "EMBY-ADMIN",
        source.token,
        destination.token,
    ):
        assert secret not in response.text
    assert fake.jobs == []


def test_settings_page_and_connection_test_never_render_saved_key(admin_client, pair):
    for response in (
        admin_client.get("/settings/watchstate"),
        admin_client.post("/settings/watchstate", data={"action": "test"}),
    ):
        assert response.status_code == 200
        assert "WATCHSTATE-SECRET" not in response.text
        assert 'type="password"' in response.text
    assert "saved API key works" in response.text


def test_all_admin_writes_require_csrf(app, admin_client, pair, monkeypatch):
    source, destination, fake = pair
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert (
        admin_client.post("/settings/watchstate", data={"action": "test"}).status_code
        == 400
    )
    assert (
        admin_client.post(
            f"/users/{source.id}/watchstate",
            data={"action": "inspect", "target_user_id": destination.id},
        ).status_code
        == 400
    )
    assert WatchStateLink.query.count() == 0
    assert fake.jobs == []


@pytest.mark.parametrize("action", ["copy", "two_way", "pause"])
def test_state_mutating_actions_require_explicit_acknowledgement(
    admin_client, pair, action
):
    source, destination, fake = pair
    response = admin_client.post(
        f"/users/{source.id}/watchstate",
        data={"action": action, "target_user_id": destination.id},
    )
    assert response.status_code == 200
    assert "Confirm the sync changes" in response.text
    assert WatchStateLink.query.count() == 0
    assert fake.jobs == []


def test_admin_inspect_queues_without_remote_writes_on_http_request(admin_client, pair):
    source, destination, fake = pair
    response = admin_client.post(
        f"/users/{source.id}/watchstate",
        data={"action": "inspect", "target_user_id": destination.id},
    )
    assert response.status_code == 302
    link = WatchStateLink.query.one()
    assert link.state == "queued"
    assert fake.jobs == []
    assert fake.writes == []
    status = admin_client.get(response.location)
    assert status.status_code == 200
    assert "watchstate-status.js" in status.text
    assert "data-watchstate-countdown" not in status.text
    assert "/watchstate/events" in status.text


def test_unrelated_users_cannot_reuse_a_mapping_action(admin_client, session, pair):
    source, destination, _fake = pair
    link = service.queue_pair(source, destination, "inspect")
    outsider = User(
        username="Outsider",
        email="other@example.com",
        token="other",
        code="other",
        server=source.server,
    )
    session.add(outsider)
    session.commit()
    response = admin_client.post(
        f"/users/{outsider.id}/watchstate",
        data={"action": "inspect", "link_id": link.id},
    )
    assert response.status_code == 404
    assert WatchStateLink.query.count() == 1


def test_removed_counterpart_remains_visible_without_broken_actions(
    admin_client, session, pair
):
    source, destination, _fake = pair
    link = service.queue_pair(source, destination, "inspect")
    link.state = "error"
    session.delete(destination)
    session.commit()
    response = admin_client.get(f"/users/{source.id}/watchstate")
    assert response.status_code == 200
    assert "Account unavailable" in response.text
    response = admin_client.post(
        f"/users/{source.id}/watchstate", data={"action": "inspect", "link_id": link.id}
    )
    assert response.status_code == 200
    assert "Both accounts need a media server" in response.text


def test_same_platform_pair_is_rejected(admin_client, session, pair):
    source, _destination, _fake = pair
    other = User(
        username="OtherPlex", token="other", code="other", server=source.server
    )
    session.add(other)
    session.commit()
    response = admin_client.post(
        f"/users/{source.id}/watchstate",
        data={"action": "inspect", "target_user_id": other.id},
    )
    assert response.status_code == 200
    assert "one Plex account and one Emby account" in response.text
    assert WatchStateLink.query.count() == 0


@pytest.mark.parametrize(
    "mode,auto", [("off", False), ("map", True), ("two_way", True)]
)
def test_one_invitation_setting_maps_to_effective_automatic_behavior(pair, mode, auto):
    service.save_config(
        {
            "url": "http://watchstate.invalid",
            "enabled": "on",
            "invitation_default": mode,
            "acknowledge": "on",
        }
    )
    assert service.config()["default_mode"] == mode
    assert service.config()["auto_invites"] is auto


def test_settings_have_one_invitation_default_not_a_redundant_enable_checkbox(
    admin_client, pair
):
    response = admin_client.get("/settings/watchstate")
    assert 'name="invitation_default"' in response.text
    assert 'name="auto_invites"' not in response.text
    assert "After Plex → Emby signup" in response.text


def test_successful_title_words_do_not_prevent_emby_export(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete()
    token = fake.jobs[-1]["token"]
    fake.outputs[token] = (
        "12/09,18:31:56 NOTICE logger [N] Added '#123: Failure to Launch (2006)' by 'family@plex_source'.\n"
        + fake.outputs[token]
    )
    service.process_pending(app)
    assert refreshed(session, link).state == "exporting"
    assert len(fake.jobs) == 2
    fake.complete("Export mode ended for 'family: emby_target' in '1.2's.")
    service.process_pending(app)
    assert refreshed(session, link).state == "ready"
    assert "One-time sync completed" in link.message


def test_import_warning_explains_export_did_not_start(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete(
        "12/09,18:31:56 ERROR logger Could not fetch state. SECRET-NOT-FOR-UI"
    )
    service.process_pending(app)
    link = refreshed(session, link)
    assert "Emby export was not started" in link.message
    assert "SECRET-NOT-FOR-UI" not in link.message
    assert len(fake.jobs) == 1


def test_failed_import_preserves_safe_counts_and_never_exports(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete(
        "Imported 'family' play states: 10 added, 2 updated, 3 failed (movies); "
        "20 added, 4 updated, 5 failed (episodes).\n"
        "ERROR logger Private response https://secret.invalid/?token=DO-NOT-SAVE"
    )
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "error"
    assert len(fake.jobs) == 1
    result = service.result_view(link)
    assert result["phases"][0]["status"] == "review"
    assert result["phases"][0]["counts"]["movies_failed"] == 3
    assert "DO-NOT-SAVE" not in str(result)
    assert "3 movie and 5 episode" in result["phases"][0]["reason"]


def test_new_copy_clears_previous_run_phase_results(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    link.state = "ready"
    link.result_details = {"export": {"status": "completed"}}
    session.commit()
    link = service.queue_pair(source, destination, "copy")
    assert link.result_details is None


def test_legacy_success_presentation_does_not_hide_real_review_or_mutate_journal():
    from types import SimpleNamespace

    link = SimpleNamespace(
        action="copy",
        state="review",
        phase=None,
        message=service.LEGACY_COPY_MESSAGE,
        result_details=None,
    )
    view = service.result_view(link)
    assert view["state"] == "ready"
    assert view["legacy_completion"] is True
    assert view["completed_copy"] is True
    assert view["phases"] == []
    assert link.state == "review"
    link.message = "WatchState logged a warning."
    assert service.result_view(link)["state"] == "review"
    link.message = service.LEGACY_COPY_MESSAGE
    link.phase = "uncertain"
    assert service.result_view(link)["state"] == "review"


def test_failed_job_records_exit_code_without_remote_payload(app, session, pair):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete("SECRET RAW LOG", exit_code=7)
    service.process_pending(app)
    link = refreshed(session, link)
    details = link.result_details["import"]
    assert details["status"] == "failed"
    assert details["exit_code"] == 7
    assert "SECRET" not in str(service.result_view(link))
    assert len(fake.jobs) == 1


def test_export_warning_keeps_import_counts_and_restores_flags(app, session, pair):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete()
    service.process_pending(app)
    fake.complete("WARNING logger A remote response contained SECRET")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "error"
    assert link.result_details["import"]["status"] == "completed"
    assert link.result_details["import"]["counts"]["movies_failed"] == 0
    assert link.result_details["export"]["status"] == "review"
    assert "Emby export needs review" in link.message
    assert "SECRET" not in str(service.result_view(link))
    assert fake.configs == before


@pytest.mark.parametrize(
    "state,phase,details,completed",
    [
        ("ready", None, None, False),
        ("ready", None, {"import": {"status": "completed"}}, False),
        (
            "ready",
            None,
            {"import": {"status": "completed"}, "export": {"status": "review"}},
            False,
        ),
        (
            "ready",
            None,
            {"import": {"status": "completed"}, "export": {"status": "completed"}},
            True,
        ),
        (
            "error",
            None,
            {"import": {"status": "completed"}, "export": {"status": "completed"}},
            False,
        ),
        (
            "ready",
            "uncertain",
            {"import": {"status": "completed"}, "export": {"status": "completed"}},
            False,
        ),
    ],
)
def test_copy_badge_requires_both_completed_phases(state, phase, details, completed):
    from types import SimpleNamespace

    link = SimpleNamespace(
        action="copy",
        state=state,
        phase=phase,
        message="Existing match found",
        result_details=details,
    )
    assert service.result_view(link)["completed_copy"] is completed


def test_invalid_provisional_plex_choice_can_be_corrected_before_mapping(session, pair):
    source, destination, _fake = pair
    link = service.queue_pair(source, destination, "inspect", plex_remote_id="999")
    link.state = "error"
    session.commit()
    corrected = service.queue_pair(source, destination, "inspect", plex_remote_id="42")
    assert corrected.id == link.id
    assert corrected.plex_remote_id == "42"
    assert corrected.state == "queued"


@pytest.mark.parametrize(
    "evidence",
    [
        {"identity": "family"},
        {"plex_server_uuid": "plex-uuid"},
        {"command": "state:import"},
        {"command_token": "saved-token", "phase": "failed"},
        {"original_flags": {"plex": {"import": True}}},
        {"result_details": {"import": {"status": "completed"}}},
    ],
)
def test_verified_or_journaled_plex_choice_cannot_be_replaced(session, pair, evidence):
    source, destination, _fake = pair
    link = service.queue_pair(source, destination, "inspect", plex_remote_id="999")
    link.state = "error"
    for key, value in evidence.items():
        setattr(link, key, value)
    session.commit()
    with pytest.raises(ValueError, match="different Plex user ID"):
        service.queue_pair(source, destination, "inspect", plex_remote_id="42")
    assert link.plex_remote_id == "999"


@pytest.mark.parametrize("state", service.ACTIVE)
def test_plex_selection_is_locked_during_every_active_operation(session, pair, state):
    source, destination, _fake = pair
    link = service.queue_pair(source, destination, "inspect", plex_remote_id="999")
    link.state = state
    session.commit()
    assert service.can_choose_plex(link) is False


def test_plex_selection_allowed_only_for_unverified_idle_pair(session, pair):
    assert service.can_choose_plex(None) is True
    source, destination, _fake = pair
    link = service.queue_pair(source, destination, "inspect", plex_remote_id="999")
    link.state = "error"
    session.commit()
    assert service.can_choose_plex(link) is True
    link.instance_url = "http://watchstate.invalid"
    assert service.can_choose_plex(link) is False
    link.instance_url = None
    link.mode = "two_way"
    assert service.can_choose_plex(link) is False


@pytest.mark.parametrize("reverse", [False, True])
def test_create_retry_coalesces_exact_home_external_account_without_sync(
    app, session, pair, monkeypatch, reverse
):
    """Exercise the worker with real resolution, not the pair fixture's stub."""
    from app.services import watchstate_identity as identity

    source, destination, fake = pair
    fake.configs.clear()
    home = {
        "id": 42,
        "type": "H",
        "uuid": "exact-user-uuid",
        "name": "family_display",
        "guest": False,
        "protected": False,
        "pinRequired": False,
        "token": "HOME-EXACT-USER-TOKEN",
    }
    external = {
        "id": "42",
        "type": "E",
        "uuid": "exact-user-uuid",
        "name": "family_login",
        "guest": False,
        "protected": False,
        "token": "DIFFERENT-EXTERNAL-TOKEN",
    }
    rows = [home, external] if not reverse else [external, home]
    rows.insert(
        0, {"id": 99, "type": "H", "uuid": "other", "token": "OTHER-ACCOUNT-TOKEN"}
    )
    probes = []

    def users(kind, _url, _token, uuid, *, target_user=None, tokens=False):
        probes.append((kind, uuid, target_user, tokens))
        return rows if kind == "plex" else [{"id": destination.token}]

    monkeypatch.setattr(identity, "resolve_accounts", real_resolve_accounts)
    monkeypatch.setattr(
        identity,
        "_plex_members",
        lambda _: [
            SimpleNamespace(
                id=42,
                username="FamilyLogin",
                title="Family",
                email="family@example.com",
            )
        ],
    )
    monkeypatch.setattr(
        fake, "server_uuid", lambda kind, *_: f"{kind}-uuid", raising=False
    )
    monkeypatch.setattr(fake, "server_users", users, raising=False)
    failed = WatchStateLink(
        plex_user_id=source.id,
        emby_user_id=destination.id,
        plex_remote_id="42",
        state="error",
        action="create",
        message="Previous access lookup failed.",
    )
    session.add(failed)
    session.commit()
    link = service.queue_pair(source, destination, "create", "42")
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "ready", link.message
    assert link.mode == "map" and link.action == "create"
    assert link.plex_remote_id == "42"
    assert link.emby_remote_id == destination.token
    assert WatchStateLink.query.count() == 1
    saved = fake.configs[link.identity][link.plex_backend]
    assert saved["user"] == "42"
    assert saved["token"] == "HOME-EXACT-USER-TOKEN"
    assert saved["options"]["plex_user_uuid"] == "exact-user-uuid"
    assert saved["options"]["plex_user_name"] == "family_display"
    assert saved["options"].get("plex_external_user", False) is False
    assert saved["import"]["enabled"] is saved["export"]["enabled"] is False
    assert ("plex", "plex-uuid", "42", True) in probes
    assert len(fake.writes) == 3  # identity plus only this pair's two backends
    assert fake.jobs == fake.patch_calls == []
    assert link.command is None and link.command_token is None

    # An explicit retry reuses the verified mapping and token, never duplicates.
    before = copy.deepcopy(fake.configs)
    probes.clear()
    service.queue_pair(source, destination, "create", "42")
    service.process_pending(app)
    assert refreshed(session, link).state == "ready"
    assert fake.configs == before and len(fake.writes) == 3
    assert all(kind != "plex" for kind, *_ in probes)
    assert fake.jobs == fake.patch_calls == []


@pytest.mark.parametrize(
    "counts,status,expected",
    [
        (
            {"watched_updates": 0, "resume_updates": 0, "failed_updates": 0},
            "confirmed",
            "confirmed",
        ),
        (
            {"watched_updates": 5, "resume_updates": 1, "failed_updates": 2},
            "partial",
            "partial",
        ),
        (
            {"watched_updates": True, "resume_updates": 0, "failed_updates": 0},
            "confirmed",
            "unavailable",
        ),
        (
            {"watched_updates": -1, "resume_updates": 0, "failed_updates": 0},
            "confirmed",
            "unavailable",
        ),
        ({"watched_updates": 5}, "confirmed", "unavailable"),
        (
            {"watched_updates": 5, "resume_updates": 0, "failed_updates": 0},
            "unknown",
            "unavailable",
        ),
    ],
)
def test_result_view_validates_export_counts_without_mutating_saved_result(
    counts, status, expected
):
    details = {
        "export": {
            "status": "completed",
            "export_counts": counts,
            "export_count_status": status,
        }
    }
    before = copy.deepcopy(details)
    link = SimpleNamespace(
        action="copy", state="ready", phase=None, message="", result_details=details
    )
    phase = service.result_view(link)["phases"][0]
    assert phase["export_count_status"] == expected
    assert phase["export_counts"] == (None if expected == "unavailable" else counts)
    assert details == before


def test_old_completed_export_message_is_corrected_without_rerunning_or_mutating():
    details = {"import": {"status": "completed"}, "export": {"status": "completed"}}
    link = SimpleNamespace(
        action="copy",
        state="ready",
        phase=None,
        message=service.OLD_COPY_COMPLETED_MESSAGE,
        result_details=details,
    )
    view = service.result_view(link)
    assert view["completed_copy"] is True
    assert "Export counts are unavailable" in view["message"]
    assert "does not report" not in view["message"]
    assert link.message == service.OLD_COPY_COMPLETED_MESSAGE
    assert "export_count_status" not in details["export"]


def test_unreadable_export_replay_records_unavailable_without_losing_import(
    app, session, pair, monkeypatch
):
    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete()
    service.process_pending(app)
    fake.complete("not used")

    def incomplete(_):
        raise WatchStateError(
            "job_output", "WatchState did not return a complete job transcript."
        )

    monkeypatch.setattr(fake, "command_output", incomplete)
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "error"
    assert link.result_details["import"]["status"] == "completed"
    assert link.result_details["export"]["export_count_status"] == "unavailable"
    assert "export_counts" not in link.result_details["export"]
    assert service.result_view(link)["phases"][1]["export_counts"] is None
    assert fake.configs == before


@pytest.mark.parametrize(
    "failed, logged_failure", [(False, False), (True, True), (True, False)]
)
def test_export_worker_persists_confirmed_operations_and_never_hides_failure(
    app, session, pair, failed, logged_failure
):
    from tests.test_watchstate_output import (
        FAILURE_TEMPLATE,
        PROGRESS_TEMPLATE,
        WATCHED_TEMPLATE,
        export_jsonl,
        json_record,
    )

    source, destination, fake = pair
    before = copy.deepcopy(fake.configs)
    link = service.queue_pair(source, destination, "copy")
    service.process_pending(app)
    fake.complete()
    service.process_pending(app)
    assert fake.jobs[-1]["command"].endswith("-v --jsonl")
    records = [
        json_record(
            WATCHED_TEMPLATE,
            {
                "item.title": "Fictional Film",
                "item.type": "Movie",
                "play_state": "Played",
            },
        ),
        json_record(
            WATCHED_TEMPLATE,
            {
                "item.title": "Fictional Film",
                "item.type": "Movie",
                "play_state": "Unplayed",
            },
        ),
        json_record(
            PROGRESS_TEMPLATE, {"history.title": "Fictional Film", "progress": "5m"}
        ),
    ]
    if logged_failure:
        records.append(
            json_record(
                FAILURE_TEMPLATE,
                {
                    "response.status_code": 500,
                    "item.title": "PRIVATE-FIXTURE-TITLE",
                    "item.type": "Movie",
                },
                "warning",
            )
        )
    fake.complete(export_jsonl(records), exit_code=7 if failed else 0)
    service.process_pending(app)
    link = refreshed(session, link)
    entry = link.result_details["export"]
    assert entry["status"] == ("failed" if failed else "completed")
    assert entry["export_count_status"] == ("partial" if failed else "confirmed")
    assert entry["export_counts"] == {
        "watched_updates": 2,
        "resume_updates": 1,
        "failed_updates": int(logged_failure),
    }
    assert link.state == ("error" if failed else "ready")
    assert service.result_view(link)["completed_copy"] is (not failed)
    assert "Fictional" not in str(link.result_details)
    assert "PRIVATE-FIXTURE" not in str(service.result_view(link))
    assert fake.configs == before
    saved = copy.deepcopy(link.result_details)
    service.process_pending(app)
    assert refreshed(session, link).result_details == saved
    assert len(fake.jobs) == 2


@pytest.mark.parametrize("source_email", ["family@example.com", None])
def test_new_invite_snapshot_uses_selected_person_not_email_equality(
    pair, source_email
):
    source, destination, _fake = pair
    source.email = source_email
    fields = service.snapshot_invitation(
        {"recipient_email": "separate-account@example.com"},
        source.id,
        [destination.server],
    )
    assert fields["watchstate_mode"] == "map"
    assert fields["watchstate_source_email"] == source_email


@pytest.mark.parametrize("mode,action", [("map", "create"), ("two_way", "two_way")])
def test_new_invitation_provenance_matches_exact_accounts_with_different_emails(
    session, pair, mode, action
):
    from app.services.identity_linking import attach_invitation_user

    source, destination, fake = pair
    destination.email = "separate-account@example.com"
    invitation = Invitation(
        code="EXPLICIT-PERSON",
        source_user_id=source.id,
        watchstate_mode=mode,
        watchstate_source_email=source.email,
        used=True,
    )
    invitation.servers = [destination.server]
    invitation.users = [destination]
    session.add(invitation)
    session.flush()
    attach_invitation_user(destination, invitation)
    session.commit()
    # Contact details can change after a durable, explicit person association.
    source.email = "changed-contact@example.com"
    session.commit()
    service.discover_invites()
    service.discover_invites()
    link = WatchStateLink.query.one()
    assert link.state == "queued" and link.action == action
    assert link.plex_user_id == source.id and link.emby_user_id == destination.id
    assert fake.jobs == [] and fake.writes == []


@pytest.mark.parametrize(
    "problem",
    [
        "different_identity",
        "missing_source_provenance",
        "missing_destination_provenance",
        "untrusted_provenance",
    ],
)
def test_explicit_invite_does_not_fall_back_to_email_when_provenance_conflicts(
    session, pair, problem
):
    source, destination, fake = pair
    identity = Identity(primary_username="Synthetic Person")
    session.add(identity)
    source.identity = identity
    destination.identity = identity
    source.identity_link_source = "invitation"
    destination.identity_link_source = "invitation"
    if problem == "different_identity":
        destination.identity = Identity(primary_username="Another Person")
    elif problem == "missing_source_provenance":
        source.identity_link_source = None
    elif problem == "missing_destination_provenance":
        destination.identity_link_source = None
    else:
        destination.identity_link_source = "email"
    invitation = Invitation(
        code="CONFLICT-PERSON",
        source_user_id=source.id,
        watchstate_mode="two_way",
        watchstate_source_email=source.email,
        used=True,
    )
    invitation.servers = [destination.server]
    invitation.users = [destination]
    session.add(invitation)
    session.commit()
    service.discover_invites()
    link = WatchStateLink.query.one()
    assert link.state == "review"
    assert fake.jobs == [] and fake.writes == []


def _hold_native_migration(session, source, destination):
    from app.native_models import NativeMigrationJob

    job = NativeMigrationJob(
        source_user_id=source.id,
        target_user_id=destination.id,
        identity_id=1,
        source_ref={"server_id": "plex-uuid", "user_id": "42"},
        target_ref={"server_id": "emby-uuid", "user_id": "exact-emby-id"},
        source_config="synthetic",
        target_config="synthetic",
        active_key="synthetic-target",
        state="preview",
    )
    session.add(job)
    session.commit()
    return job


@pytest.mark.parametrize("action", ["create", "copy", "two_way"])
def test_watchstate_mutations_refuse_active_native_migration(session, pair, action):
    source, destination, fake = pair
    _hold_native_migration(session, source, destination)
    with pytest.raises(service.NativeMigrationConflict, match="native watched-state"):
        service.queue_pair(source, destination, action)
    assert WatchStateLink.query.count() == 0
    assert fake.jobs == [] and fake.writes == [] and fake.patch_calls == []


@pytest.mark.parametrize("action", ["inspect", "pause"])
def test_native_migration_still_allows_watchstate_inspection_and_pause(
    app, session, pair, action
):
    source, destination, fake = pair
    _hold_native_migration(session, source, destination)
    link = service.queue_pair(source, destination, action)
    service.process_pending(app)
    assert refreshed(session, link).state == "ready"
    assert fake.jobs == []
    assert all(call[2:] == (False, False) for call in fake.patch_calls)


def test_watchstate_worker_rechecks_native_lock_before_remote_mutation(
    app, session, pair
):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "copy")
    _hold_native_migration(session, source, destination)
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "review"
    assert "native watched-state" in link.message
    assert fake.jobs == [] and fake.writes == [] and fake.patch_calls == []


def test_import_completion_cannot_enable_or_start_export_during_native_migration(
    app, session, pair
):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "two_way")
    service.process_pending(app)
    assert refreshed(session, link).state == "importing"
    prior_writes = len(fake.patch_calls)
    _hold_native_migration(session, source, destination)
    fake.complete()
    service.process_pending(app)
    link = refreshed(session, link)
    assert link.state == "review" and link.phase == "import"
    assert link.original_flags is not None
    assert len(fake.jobs) == 1 and len(fake.patch_calls) == prior_writes


def test_native_lock_release_allows_watchstate_queue_again(session, pair):
    source, destination, _fake = pair
    job = _hold_native_migration(session, source, destination)
    job.active_key = None
    session.commit()
    assert service.queue_pair(source, destination, "copy").state == "queued"


def test_watchstate_queue_rechecks_native_lock_in_atomic_update(
    session, pair, monkeypatch
):
    source, destination, fake = pair
    original = service._native_lock
    calls = 0

    def native_lock(plex_id, emby_id):
        nonlocal calls
        calls += 1
        if calls == 2:
            # Another transaction claimed this pair after the initial check.
            _hold_native_migration(session, source, destination)
        return original(plex_id, emby_id)

    monkeypatch.setattr(service, "_native_lock", native_lock)
    with pytest.raises(service.NativeMigrationConflict):
        service.queue_pair(source, destination, "copy")
    assert WatchStateLink.query.one().state == "ready"
    assert fake.jobs == [] and fake.writes == [] and fake.patch_calls == []


@pytest.mark.parametrize("enabled", [True, False])
def test_native_lock_preserves_enabled_restore_flags_but_allows_safe_cleanup(
    app, session, pair, enabled
):
    source, destination, fake = pair
    link = service.queue_pair(source, destination, "inspect")
    service.process_pending(app)
    link = refreshed(session, link)
    flags = {
        link.plex_backend: {"import": enabled, "export": False},
        link.emby_backend: {"import": False, "export": False},
    }
    link.original_flags = flags
    session.commit()
    _hold_native_migration(session, source, destination)
    if enabled:
        with pytest.raises(service.NativeMigrationConflict):
            service._restore(fake, link)
        assert link.original_flags == flags
        assert fake.patch_calls == []
    else:
        service._restore(fake, link)
        assert link.original_flags is None
        assert len(fake.patch_calls) == 2
        assert all(call[2:] == (False, False) for call in fake.patch_calls)
