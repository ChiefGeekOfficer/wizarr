"""Exercise real routes, migrations and provisioning against a fake Emby HTTP API."""

import copy
import json
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

import pytest
import requests

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation, Library, MediaServer, User
from app.services.invites import create_invite

UID = "a" * 32
PAYLOAD = {
    "code": "CONNECT1",
    "username": "family",
    "email": "family@example.com",
    "connect_email": "connect@example.com",
    "confirm_connect_email": "y",
    "password": "LocalPassword1",
    "confirm_password": "LocalPassword1",
}
PATH = "/emby/connect/CONNECT1"


class FakeEmby:
    def __init__(self):
        self.calls = []
        self.user = None
        self.result = {
            "IsPending": False,
            "IsNewUserInvitation": False,
            "GuestDisplayName": "connectfamily",
        }
        self.pending = []
        self.fail_path = None
        self.status = 500
        self.lose_create = False
        self.lose_link = False
        self.password = None
        self.existing_users = []

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        self.calls.append((method, path, copy.deepcopy(kwargs)))
        response = requests.Response()
        response.status_code = 200
        response.url = url
        data = {}
        if path == self.fail_path:
            response.status_code = self.status
            data = {"SensitiveError": "DO-NOT-EXPOSE-RESPONSE"}
        elif path == "/Users":
            data = self.existing_users
        elif path == "/Users/New":
            assert self.user is None, "duplicate remote user creation"
            self.user = {
                "Id": UID,
                "Name": kwargs["json"]["Name"],
                "Policy": {"EnableAllFolders": True},
            }
            if self.lose_create:
                raise requests.Timeout("lost create response")
            data = self.user
        elif path == f"/Users/{UID}/Password":
            self.password = kwargs["json"]["NewPw"]
        elif path == f"/Users/{UID}/Policy":
            self.user["Policy"].update(kwargs["json"])
        elif path == f"/Users/{UID}":
            data = self.user
        elif path == "/Library/MediaFolders":
            data = {
                "Items": [
                    {"Id": "3", "Guid": "movie-guid", "Name": "Movies"},
                    {"Id": "4", "Guid": "private-guid", "Name": "Private"},
                ]
            }
        elif path == f"/Users/{UID}/Connect/Link":
            assert not self.user.get("ConnectUserName"), "must never overwrite a link"
            assert kwargs["params"] == {"ConnectUsername": "connect@example.com"}
            assert kwargs["allow_redirects"] is False
            assert "ADMIN-SECRET" in str(kwargs["headers"])
            if isinstance(self.result, dict) and not self.result.get(
                "IsNewUserInvitation"
            ):
                self.user.update(
                    ConnectUserName="connectfamily", ConnectLinkType="LinkedUser"
                )
            if self.lose_link:
                raise requests.Timeout("DO-NOT-EXPOSE-RESPONSE")
            data = self.result
        elif path == "/Connect/Pending":
            data = self.pending
        else:
            raise AssertionError(f"Unexpected Emby call: {method} {path}")
        response._content = json.dumps(data).encode()
        return response

    def count(self, path):
        return sum(p == path for _, p, _ in self.calls)


@pytest.fixture
def setup_connect(session, monkeypatch):
    server = MediaServer(
        name="Family Movies",
        server_type="emby",
        url="https://emby.invalid",
        api_key="ADMIN-SECRET",
    )
    session.add(server)
    session.flush()
    lib = Library(
        name="Movies", external_id="movie-guid", server_id=server.id, enabled=True
    )
    other = Library(
        name="Private", external_id="private-guid", server_id=server.id, enabled=True
    )
    session.add_all([lib, other])
    inv = Invitation(
        code="CONNECT1", emby_account_mode="connect", servers=[server], libraries=[lib]
    )
    session.add(inv)
    session.commit()
    fake = FakeEmby()
    monkeypatch.setattr("app.services.media.client_base.get_http_session", lambda: fake)
    monkeypatch.setattr("app.services.emby_connect.get_http_session", lambda: fake)
    return inv, fake


def submit(client, **overrides):
    return client.post(PATH, data={**PAYLOAD, **overrides}, follow_redirects=True)


