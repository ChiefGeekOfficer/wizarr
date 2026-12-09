"""Emby invitations snapshot LAN visibility without touching other policy flags."""

from copy import deepcopy
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from werkzeug.datastructures import MultiDict

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation, MediaServer, User
from app.services.invites import create_invite
from app.services.media.emby import EmbyClient
from app.services.media.jellyfin import JellyfinClient
from tests.test_emby_connect import PATH, UID, setup_connect, submit  # noqa: F401


def server(kind="emby", **values):
    row = MediaServer(
        name=f"{kind} server",
        server_type=kind,
        url="http://unused.invalid",
        api_key="test",
        **values,
    )
    db.session.add(row)
    db.session.commit()
    return row


def invite(*servers, **values):
    data = MultiDict({"emby_account_mode": "local", "expires": "week", **values})
    data.setlist("server_ids", [str(row.id) for row in servers])
    return create_invite(data)


def test_new_emby_invite_defaults_hidden_and_snapshots_server_choice(session):
    emby = server()
    assert emby.emby_hide_users_from_lan is True
    invitation = invite(emby)
    assert invitation.emby_lan_visibility == {str(emby.id): True}
    emby.emby_hide_users_from_lan = False
    db.session.commit()
    assert invitation.emby_lan_visibility == {str(emby.id): True}
    assert invite(emby).emby_lan_visibility == {str(emby.id): False}


@pytest.mark.parametrize("choice,hidden", [("hide", True), ("show", False)])
def test_household_override_wins_without_changing_server_default(
    session, choice, hidden
):
    emby = server(emby_hide_users_from_lan=not hidden)
    invitation = invite(emby, emby_hide_from_lan=choice)
    assert invitation.emby_lan_visibility == {str(emby.id): hidden}
    assert emby.emby_hide_users_from_lan is not hidden


def test_mixed_invite_snapshots_each_emby_default_and_ignores_other_servers(session):
    hidden = server()
    shown = server(emby_hide_users_from_lan=False)
    plex = server("plex")
    jf = server("jellyfin")
    invitation = invite(hidden, shown, plex, jf)
    assert invitation.emby_lan_visibility == {
        str(hidden.id): True,
        str(shown.id): False,
    }
    override = invite(hidden, shown, plex, emby_hide_from_lan="show")
    assert override.emby_lan_visibility == {str(hidden.id): False, str(shown.id): False}


@pytest.mark.parametrize("choice", ["broken", "true", "false"])
def test_invalid_emby_choice_does_not_create_invitation(session, choice):
    emby = server()
    with pytest.raises(ValueError):
        invite(emby, emby_hide_from_lan=choice)
    assert Invitation.query.count() == 0


@pytest.mark.parametrize("kind", ["plex", "jellyfin", "audiobookshelf"])
def test_non_emby_invite_does_not_store_or_validate_emby_only_option(session, kind):
    other = server(kind)
    assert invite(other, emby_hide_from_lan="ignored").emby_lan_visibility is None


class CapturingEmby(EmbyClient):
    def __init__(self, row):
        self._attach_server_row(row)
        self.policy = {
            "IsHidden": False,
            "IsHiddenRemotely": True,
            "IsHiddenFromUnusedDevices": False,
            "EnableRemoteAccess": True,
            "IsAdministrator": False,
            "EnabledFolders": ["private-folder-id"],
            "UnknownFutureFlag": {"keep": True},
        }
        self.updates = []
        self.reads = []

    def create_user(self, username, password):
        return "exact-created-id"

    def _set_specific_folders(self, user_id, names):
        pass

    def get(self, path, **kwargs):
        self.reads.append(path)
        return Mock(
            json=lambda: {
                "Id": path.rsplit("/", 1)[-1],
                "Policy": deepcopy(self.policy),
            }
        )

    def set_policy(self, user_id, policy):
        self.updates.append((user_id, deepcopy(policy)))
        self.policy = deepcopy(policy)


