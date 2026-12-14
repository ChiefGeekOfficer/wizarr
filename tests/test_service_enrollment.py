# ruff: noqa: F811
"""Enrollment reuses the single-use invitation flow with verified recipients."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from app.models import Invitation, Library, MediaServer, User
from app.native_models import utcnow
from app.services import enrollment as service
from app.services import invites, seerr
from app.services import portal_auth as auth
from app.services.media.jellyfin import JellyfinClient
from tests.test_portal_auth import approved, mailbox  # noqa: F401


@pytest.fixture
def library(session):
    server = MediaServer(
        name="Extra",
        server_type="emby",
        url="https://new.example.org",
        allow_downloads=True,
    )
    library = Library(server=server, name="Movies", external_id="mov")
    session.add(library)
    session.commit()
    return library


def test_policy_is_opt_in_and_library_selection_fails_closed(
    approved, library, session
):
    assert service.options([approved]) == []
    for ids in ([], [library.id, library.id + 1]):
        with pytest.raises(service.EnrollmentError):
            service.save_policy(library.server, mode="self", libraries=ids)
    service.save_policy(library.server, mode="self", libraries=[library.id])
    assert len(service.options([approved])) == 1
    library.external_id = "new"
    session.commit()
    with pytest.raises(service.EnrollmentError):
        service.enroll([approved], library.server_id)


def test_request_decision_is_atomic(approved, library, session):
    service.save_policy(
        library.server, mode="request", libraries=[library.id], duration="30"
    )
    row = service.enroll([approved], library.server_id)
    assert service.enroll([approved], library.server_id) == row
    assert not Invitation.query.first()
    service.decide(row, False)
    assert service.status(row) == "declined"
    new = service.enroll([approved], library.server_id)
    assert new != row
    service.decide(new, True)
    assert new.invitation.duration == "30"
    assert new.invitation.libraries == [library]
    assert not new.invitation.allow_downloads
    assert service.ready_invite([approved], new.id) == new.invitation
    with pytest.raises(service.EnrollmentError):
        service.decide(new, False)
    assert Invitation.query.count() == 1


def test_revoked_approval_prevents_decision(approved, library, session):
    service.save_policy(library.server, mode="request", libraries=[library.id])
    row = service.enroll([approved], library.server_id)
    auth.grant_portal([approved], False)
    session.commit()
    assert not service.can_approve(row)
    with pytest.raises(service.EnrollmentError):
        service.decide(row, True)
    assert row.state == "pending" and not row.invitation


def test_setup_checks_the_session_and_mailbox_before_remote_work(
    approved, library, session, app, mailbox
):
    approved.expires = utcnow() + timedelta(days=2)
    service.save_policy(library.server, mode="self", libraries=[library.id])
    row = service.enroll([approved], library.server_id)
    assert service.enroll([approved], library.server_id) == row
    assert not invites.is_invite_valid(row.invitation.code)[0]
    from flask import session as browser

    with app.test_request_context():
        from app.blueprints.portal import _start_session

        _start_session({"binding": row.binding, "email": row.email})
        browser["portal"]["restored"] = True
        assert not invites.is_invite_valid(row.invitation.code)[0]
        browser["portal"]["restored"] = False
        assert invites.is_invite_valid(row.invitation.code)[0]
        client = Mock(server_id=library.server_id)
        ok, _ = JellyfinClient._do_join(
            client,
            "member",
            "secret123",
            "secret123",
            "other@example.org",
            row.invitation.code,
        )
        assert not ok
        client.create_user.assert_not_called()
        link = seerr.SeerrLink(
            person=seerr.person([approved]),
            email=row.email,
            remote_id=123,
            binding=row.binding,
            fingerprint="test",
        )
        session.add(link)
        session.commit()
        context = service.authorize(row.invitation, row.email, library.server_id)
        user = JellyfinClient._create_user_with_identity_linking(
            client,
            {
                "username": "new",
                "email": row.email,
                "token": "new",
                "code": row.invitation.code,
                "server_id": library.server_id,
            },
        )
        service.activate(context, user)
        invites.mark_server_used(row.invitation, library.server_id, user)
        accounts = auth.approved_accounts(row.email)
        assert accounts == [approved, user]
        assert link.person == seerr.person(accounts)
        assert link.binding == auth.account_binding(accounts)
        assert user.expires == approved.expires
        assert service.status(row) == "accepted"
        assert service.options(accounts) == []


def test_no_implicit_linking_to_existing_account(approved, library, session):
    service.save_policy(library.server, mode="self", libraries=[library.id])
    session.add(
        User(
            server=library.server,
            username="other",
            email=approved.email.lower(),
            token="token",
            code="admin",
        )
    )
    session.commit()
    assert service.options([approved]) == []


def test_reissue_releases_obsolete_policy_invitation(approved, library):
    service.save_policy(library.server, mode="self", libraries=[library.id])
    row = service.enroll([approved], library.server_id)
    service.save_policy(
        library.server, mode="request", libraries=[library.id], duration="3"
    )
    assert service.status(row) == "revoked"
    new = service.enroll([approved], library.server_id)
    assert service.status(row) == "expired"
    assert new.state == "pending"
    service.decide(new, True)
    assert new.invitation.duration == "3"
    assert service.status(new) == "ready"


def test_plex_cannot_use_a_different_account_or_overwrite_a_share(
    approved, library, session, app, mailbox, monkeypatch
):
    from app.blueprints.portal import _start_session
    from app.services.media import plex

    library.server.server_type = "plex"
    service.save_policy(library.server, mode="self", libraries=[library.id])
    row = service.enroll([approved], library.server_id)
    with app.test_request_context():
        _start_session({"binding": row.binding, "email": row.email})
        monkeypatch.setattr(
            plex, "MyPlexAccount", lambda **kw: Mock(id="12", email="other@example.org")
        )
        with pytest.raises(service.EnrollmentError):
            plex.handle_oauth_token(app, "token", row.invitation.code)
        client = Mock()
        client.invite_friend.side_effect = plex.PlexInvitationError("already sharing")
        monkeypatch.setattr(plex, "get_client_for_media_server", lambda server: client)
        with pytest.raises(plex.PlexInvitationError):
            plex._invite_user(row.email, row.invitation.code, 14, library.server)
        assert client.invite_friend.call_args.args[1:5] == (
            ["Movies"],
            False,
            False,
            False,
        )
        client.update_user_libraries.assert_not_called()
        client.update_user_permissions.assert_not_called()


def test_emby_join_respects_restricted_permissions(
    approved, library, app, mailbox, monkeypatch
):
    from app.blueprints.portal import _start_session
    from app.services.media.emby import EmbyClient

    server = library.server
    server.allow_mobile_uploads = True
    server.allow_live_tv = True
    service.save_policy(server, mode="self", libraries=[library.id])
    row = service.enroll([approved], server.id)
    remote_id = "a" * 32
    client = EmbyClient(media_server=server)
    monkeypatch.setattr(client, "create_user", Mock(return_value=remote_id))
    monkeypatch.setattr(client, "_set_specific_folders", Mock())
    policy = {"IsHidden": True, "AllowCameraUpload": True}
    response = Mock()
    response.json.return_value = {"Id": remote_id, "Policy": policy}
    monkeypatch.setattr(client, "get", Mock(return_value=response))
    monkeypatch.setattr(client, "set_policy", Mock())
    monkeypatch.setattr(
        "app.services.ombi_client.schedule_media_user_on_connections", Mock()
    )
    with app.test_request_context():
        _start_session({"binding": row.binding, "email": row.email})
        ok, msg = client.join(
            "new", "password1", "password1", row.email, row.invitation.code
        )
        assert ok, msg
        client._set_specific_folders.assert_called_once_with(remote_id, ["mov"])
        assert client.set_policy.call_count == 1
        assert policy["EnableContentDownloading"] is False
        assert policy["EnableLiveTvAccess"] is False
        assert policy["AllowCameraUpload"] is False
        assert len(auth.approved_accounts(row.email)) == 2