def test_success_exact_id_password_libraries_and_tv_instructions(client, setup_connect):
    inv, fake = setup_connect
    response = submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "complete", response.text
    assert inv.used
    assert attempt.external_user_id == UID
    assert db.session.get(User, attempt.user_id).token == UID
    assert fake.password == PAYLOAD["password"]
    assert fake.user["Policy"]["EnabledFolders"] == ["movie-guid"]
    assert fake.user["Policy"]["EnableAllFolders"] is False
    assert fake.user["Policy"]["IsDisabled"] is False
    assert fake.user["Policy"]["IsAdministrator"] is False
    assert "Connect link verified" in response.text
    assert "Repeat these steps on each TV" in response.text
    assert "ADMIN-SECRET" not in response.text
    assert "LocalPassword1" not in response.text
    assert client.get("/j/CONNECT1").location.endswith(PATH)
    before = len(fake.calls)
    assert client.post(PATH, data={}).status_code == 302
    assert len(fake.calls) == before
    assert User.query.count() == 1


def test_pending_requires_confirmation_and_readback_without_relink(
    client, setup_connect
):
    inv, fake = setup_connect
    fake.result["IsPending"] = True
    fake.pending = [{"unknown_schema": "pending"}]
    response = submit(client)
    assert "Check your email" in response.text
    assert not inv.used
    assert EmbyConnectOnboarding.query.one().state == "pending"
    response = client.post(PATH, data={}, follow_redirects=True)
    assert "Connect link verified" not in response.text
    fake.pending = []
    response = client.post(PATH, data={}, follow_redirects=True)
    # Guest invitations are not proof that this linked user confirmed email.
    assert "Connect link verified" not in response.text
    assert EmbyConnectOnboarding.query.one().state == "pending"
    assert fake.count("/Connect/Pending") == 0
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert fake.count("/Users/New") == 1


def test_new_connect_signup_then_link_same_local_user(client, setup_connect):
    inv, fake = setup_connect
    fake.result.update(IsNewUserInvitation=True, IsPending=True)
    response = submit(client)
    assert "Finish your Emby Connect signup" in response.text
    assert "Your Connect link is not verified yet" in response.text
    assert not inv.used
    fake.result.update(IsNewUserInvitation=False, IsPending=False)
    response = client.post(PATH, data={}, follow_redirects=True)
    assert "Connect link verified" in response.text
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 2


@pytest.mark.parametrize("status", [400, 404, 409, 401, 403, 500])
def test_api_failure_retry_keeps_account_and_hides_response(
    client, setup_connect, status, caplog
):
    inv, fake = setup_connect
    fake.fail_path = f"/Users/{UID}/Connect/Link"
    fake.status = status
    response = submit(client)
    assert not inv.used
    assert "Connect link verified" not in response.text
    assert "DO-NOT-EXPOSE" not in response.text + caplog.text
    assert "ADMIN-SECRET" not in response.text + caplog.text
    fake.fail_path = None
    response = client.post(PATH, data={}, follow_redirects=True)
    assert "Connect link verified" in response.text
    assert fake.count("/Users/New") == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"connect_email": "bad-email"},
        {"confirm_connect_email": ""},
        {"password": "weak"},
        {"confirm_password": "different"},
    ],
)
def test_invalid_form_never_provisions(client, setup_connect, overrides):
    inv, fake = setup_connect
    response = submit(client, **overrides)
    assert response.status_code == 200
    assert EmbyConnectOnboarding.query.count() == 0
    assert not fake.calls
    assert not inv.used


def test_prefill_is_editable_and_connect_password_is_never_requested(
    client, setup_connect
):
    response = client.post("/emby/join", data=PAYLOAD, follow_redirects=True)
    assert 'name="connect_email"' in response.text
    assert 'value="family@example.com"' in response.text
    assert 'name="connect_password"' not in response.text
    assert "We never ask for your Connect password" in response.text
    assert "readonly" not in response.text


def test_connect_submission_requires_csrf_token(app, client, setup_connect):
    inv, fake = setup_connect
    previous = app.config["WTF_CSRF_ENABLED"]
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        assert client.post(PATH, data=PAYLOAD).status_code == 400
        assert not fake.calls
        html = client.get(PATH).text
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
        response = submit(client, csrf_token=token)
        assert "Connect link verified" in response.text
        assert inv.used
    finally:
        app.config["WTF_CSRF_ENABLED"] = previous


