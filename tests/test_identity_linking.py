"""MediaClient._create_user_with_identity_linking and the invitation type.

A user from a limited invite gets the identity of the earlier user with the
same code (the same person on more servers). On an unlimited invite, many
people share the code. There, only a user with the same email gets the
identity of the earlier user.
"""

import pytest

from app.models import Identity, MediaServer
from app.services.invites import create_invite
from app.services.media.jellyfin import JellyfinClient


@pytest.fixture
def servers(session):
    servers = [
        MediaServer(
            name="Jellyfin Server",
            server_type="jellyfin",
            url="http://localhost:8096",
            api_key="test-key-1",
        ),
        MediaServer(
            name="Plex Server",
            server_type="plex",
            url="http://localhost:32400",
            api_key="test-key-2",
        ),
    ]
    session.add_all(servers)
    session.commit()
    return servers


def _invite_code(servers, unlimited):
    invitation = create_invite(
        {
            "server_ids": [str(server.id) for server in servers],
            "unlimited": unlimited,
            "expires": "never",
        }
    )
    return invitation.code


def _create_user(session, code, server, username, email):
    # The linking helper does not use the client state, so no connection is set.
    client = JellyfinClient.__new__(JellyfinClient)
    user = client._create_user_with_identity_linking(
        {
            "username": username,
            "email": email,
            "code": code,
            "server_id": server.id,
            "token": f"token-{username}",
        }
    )
    session.commit()
    return user


def _create_user_with_identity(session, code, server, username, email):
    user = _create_user(session, code, server, username, email)
    identity = Identity(primary_email=email, primary_username=username)
    session.add(identity)
    session.flush()
    user.identity_id = identity.id
    session.commit()
    return user


def test_limited_invite_users_get_linked_across_servers(session, servers):
    code = _invite_code(servers, unlimited=False)
    user1 = _create_user_with_identity(
        session, code, servers[0], "john_doe", "john@example.com"
    )

    user2 = _create_user(session, code, servers[1], "john_doe_plex", "john@example.com")

    assert user2.identity_id == user1.identity_id


def test_same_user_unlimited_invite_multiple_servers(session, servers):
    """The same person (same email) on an unlimited invite gets linked."""
    code = _invite_code(servers, unlimited=True)
    user1 = _create_user_with_identity(
        session, code, servers[0], "john_jellyfin", "john@example.com"
    )

    user2 = _create_user(session, code, servers[1], "john_plex", "john@example.com")

    assert user2.identity_id == user1.identity_id


def test_unlimited_invite_different_users_remain_separate(session, servers):
    """Different people on the same unlimited invite do not share an identity."""
    code = _invite_code(servers[:1], unlimited=True)
    user1 = _create_user_with_identity(
        session, code, servers[0], "user1", "user1@example.com"
    )

    user2 = _create_user(session, code, servers[0], "user2", "user2@example.com")

    assert user1.identity_id is not None
    assert user2.identity_id is None


@pytest.mark.parametrize("code", ["NONEXISTENT123", ""])
def test_code_without_invitation_links_nobody(session, servers, code):
    """With no invitation for the code, the user gets no identity."""
    _create_user_with_identity(session, code, servers[0], "user1", "same@example.com")

    user = _create_user(session, code, servers[1], "user2", "same@example.com")

    assert user.identity_id is None
    assert user.code == code


def _account(
    session, server, name, *, identity=None, source=None, email=None, remote=None
):
    from app.models import User

    user = User(
        username=name,
        email=email or f"{name}@example.test",
        token=f"id-{name}",
        code="imported",
        server_id=server.id,
        identity=identity,
        identity_link_source=source,
        remote_user_id=remote,
    )
    session.add(user)
    session.commit()
    return user


@pytest.mark.parametrize("target_type", ["plex", "emby", "jellyfin"])
def test_person_invite_attaches_different_email_exact_new_account(
    monkeypatch, session, servers, target_type
):
    from app.models import Invitation
    from app.services.media import service

    servers[0].server_type = target_type
    source = _account(session, servers[1], "source")
    invite = Invitation(
        code=f"PERSON-{target_type}", unlimited=False, source_user_id=source.id
    )
    session.add(invite)
    session.commit()
    dest = _create_user(
        session, invite.code, servers[0], "destination", "different@example.test"
    )
    assert dest.identity_id == source.identity_id
    assert dest.identity_link_source == source.identity_link_source == "invitation"
    dest.email = "changed@example.test"
    stranger = _account(session, servers[1], "stranger", email=dest.email)
    monkeypatch.setattr(service, "_sync_server_users", lambda *a, **kw: True)
    service.sync_users(force=True)
    assert dest.identity_id == source.identity_id
    assert stranger.identity_id != dest.identity_id


def test_invite_cannot_steal_account_from_established_person(session, servers):
    from app.models import Invitation
    from app.services.identity_linking import (
        IdentityLinkConflict,
        attach_invitation_user,
    )

    first, second = Identity(primary_username="one"), Identity(primary_username="two")
    source = _account(session, servers[1], "source", identity=first, source="manual")
    dest = _account(
        session, servers[0], "destination", identity=second, source="manual"
    )
    invite = Invitation(code="conflict", unlimited=False, source_user_id=source.id)
    session.add(invite)
    session.commit()
    with pytest.raises(IdentityLinkConflict, match="another person"):
        attach_invitation_user(dest, invite)
    assert dest.identity_id == second.id