@pytest.mark.parametrize("hidden", [True, False])
def test_normal_local_join_applies_exact_id_and_preserves_remote_visibility(
    session, hidden
):
    emby = server()
    invitation = invite(emby, emby_hide_from_lan="hide" if hidden else "show")
    client = CapturingEmby(emby)
    before = deepcopy(client.policy)
    ok, error = client._do_join(
        "family", "Password123", "Password123", "family@example.com", invitation.code
    )
    assert ok, error
    assert client.updates[-1][0] == "exact-created-id"
    assert client.policy["IsHidden"] is hidden
    for key in before.keys() - {"IsHidden"}:
        assert client.policy[key] == before[key]
    assert client.reads == ["/Users/exact-created-id", "/Users/exact-created-id"]


@pytest.mark.parametrize("hidden", [True, False])
def test_legacy_invite_preserves_emby_visibility_instead_of_new_default(
    session, hidden
):
    emby = server()
    invitation = Invitation(code="LEGACYLAN", servers=[emby], emby_lan_visibility=None)
    client = CapturingEmby(emby)
    client.policy["IsHidden"] = hidden
    client.configure_invited_user("old-exact-id", invitation)
    assert client.policy["IsHidden"] is hidden
    assert client.updates[-1][0] == "old-exact-id"


def test_emby_client_does_not_apply_a_different_servers_snapshot(session):
    emby = server()
    other = server()
    invitation = Invitation(code="OTHERLAN", emby_lan_visibility={str(other.id): True})
    client = CapturingEmby(emby)
    with pytest.raises(ValueError, match="administrator review"):
        client.configure_invited_user("exact-id", invitation)
    assert not client.updates
    assert client.policy["IsHidden"] is False


@pytest.mark.parametrize("value", ["false", "true", 0, 1, None])
def test_malformed_visibility_is_not_coerced_or_silently_ignored(session, value):
    emby = server()
    invitation = Invitation(code="BADVIS", emby_lan_visibility={str(emby.id): value})
    client = CapturingEmby(emby)
    with pytest.raises(ValueError, match="administrator review"):
        client.configure_invited_user("exact-id", invitation)
    assert not client.updates


@pytest.mark.parametrize("hidden", [True, False])
def test_jellyfin_keeps_its_own_visibility_setting(session, hidden):
    jf = server("jellyfin", hide_users_from_login=hidden)
    client = JellyfinClient.__new__(JellyfinClient)
    client._attach_server_row(jf)
    invitation = Invitation(code="JFLAN", emby_lan_visibility={str(jf.id): not hidden})
    assert client.invitation_login_policy(invitation) == {"IsHidden": hidden}