def test_password_retry_cannot_change_confirmed_recipient(client, setup_connect):
    inv, fake = setup_connect
    fake.fail_path = f"/Users/{UID}/Password"
    submit(client)
    fake.fail_path = None
    response = submit(
        client,
        username="different-user",
        email="different@example.com",
        connect_email="different-connect@example.com",
    )
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.username == PAYLOAD["username"]
    assert attempt.email == PAYLOAD["email"]
    assert attempt.connect_email == PAYLOAD["connect_email"]
    assert fake.count("/Users/New") == 1
    assert "Connect link verified" in response.text
    assert inv.used


def test_unified_submission_cannot_bypass_connect(client, setup_connect):
    inv, fake = setup_connect
    response = client.post("/invitation/process", data=PAYLOAD)
    assert response.status_code == 302
    assert response.location.endswith(PATH)
    assert not fake.calls
    assert not inv.used


def test_interrupted_create_never_creates_again(client, setup_connect):
    inv, fake = setup_connect
    fake.lose_create = True
    submit(client)
    assert EmbyConnectOnboarding.query.one().state == "creating"
    client.post(PATH, data={})
    assert fake.count("/Users/New") == 1
    assert EmbyConnectOnboarding.query.one().state == "support"
    assert not inv.used


def test_interrupted_password_retries_same_id(client, setup_connect):
    inv, fake = setup_connect
    fake.fail_path = f"/Users/{UID}/Password"
    submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "password"
    assert attempt.external_user_id == UID
    assert fake.user["Policy"]["IsDisabled"]
    assert not inv.used
    fake.fail_path = None
    response = submit(client)
    assert "Connect link verified" in response.text
    assert fake.count("/Users/New") == 1


def test_policy_failure_not_completed_and_retry_preserves_libraries(
    client, setup_connect
):
    inv, fake = setup_connect
    fake.fail_path = "/Library/MediaFolders"
    submit(client)
    assert EmbyConnectOnboarding.query.one().state == "configuring"
    assert not inv.used
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    fake.fail_path = None
    client.post(PATH, data={})
    assert inv.used
    assert fake.user["Policy"]["EnabledFolders"] == ["movie-guid"]
    assert fake.count("/Users/New") == 1


def test_lost_link_response_does_not_relink_or_claim_verified(client, setup_connect):
    inv, fake = setup_connect
    fake.lose_link = True
    submit(client)
    response = client.post(PATH, data={}, follow_redirects=True)
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert EmbyConnectOnboarding.query.one().state == "unverified"
    assert "Connect link verified" not in response.text
    assert not inv.used


def test_different_link_is_not_overwritten(client, setup_connect):
    inv, fake = setup_connect
    fake.fail_path = f"/Users/{UID}/Connect/Link"
    submit(client)
    fake.fail_path = None
    fake.user.update(ConnectUserName="someoneelse", ConnectLinkType="LinkedUser")
    client.post(PATH, data={})
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert not inv.used


def test_remote_existing_user_is_never_adopted(client, setup_connect):
    inv, fake = setup_connect
    fake.existing_users = [{"Id": UID, "Name": "FAMILY"}]
    submit(client)
    assert EmbyConnectOnboarding.query.one().state == "support"
    assert fake.count("/Users/New") == 0
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert not inv.used


def test_create_returning_preexisting_id_never_modifies_that_user(
    client, setup_connect
):
    inv, fake = setup_connect
    fake.existing_users = [{"Id": UID, "Name": "another-user"}]
    submit(client)
    assert EmbyConnectOnboarding.query.one().state == "support"
    assert fake.count(f"/Users/{UID}/Password") == 0
    assert fake.count(f"/Users/{UID}/Policy") == 0
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert not inv.used


def test_other_browser_cannot_take_over_limited_invite(app, client, setup_connect):
    inv, fake = setup_connect
    fake.result["IsPending"] = True
    submit(client)
    response = submit(app.test_client(), username="stranger", email="other@example.com")
    assert "already being set up" in response.text
    assert fake.count("/Users/New") == 1
    assert not inv.used


def test_active_lock_blocks_retry_and_stale_lock_can_reconcile(client, setup_connect):
    inv, fake = setup_connect
    fake.result["IsPending"] = True
    submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    attempt.locked_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()
    before = len(fake.calls)
    response = client.post(PATH, data={}, follow_redirects=True)
    assert "already running" in response.text
    assert len(fake.calls) == before
    attempt.locked_at -= timedelta(minutes=11)
    db.session.commit()
    client.post(PATH, data={})
    assert not inv.used
    assert attempt.state == "pending"
    assert attempt.locked_at is None
    assert len(fake.calls) > before
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