def test_person_invite_reusable_is_rejected(session, servers):
    from app.models import Invitation
    from app.services.identity_linking import IdentityLinkConflict, invitation_identity

    source = _account(session, servers[1], "source")
    invite = Invitation(code="reusable", unlimited=True, source_user_id=source.id)
    with pytest.raises(IdentityLinkConflict, match="unlimited"):
        invitation_identity(invite)


def test_manual_merge_keeps_full_groups_without_promoting_unselected_email_matches(
    session, servers
):
    from app.services.identity_linking import link_user_accounts

    third = MediaServer(
        name="Third", server_type="emby", url="http://third.test", api_key="test"
    )
    session.add(third)
    session.commit()
    identity = Identity(primary_username="original")
    first = _account(session, servers[0], "first", identity=identity, source="email")
    unselected = _account(
        session, third, "unselected", identity=identity, source="email"
    )
    second = _account(session, servers[1], "second")
    assert link_user_accounts([first.id, second.id])
    assert first.identity_id == second.identity_id == unselected.identity_id
    assert first.identity_link_source == second.identity_link_source == "manual"
    assert unselected.identity_link_source == "email"


def test_manual_merge_conflicting_server_accounts_is_atomic(session, servers):
    from app.services.identity_linking import link_user_accounts

    first = _account(session, servers[0], "first")
    second = _account(session, servers[0], "second")
    assert not link_user_accounts([first.id, second.id])
    assert first.identity_id is None and second.identity_id is None
    assert not link_user_accounts([first.id, 999999])


def test_background_email_refresh_never_merges_explicit_people(
    monkeypatch, session, servers
):
    from app.services.media import service

    first = _account(
        session,
        servers[0],
        "first",
        email="shared@example.test",
        identity=Identity(primary_username="first"),
        source="manual",
    )
    second = _account(
        session,
        servers[1],
        "second",
        email="shared@example.test",
        identity=Identity(primary_username="second"),
        source="invitation",
    )
    before = (first.identity_id, second.identity_id)
    monkeypatch.setattr(service, "_sync_server_users", lambda *a, **kw: True)
    service.sync_users(force=True)
    assert (first.identity_id, second.identity_id) == before


def test_remote_id_binding_is_immutable_and_server_scoped(session, servers):
    from app.services.identity_linking import IdentityLinkConflict, bind_remote_id

    first = _account(session, servers[0], "first")
    second = _account(session, servers[1], "second")
    bind_remote_id(first, 42, "plex")
    bind_remote_id(second, "42", "plex")
    session.commit()
    with pytest.raises(IdentityLinkConflict, match="changed"):
        bind_remote_id(first, 99, "plex")
    duplicate = _account(session, servers[0], "third")
    with pytest.raises(IdentityLinkConflict, match="more than one"):
        bind_remote_id(duplicate, 42, "plex")
    assert first.remote_user_id == second.remote_user_id == "42"


@pytest.mark.parametrize("remote_id", [42, None])
def test_plex_refresh_preserves_explicit_person_when_email_changes(
    session, servers, monkeypatch, remote_id
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.services.media.plex import PlexClient

    user = _account(
        session,
        servers[1],
        "before",
        remote="42",
        identity=Identity(primary_username="person"),
        source="manual",
    )
    identity_id, user_id = user.identity_id, user.id
    client = PlexClient.__new__(PlexClient)
    client.server_id = servers[1].id
    client.token = "fake-token"
    client._admin = Mock()
    profile = SimpleNamespace(
        id=remote_id,
        email="new@example.test",
        title="After",
        servers=[SimpleNamespace(machineIdentifier="machine")],
    )
    client._admin.users.return_value = [profile]
    client._server = SimpleNamespace(machineIdentifier="machine")
    monkeypatch.setattr(client, "_get_library_access_by_user", lambda _: {})
    monkeypatch.setattr(client, "_sync_user_permissions", lambda *args: None)
    rows = client.list_users()
    assert len(rows) == 1
    assert rows[0].id == user_id
    assert rows[0].email == ("new@example.test" if remote_id else "before@example.test")
    assert rows[0].identity_id == identity_id
    assert rows[0].identity_link_source == "manual"


def test_remote_binding_refuses_changed_server_uuid(session, servers):
    from app.services.identity_linking import IdentityLinkConflict, bind_remote_id

    user = _account(session, servers[0], "bound")
    bind_remote_id(user, "account-1", "emby", server_remote_id="server-original")
    session.commit()
    with pytest.raises(IdentityLinkConflict, match="server identifier changed"):
        bind_remote_id(user, "account-1", "emby", server_remote_id="server-replacement")
    assert user.remote_server_id == "server-original"


def test_database_rejects_duplicate_canonical_account(session, servers):
    from sqlalchemy.exc import IntegrityError

    from app.models import User

    _account(session, servers[0], "original", remote="remote-1")
    duplicate = User(
        username="duplicate",
        email="other@example.test",
        token="other",
        code="other",
        server_id=servers[0].id,
        remote_user_id="remote-1",
    )
    session.add(duplicate)
    with pytest.raises(IntegrityError):
        session.flush()
    session.rollback()


def test_media_uuid_normalization_preserves_plex_server_identifier_case():
    from app.services.identity_linking import canonical_remote_id

    value = "AA112233-4455-6677-8899-AABBCCDDEEFF"
    for platform in ("emby", "jellyfin"):
        assert (
            canonical_remote_id(value, platform) == "aa112233445566778899aabbccddeeff"
        )
    assert canonical_remote_id(value, "server") == value
    assert canonical_remote_id("AbCdEf1234", "server") == "AbCdEf1234"