@pytest.mark.parametrize("hidden", [True, False])
def test_connect_flow_applies_visibility_to_provisioned_id(
    client,
    setup_connect,  # noqa: F811
    monkeypatch,
    hidden,
):
    invitation, fake = setup_connect
    invitation.emby_lan_visibility = {str(invitation.servers[0].id): hidden}
    db.session.commit()
    original = fake.request

    def seeded_policy(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if urlsplit(url).path == "/Users/New":
            fake.user["Policy"].update(
                IsHidden=not hidden,
                IsHiddenRemotely=True,
                IsHiddenFromUnusedDevices=False,
            )
        return response

    monkeypatch.setattr(fake, "request", seeded_policy)
    response = submit(client)
    assert "Connect link verified" in response.text
    assert fake.user["Policy"]["IsHidden"] is hidden
    assert fake.user["Policy"]["IsHiddenRemotely"] is True
    assert fake.user["Policy"]["IsHiddenFromUnusedDevices"] is False
    updates = [
        path
        for method, path, _ in fake.calls
        if method == "POST" and path.endswith("/Policy")
    ]
    assert updates and set(updates) == {f"/Users/{UID}/Policy"}


SERVER_FORM = {
    "server_name": "Family Emby",
    "server_type": "emby",
    "server_url": "http://unused.invalid",
    "api_key": "test",
}


def test_server_default_can_be_saved_and_old_edit_forms_preserve_it(
    admin_client, monkeypatch
):
    emby = server()
    monkeypatch.setattr(
        "app.blueprints.media_servers.routes.check_server_connection",
        lambda *_args, **_kwargs: (True, ""),
    )
    path = f"/settings/servers/{emby.id}/edit"
    for choice in ("false", "true"):
        response = admin_client.post(
            path, data={**SERVER_FORM, "emby_hide_users_from_lan": choice}
        )
        assert response.status_code in (200, 302)
        db.session.refresh(emby)
        assert emby.emby_hide_users_from_lan is (choice == "true")
    emby.emby_hide_users_from_lan = False
    db.session.commit()
    admin_client.post(path, data=SERVER_FORM)
    db.session.refresh(emby)
    assert emby.emby_hide_users_from_lan is False


def test_create_server_defaults_hidden_when_old_form_omits_setting(
    admin_client, monkeypatch
):
    monkeypatch.setattr(
        "app.blueprints.media_servers.routes.check_server_connection",
        lambda *_args, **_kwargs: (True, ""),
    )
    sync = Mock(return_value=[])
    monkeypatch.setattr(
        "app.blueprints.media_servers.routes.list_users_for_server", sync
    )
    response = admin_client.post("/settings/servers/create", data=SERVER_FORM)
    assert response.status_code == 302
    assert MediaServer.query.one().emby_hide_users_from_lan is True


@pytest.mark.parametrize("fault", ["ignored", "read_failure", "wrong_id"])
def test_local_join_cannot_succeed_without_exact_visibility_readback(
    session, monkeypatch, caplog, fault
):
    emby = server()
    invitation = invite(emby, emby_hide_from_lan="hide")
    media = CapturingEmby(emby)
    original_get = media.get
    original_set = media.set_policy

    def read(path, **kwargs):
        if media.updates and fault == "read_failure":
            raise requests.Timeout("SENSITIVE-REMOTE-RESPONSE")
        response = original_get(path, **kwargs)
        if media.updates and fault == "wrong_id":
            return Mock(
                json=lambda: {
                    "Id": "different-existing-user",
                    "Policy": deepcopy(media.policy),
                }
            )
        return response

    def write(user_id, policy):
        original_set(user_id, policy)
        if fault == "ignored":
            media.policy["IsHidden"] = False

    monkeypatch.setattr(media, "get", read)
    monkeypatch.setattr(media, "set_policy", write)
    ok, error = media._do_join(
        "family", "Password123", "Password123", "family@example.com", invitation.code
    )
    assert not ok
    assert not invitation.used
    assert User.query.count() == 0
    assert "SENSITIVE-REMOTE-RESPONSE" not in error + caplog.text
    assert [uid for uid, _policy in media.updates] == ["exact-created-id"]


@pytest.mark.parametrize("fault", ["ignored", "read_failure"])
def test_connect_visibility_failure_retries_same_id_without_completing(
    client,
    setup_connect,  # noqa: F811
    monkeypatch,
    fault,
):
    invitation, fake = setup_connect
    invitation.emby_lan_visibility = {str(invitation.servers[0].id): True}
    db.session.commit()
    original = fake.request
    fail = {"active": True, "written": False}

    def failing_readback(method, url, **kwargs):
        path = urlsplit(url).path
        if (
            fail["active"]
            and fail["written"]
            and method == "GET"
            and path == f"/Users/{UID}"
            and fault == "read_failure"
        ):
            raise requests.Timeout("SENSITIVE-REMOTE-RESPONSE")
        response = original(method, url, **kwargs)
        if (
            method == "POST"
            and path == f"/Users/{UID}/Policy"
            and kwargs["json"].get("IsHidden") is True
        ):
            fail["written"] = True
            if fail["active"] and fault == "ignored":
                fake.user["Policy"]["IsHidden"] = False
        return response

    monkeypatch.setattr(fake, "request", failing_readback)
    response = submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "configuring"
    assert attempt.external_user_id == UID
    assert not invitation.used
    assert fake.user["Policy"]["IsDisabled"] is True
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert "SENSITIVE-REMOTE-RESPONSE" not in response.text
    fail["active"] = False
    client.post(PATH, data={})
    assert invitation.used
    assert attempt.state == "complete"
    assert fake.user["Policy"]["IsHidden"] is True
    assert fake.count("/Users/New") == 1