@pytest.mark.parametrize("pending", [None, {}, {"Items": []}, [{"UserId": UID}]])
def test_unrelated_pending_list_does_not_block_confirmed_account(
    client, setup_connect, pending
):
    inv, fake = setup_connect
    fake.pending = pending
    response = submit(client)
    assert inv.used
    assert "Connect link verified" in response.text
    assert fake.count("/Connect/Pending") == 0


@pytest.mark.parametrize(
    "result", [{}, {"IsPending": "false", "IsNewUserInvitation": False}, None]
)
def test_malformed_link_response_is_not_success(client, setup_connect, result):
    inv, fake = setup_connect
    fake.result = result
    response = submit(client)
    assert not inv.used
    assert "Connect link verified" not in response.text


@pytest.mark.parametrize("mode", ["local", None])
def test_existing_and_local_only_invites_preserve_normal_join(
    client, setup_connect, mode
):
    inv, fake = setup_connect
    # SQL UPDATE simulates a migrated row (ORM default would replace None on INSERT).
    inv.emby_account_mode = mode
    db.session.commit()
    response = client.post("/emby/join", data=PAYLOAD)
    assert response.status_code == 302
    assert response.location == "/wizard/"
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert inv.used
    assert client.get(PATH).status_code == 404


def test_new_invite_default_is_snapshot_not_retroactive(app, setup_connect):
    inv, _ = setup_connect
    server_id = inv.servers[0].id
    old = create_invite(
        {"code": "LOCAL123", "server_ids": [server_id], "emby_account_mode": "local"}
    )
    previous = app.config["EMBY_ACCOUNT_MODE_DEFAULT"]
    try:
        app.config["EMBY_ACCOUNT_MODE_DEFAULT"] = "connect"
        new = create_invite({"code": "NEW12345", "server_ids": [server_id]})
        explicit = create_invite(
            {
                "code": "LOCAL456",
                "server_ids": [server_id],
                "emby_account_mode": "local",
            }
        )
        assert old.emby_account_mode == explicit.emby_account_mode == "local"
        assert new.emby_account_mode == "connect"
    finally:
        app.config["EMBY_ACCOUNT_MODE_DEFAULT"] = previous


def test_other_server_modes_ignore_emby_option(session):
    server = MediaServer(
        name="Jellyfin",
        server_type="jellyfin",
        url="https://jellyfin.invalid",
        api_key="token",
    )
    session.add(server)
    session.commit()
    inv = create_invite({"server_ids": [server.id], "emby_account_mode": "connect"})
    assert inv.emby_account_mode == "local"


def test_connect_rejects_mixed_servers_without_changing_local_behavior(
    session, setup_connect
):
    inv, _ = setup_connect
    other = MediaServer(
        name="Plex", server_type="plex", url="https://plex.invalid", api_key="token"
    )
    session.add(other)
    session.commit()
    data = {"server_ids": [inv.servers[0].id, other.id]}
    with pytest.raises(ValueError, match="dedicated invitation"):
        create_invite({**data, "emby_account_mode": "connect"})
    assert (
        create_invite({**data, "emby_account_mode": "local"}).emby_account_mode
        == "local"
    )


def test_connect_provision_imports_exact_user_to_seerr_without_password(
    client, setup_connect, monkeypatch
):
    inv, fake = setup_connect
    calls = []

    def provision(uid, server_id):
        local = User.query.filter_by(server_id=server_id, token=uid).one()
        attempt = EmbyConnectOnboarding.query.one()
        assert attempt.state == "local_ready" and attempt.user_id == local.id
        assert fake.user["Policy"]["IsDisabled"] is False
        calls.append((uid, server_id))
        return [{"status": "error", "message": "Optional Seerr service unavailable"}]

    monkeypatch.setattr(
        "app.services.ombi_client.schedule_media_user_on_connections", provision
    )
    response = submit(client)
    assert EmbyConnectOnboarding.query.one().state == "complete"
    assert calls == [(UID, inv.servers[0].id)]
    assert "LocalPassword1" not in response.text
    client.get(PATH)
    assert len(calls) == 1
