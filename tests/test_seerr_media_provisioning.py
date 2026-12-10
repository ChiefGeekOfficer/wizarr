"""Seerr's real exact-ID import contract, using synthetic media accounts only."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from app.services.companions.overseerr import OverseerrClient

UID = "1234567890abcdef1234567890abcdef"
SERVER_ID = "abcdefabcdefabcdefabcdefabcdefab"
BASE = "https://seerr.example.test"


def response(data=None, status=200):
    return SimpleNamespace(
        ok=200 <= status < 300,
        status_code=status,
        json=lambda: data,
        text="PRIVATE-RESPONSE-TOKEN",
    )


@pytest.fixture
def api(monkeypatch):
    server = SimpleNamespace(
        id=7,
        server_type="jellyfin",
        url="http://media.example.test",
        api_key="PRIVATE-MEDIA-KEY",
    )
    connection = SimpleNamespace(
        id=3,
        name="Requests",
        url=BASE,
        api_key="PRIVATE-SEERR-KEY",
        media_server=server,
        media_server_id=7,
        provision_media_users=True,
        provision_plex_users=False,
    )
    state = {
        "platform": 2,
        "server_id": SERVER_ID,
        "actual_id": SERVER_ID,
        "available": [{"id": UID, "username": "Example"}],
        "exists": False,
        "user_type": 3,
        "post_failure": None,
    }
    seerr = Mock(spec=["get", "post", "cookies", "close"])
    seerr.cookies = SimpleNamespace(get=lambda _key: "csrf-value")
    media = Mock(spec=["get", "close"])
    media.get.side_effect = lambda *a, **kw: response({"Id": state["actual_id"]})

    def get(url, **kwargs):
        path = url.removeprefix(BASE + "/api/v1")
        if path == "/status":
            return response({"version": "3.3.0"})
        if path == "/settings/public":
            return response(
                {"mediaServerType": state["platform"], "newPlexLogin": False}
            )
        assert kwargs["headers"]["X-API-Key"] == "PRIVATE-SEERR-KEY"
        if path == "/settings/main":
            return response(
                {
                    "mediaServerType": state["platform"],
                    "mediaServerLogin": state.get("login", True),
                }
            )
        if path == "/settings/jellyfin":
            return response(
                {"serverId": state["server_id"], "apiKey": "PRIVATE-CONFIG-KEY"}
            )
        if path == "/settings/jellyfin/users":
            return response(state["available"])
        if path == "/user/jellyfin/" + UID:
            if not state["exists"]:
                return response(status=404)
            return response(
                {
                    "id": 10,
                    "jellyfinUserId": state.get("returned_id", UID),
                    "userType": state["user_type"],
                    "email": "different@example.test",
                }
            )
        raise AssertionError(path)

    seerr.get.side_effect = get

    def post(url, **kwargs):
        assert url == BASE + "/api/v1/user/import-from-jellyfin"
        assert kwargs["json"] == {"jellyfinUserIds": [UID]}
        assert kwargs["headers"] == {
            "X-API-Key": "PRIVATE-SEERR-KEY",
            "X-XSRF-TOKEN": "csrf-value",
        }
        state["exists"] = state.get("post_creates", True)
        if state["post_failure"]:
            raise state["post_failure"]
        return response([], status=201)

    seerr.post.side_effect = post
    monkeypatch.setattr(
        "app.services.outbound.guarded_session",
        Mock(side_effect=lambda: media if seerr.get.called else seerr),
    )
    return connection, state, seerr, media


@pytest.mark.parametrize(
    "platform,server_type,user_type", [(2, "jellyfin", 3), (3, "emby", 4)]
)
def test_imports_exact_id_and_verifies_without_password(
    api, platform, server_type, user_type
):
    connection, state, seerr, media = api
    connection.media_server.server_type = server_type
    state.update(platform=platform, user_type=user_type)
    result = OverseerrClient().provision_media_user(UID.upper(), connection)
    assert result["status"] == "success" and "verified" in result["message"]
    assert seerr.post.call_count == 1
    assert "password" not in str(seerr.post.call_args)
    assert "PRIVATE-MEDIA-KEY" not in str(seerr.get.call_args_list)
    assert media.close.called and seerr.close.called


def test_existing_exact_account_is_reused_without_mutation(api):
    connection, state, seerr, _ = api
    state["exists"] = True
    result = OverseerrClient().provision_media_user(UID, connection)
    assert result["status"] == "success" and not seerr.post.called


@pytest.mark.parametrize(
    "change",
    [
        "platform",
        "server",
        "missing_user",
        "duplicate_user",
        "wrong_account",
        "wrong_type",
        "missing_key",
        "bad_id",
    ],
)
def test_import_fails_closed_before_post(api, change):
    connection, state, seerr, _ = api
    user_id = UID
    if change == "platform":
        state["platform"] = 1
    elif change == "server":
        state["actual_id"] = "different-server"
    elif change == "missing_user":
        state["available"] = []
    elif change == "duplicate_user":
        state["available"] *= 2
    elif change == "wrong_account":
        state.update(exists=True, returned_id="f" * 32)
    elif change == "wrong_type":
        state.update(exists=True, user_type=2)
    elif change == "missing_key":
        connection.api_key = ""
    elif change == "bad_id":
        user_id = "unknown"
    result = OverseerrClient().provision_media_user(user_id, connection)
    assert result["status"] == "error" and not seerr.post.called
    assert "PRIVATE" not in str(result)


@pytest.mark.parametrize("created", [True, False])
def test_interrupted_import_reads_back_without_reposting(api, created, caplog):
    connection, state, seerr, _ = api
    state.update(
        post_creates=created, post_failure=requests.Timeout("PRIVATE-PASSWORD-TOKEN")
    )
    result = OverseerrClient().provision_media_user(UID, connection)
    assert result["status"] == ("success" if created else "error")
    assert seerr.post.call_count == 1
    assert "PRIVATE" not in str(result) + caplog.text


def test_disabled_native_import_never_contacts_service(api):
    connection, _, seerr, _ = api
    connection.provision_media_users = False
    assert (
        OverseerrClient().provision_media_user(UID, connection)["status"] == "skipped"
    )
    assert not seerr.get.called and not seerr.post.called


@pytest.mark.parametrize(
    "enabled,key",
    [(False, ""), (False, "PRIVATE-SEERR-KEY"), (True, "PRIVATE-SEERR-KEY")],
)
def test_connection_is_read_only_and_independent_of_import(api, enabled, key):
    connection, _, seerr, _ = api
    connection.provision_media_users = enabled
    connection.api_key = key
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "success"
    assert "No accounts were changed" in result["message"]
    assert not seerr.post.called
    assert all("/user/" not in call.args[0] for call in seerr.get.call_args_list)


def test_enabled_import_without_key_reports_actionable_error(api):
    connection, _, seerr, _ = api
    connection.api_key = ""
    result = OverseerrClient().test_connection(connection)
    assert result["status"] == "error" and "API key" in result["message"]
    assert not seerr.post.called


def test_dispatch_only_imports_opted_in_connections_for_exact_server(
    session, monkeypatch
):
    from app.models import Connection, MediaServer
    from app.services.ombi_client import provision_media_user_on_connections

    one = MediaServer(
        name="One", server_type="jellyfin", url="http://one.invalid", api_key="test"
    )
    two = MediaServer(
        name="Two", server_type="emby", url="http://two.invalid", api_key="test"
    )
    session.add_all([one, two])
    session.flush()
    enabled = Connection(
        name="Enabled",
        connection_type="overseerr",
        media_server=one,
        provision_media_users=True,
    )
    disabled = Connection(
        name="Disabled",
        connection_type="overseerr",
        media_server=one,
        provision_media_users=False,
        provision_plex_users=True,
    )
    elsewhere = Connection(
        name="Elsewhere",
        connection_type="overseerr",
        media_server=two,
        provision_media_users=True,
    )
    session.add_all([enabled, disabled, elsewhere])
    session.commit()
    called = Mock(return_value={"status": "success", "message": "Verified"})
    monkeypatch.setattr(OverseerrClient, "provision_media_user", called)
    result = provision_media_user_on_connections(UID, one.id)
    called.assert_called_once_with(UID, enabled)
    assert [row["connection_name"] for row in result] == ["Enabled"]


def test_dispatch_redacts_unexpected_error_and_preserves_local_user(
    session, monkeypatch, caplog
):
    from app.models import Connection, MediaServer, User
    from app.services.ombi_client import provision_media_user_on_connections

    server = MediaServer(
        name="One", server_type="jellyfin", url="http://one.invalid", api_key="test"
    )
    user = User(username="Example", token=UID, code="existing", server=server)
    connection = Connection(
        name="Requests",
        connection_type="overseerr",
        media_server=server,
        provision_media_users=True,
    )
    session.add_all([user, connection])
    session.commit()
    monkeypatch.setattr(
        OverseerrClient,
        "provision_media_user",
        Mock(side_effect=RuntimeError("PRIVATE-LOCAL-PASSWORD")),
    )
    result = provision_media_user_on_connections(UID, server.id)
    assert result[0]["status"] == "error" and session.get(User, user.id)
    assert "PRIVATE" not in str(result) + caplog.text


def test_normal_media_join_dispatches_returned_id_after_account_commit(
    session, monkeypatch
):
    from app.models import Invitation, User
    from tests.test_jellyfin_hide_users_from_login import _CapturingJellyfin, _server

    server = _server()
    session.add(Invitation(code="SEERRTEST", used=False, unlimited=True))
    session.commit()
    media = _CapturingJellyfin(server)
    monkeypatch.setattr(media, "create_user", lambda *_: UID)
    seen = []

    def dispatch(uid, server_id):
        assert User.query.filter_by(server_id=server_id, token=uid).one()
        seen.append((uid, server_id))
        return [{"status": "error", "message": "Optional service unavailable"}]

    monkeypatch.setattr(
        "app.services.ombi_client.schedule_media_user_on_connections", dispatch
    )
    ok, message = media._do_join(
        "viewer",
        "LocalPassword123",
        "LocalPassword123",
        "viewer@example.test",
        "SEERRTEST",
    )
    assert ok, message
    assert seen == [(UID, server.id)]


def test_credentialed_requests_never_follow_redirects(api):
    connection, _state, seerr, media = api
    assert (
        OverseerrClient().provision_media_user(UID, connection)["status"] == "success"
    )
    for call in (
        seerr.get.call_args_list + seerr.post.call_args_list + media.get.call_args_list
    ):
        if call.kwargs.get("headers"):
            assert call.kwargs["allow_redirects"] is False


def test_redirect_to_other_service_is_not_a_success(api):
    connection, _, seerr, _ = api
    original = seerr.get.side_effect
    seerr.get.side_effect = lambda url, **kw: (
        response({"mediaServerType": 2}, status=307)
        if url.endswith("/settings/main")
        else original(url, **kw)
    )
    result = OverseerrClient().provision_media_user(UID, connection)
    assert result["status"] == "error" and not seerr.post.called


@pytest.fixture
def optional_import_queue(session, monkeypatch):
    from threading import BoundedSemaphore

    from app.models import Connection, MediaServer
    from app.services import ombi_client

    server = MediaServer(
        name="Example",
        server_type="jellyfin",
        url="http://example.invalid",
        api_key="test",
    )
    connection = Connection(
        name="Requests",
        connection_type="overseerr",
        media_server=server,
        provision_media_users=True,
    )
    session.add(connection)
    session.commit()
    executor = Mock(spec=["submit"])
    monkeypatch.setattr(ombi_client, "_MEDIA_IMPORT_EXECUTOR", executor)
    monkeypatch.setattr(ombi_client, "_MEDIA_IMPORT_SLOTS", BoundedSemaphore(1))
    return server, connection, executor


def test_signup_queues_import_without_waiting_for_remote_api(
    optional_import_queue, monkeypatch
):
    from flask import has_app_context

    from app.services import ombi_client

    server, _, executor = optional_import_queue
    imported = []

    def run(uid, server_id):
        assert has_app_context()
        imported.append((uid, server_id))

    monkeypatch.setattr(ombi_client, "provision_media_user_on_connections", run)
    assert ombi_client.schedule_media_user_on_connections(UID, server.id)
    assert not imported and executor.submit.call_count == 1
    work = executor.submit.call_args.args[0]
    work()
    assert imported == [(UID, server.id)]
    assert ombi_client._MEDIA_IMPORT_SLOTS.acquire(blocking=False)
    ombi_client._MEDIA_IMPORT_SLOTS.release()


def test_background_failure_releases_slot_and_redacts_error(
    optional_import_queue, monkeypatch, caplog
):
    from app.services import ombi_client

    server, _, executor = optional_import_queue
    monkeypatch.setattr(
        ombi_client,
        "provision_media_user_on_connections",
        Mock(side_effect=RuntimeError("PRIVATE-LOCAL-PASSWORD")),
    )
    assert ombi_client.schedule_media_user_on_connections(UID, server.id)
    executor.submit.call_args.args[0]()
    assert "PRIVATE" not in caplog.text
    assert ombi_client._MEDIA_IMPORT_SLOTS.acquire(blocking=False)
    ombi_client._MEDIA_IMPORT_SLOTS.release()


def test_disabled_import_starts_no_background_work(optional_import_queue, session):
    from app.services import ombi_client

    server, connection, executor = optional_import_queue
    connection.provision_media_users = False
    session.commit()
    assert not ombi_client.schedule_media_user_on_connections(UID, server.id)
    assert not executor.submit.called


def test_full_queue_does_not_block_or_start_more_workers(optional_import_queue):
    from app.services import ombi_client

    server, _, executor = optional_import_queue
    assert ombi_client._MEDIA_IMPORT_SLOTS.acquire(blocking=False)
    assert not ombi_client.schedule_media_user_on_connections(UID, server.id)
    assert not executor.submit.called
    ombi_client._MEDIA_IMPORT_SLOTS.release()


def test_failed_submission_releases_queue_slot(optional_import_queue):
    from app.services import ombi_client

    server, _, executor = optional_import_queue
    executor.submit.side_effect = RuntimeError("cannot start")
    assert not ombi_client.schedule_media_user_on_connections(UID, server.id)
    assert ombi_client._MEDIA_IMPORT_SLOTS.acquire(blocking=False)
    ombi_client._MEDIA_IMPORT_SLOTS.release()


def test_native_import_rejects_disabled_media_server_login(api):
    connection, state, seerr, _ = api
    state["login"] = False
    result = OverseerrClient().provision_media_user(UID, connection)
    assert result["status"] == "error" and "media-server sign-in" in result["message"]
    assert not seerr.post.called


def test_plex_raw_remote_errors_never_reach_logs_or_result(api, monkeypatch, caplog):
    connection, _, seerr, _ = api
    connection.enable_watchlist_sync = False
    monkeypatch.setattr("app.services.outbound.guarded_session", lambda: seerr)
    monkeypatch.setattr("app.services.companions.overseerr.time.sleep", lambda *_: None)
    seerr.post.return_value = response(status=400)
    seerr.post.side_effect = None
    result = OverseerrClient().provision_plex_user("PRIVATE-PLEX-TOKEN", connection)
    assert result["status"] == "error"
    assert "PRIVATE" not in str(result) + caplog.text
    seerr.post.side_effect = requests.ConnectionError("PRIVATE-PLEX-TOKEN")
    result = OverseerrClient().provision_plex_user("PRIVATE-PLEX-TOKEN", connection)
    assert result["status"] == "error"
    assert "PRIVATE" not in str(result) + caplog.text
