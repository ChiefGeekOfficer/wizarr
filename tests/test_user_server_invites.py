"""Individual existing-user invitations use destination policies and durable claims."""

from datetime import UTC, datetime, timedelta

import pytest
from werkzeug.datastructures import MultiDict

from app.models import (
    EmbyConnectOnboarding,
    Identity,
    Invitation,
    Library,
    MediaServer,
    User,
)
from tests.test_invitation_email import HX, FakeSMTP, field, mail_setup  # noqa: F401


@pytest.fixture
def source_user(mail_setup, session):  # noqa: F811
    plex = MediaServer(
        name="Original Plex",
        server_type="plex",
        url="http://unused.invalid",
        api_key="PRIVATE-SOURCE-KEY",
    )
    session.add(plex)
    session.flush()
    source = User(
        server_id=plex.id,
        username="existing-family",
        email="family@example.com",
        token="PRIVATE-USER-TOKEN",
        code="ORIGINAL",
        notes="PRIVATE SOURCE NOTE",
        allow_downloads=True,
        allow_live_tv=True,
        accessible_libraries='["Plex Private"]',
    )
    session.add(source)
    session.add_all(
        [
            Library(server_id=plex.id, external_id="1", name="Plex Private"),
            Library(server_id=mail_setup.id, external_id="1", name="Emby Movies"),
            Library(
                server_id=mail_setup.id,
                external_id="2",
                name="Emby Hidden",
                enabled=False,
            ),
        ]
    )
    session.commit()
    return source


def draft(client, user, target, **overrides):
    response = client.get(f"/invite?source_user_id={user.id}", headers=HX)
    assert response.status_code == 200
    data = MultiDict(
        {
            "source_user_id": str(user.id),
            "creation_token": field(response.text, "creation_token"),
            "server_ids": str(target.id),
            "recipient_name": user.username,
            "recipient_email": user.email or "",
            "expires": "week",
            "emby_account_mode": "optional",
        }
    )
    data.update(overrides)
    return data


def submit(client, data):
    return client.post("/invite", data=data, headers=HX)


def test_source_prefill_excludes_owned_server_and_keeps_private_fields_private(
    admin_client, source_user, mail_setup
):
    response = admin_client.get(f"/invite?source_user_id={source_user.id}", headers=HX)
    assert response.status_code == 200
    assert field(response.text, "recipient_name") == source_user.username
    assert field(response.text, "recipient_email") == source_user.email
    assert field(response.text, "source_user_id") == str(source_user.id)
    assert f'id="srv{source_user.server_id}"' not in response.text
    assert f'id="srv{mail_setup.id}"' in response.text
    for secret in (source_user.token, source_user.notes, "PRIVATE-SOURCE-KEY"):
        assert secret not in response.text
    assert not FakeSMTP.messages and Invitation.query.count() == 0


def test_missing_email_can_be_corrected_without_editing_source(
    admin_client, source_user, mail_setup, session
):
    source_user.email = None
    session.commit()
    response = admin_client.get(f"/invite?source_user_id={source_user.id}", headers=HX)
    assert field(response.text, "recipient_email") == ""
    data = draft(admin_client, source_user, mail_setup)
    data["recipient_email"] = "corrected@example.com"
    assert submit(admin_client, data).status_code == 200
    invite = Invitation.query.one()
    assert invite.recipient_email == "corrected@example.com"
    assert source_user.email is None
    assert not FakeSMTP.messages


def test_create_carries_only_destination_permissions_and_no_provisioning(
    admin_client, source_user, mail_setup, session
):
    before = {
        key: getattr(source_user, key)
        for key in (
            "token",
            "username",
            "email",
            "code",
            "notes",
            "server_id",
            "allow_downloads",
            "allow_live_tv",
            "accessible_libraries",
        )
    }
    allowed = Library.query.filter_by(server_id=mail_setup.id, enabled=True).one()
    data = draft(admin_client, source_user, mail_setup)
    data.update(
        {
            "libraries": str(allowed.id),
            "library_picker_used": "true",
            "duration": "30",
            "send_email": "true",
        }
    )
    response = submit(admin_client, data)
    assert response.status_code == 200
    invite = Invitation.query.one()
    assert invite.source_user_id == source_user.id
    assert invite.source_invite_key
    assert [server.id for server in invite.servers] == [mail_setup.id]
    assert [library.id for library in invite.libraries] == [allowed.id]
    assert invite.duration == "30" and invite.emby_account_mode == "optional"
    assert not invite.allow_downloads and not invite.allow_live_tv
    assert not invite.unlimited and not invite.used
    assert User.query.count() == 1 and EmbyConnectOnboarding.query.count() == 0
    session.refresh(source_user)
    assert {key: getattr(source_user, key) for key in before} == before
    assert len(FakeSMTP.messages) == 1
    message, envelope = FakeSMTP.messages[0]
    assert envelope["to_addrs"] == [source_user.email]
    for secret in (
        source_user.token,
        source_user.notes,
        "PRIVATE-SOURCE-KEY",
        "Plex Private",
    ):
        assert secret not in message.as_string()


def test_duplicate_independent_actions_reuse_pending_invite_without_email(
    admin_client, source_user, mail_setup
):
    first = draft(admin_client, source_user, mail_setup)
    first["send_email"] = "true"
    second = draft(admin_client, source_user, mail_setup)
    second["send_email"] = "true"
    assert first["creation_token"] != second["creation_token"]
    assert submit(admin_client, first).status_code == 200
    original = Invitation.query.one()
    second["recipient_email"] = "different@example.com"
    assert submit(admin_client, second).status_code == 200
    assert Invitation.query.count() == 1
    assert Invitation.query.one().id == original.id
    assert Invitation.query.one().recipient_email == source_user.email
    assert len(FakeSMTP.messages) == 1
    assert submit(admin_client, first).status_code == 200
    assert len(FakeSMTP.messages) == 1


@pytest.mark.parametrize("state", ["used", "expired"])
def test_completed_or_expired_invite_can_be_replaced(
    admin_client, source_user, mail_setup, session, state
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    previous = Invitation.query.one()
    if state == "used":
        previous.used = True
    else:
        previous.expires = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    invitations = Invitation.query.order_by(Invitation.id).all()
    assert len(invitations) == 2
    assert invitations[0].source_invite_key is None
    assert invitations[1].source_user_id == source_user.id
    assert invitations[1].source_invite_key


def test_expired_but_interrupted_connect_is_not_replaced(
    admin_client, source_user, mail_setup, session
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    invite = Invitation.query.one()
    invite.expires = datetime.now(UTC) - timedelta(seconds=1)
    session.add(
        EmbyConnectOnboarding(
            invitation_id=invite.id,
            server_id=mail_setup.id,
            slot="single",
            owner_hash="a" * 64,
            username="new-family",
            email=source_user.email,
            connect_email=source_user.email,
            external_user_id="b" * 32,
            state="pending",
        )
    )
    session.commit()
    response = submit(admin_client, draft(admin_client, source_user, mail_setup))
    assert response.status_code in (200, 400)
    assert Invitation.query.count() == 1 and EmbyConnectOnboarding.query.count() == 1
    assert not FakeSMTP.messages


@pytest.mark.parametrize(
    "bad_target", ["same", "missing", "multiple", "nonnumeric", "none"]
)
def test_invalid_destination_cannot_create(
    admin_client, source_user, mail_setup, bad_target
):
    data = draft(admin_client, source_user, mail_setup)
    targets = {
        "same": [str(source_user.server_id)],
        "missing": ["999999"],
        "multiple": [str(source_user.server_id), str(mail_setup.id)],
        "nonnumeric": ["broken"],
        "none": [],
    }
    data.setlist("server_ids", targets[bad_target])
    response = submit(admin_client, data)
    assert response.status_code == 400
    assert Invitation.query.count() == 0 and not FakeSMTP.messages


@pytest.mark.parametrize(
    "override",
    [
        {"unlimited": "true", "recipient_email": ""},
        {"creation_token": "broken"},
        {"creation_token": ""},
    ],
)
def test_single_use_and_source_token_required(
    admin_client, source_user, mail_setup, override
):
    data = draft(admin_client, source_user, mail_setup)
    for key, value in override.items():
        data[key] = value
    assert submit(admin_client, data).status_code == 400
    assert Invitation.query.count() == 0 and not FakeSMTP.messages


def test_source_token_cannot_be_reused_for_another_user(
    admin_client, source_user, mail_setup, session
):
    data = draft(admin_client, source_user, mail_setup)
    other = User(
        server_id=source_user.server_id,
        username="other",
        email="other@example.com",
        token="other",
        code="OTHER",
    )
    session.add(other)
    session.commit()
    data["source_user_id"] = str(other.id)
    assert submit(admin_client, data).status_code == 400
    assert Invitation.query.count() == 0


@pytest.mark.parametrize("library_kind", ["source", "disabled", "nonexistent"])
def test_library_permissions_cannot_cross_server_or_enable_hidden_library(
    admin_client, source_user, mail_setup, library_kind
):
    library = {
        "source": Library.query.filter_by(server_id=source_user.server_id).one().id,
        "disabled": Library.query.filter_by(server_id=mail_setup.id, enabled=False)
        .one()
        .id,
        "nonexistent": 999999,
    }[library_kind]
    data = draft(admin_client, source_user, mail_setup)
    data.update({"libraries": str(library), "library_picker_used": "true"})
    assert submit(admin_client, data).status_code == 400
    assert Invitation.query.count() == 0


def test_known_identity_accounts_are_not_destinations(
    admin_client, source_user, mail_setup, session
):
    identity = Identity(primary_email=source_user.email, nickname="Family nickname")
    source_user.identity = identity
    session.add(
        User(
            server_id=mail_setup.id,
            username="already-there",
            email=source_user.email,
            token="emby-local-id",
            code="KNOWN",
            identity=identity,
        )
    )
    session.commit()
    response = admin_client.get(f"/invite?source_user_id={source_user.id}", headers=HX)
    assert response.status_code == 200
    assert f'id="srv{mail_setup.id}"' not in response.text
    assert not FakeSMTP.messages


def test_normal_invitation_cannot_forge_source_metadata(
    admin_client, source_user, mail_setup
):
    response = admin_client.get("/invite", headers=HX)
    data = {
        "creation_token": field(response.text, "creation_token"),
        "server_ids": str(mail_setup.id),
        "expires": "week",
        "_source_user_id": str(source_user.id),
        "_source_invite_key": "forged",
    }
    assert submit(admin_client, data).status_code == 200
    invite = Invitation.query.one()
    assert invite.source_user_id is None and invite.source_invite_key is None


def test_deleted_source_and_unknown_source_do_not_create(
    admin_client, source_user, mail_setup, session
):
    data = draft(admin_client, source_user, mail_setup)
    session.delete(source_user)
    session.commit()
    assert submit(admin_client, data).status_code in (400, 404)
    assert admin_client.get(
        "/invite?source_user_id=999999", headers=HX
    ).status_code in (400, 404)
    assert Invitation.query.count() == 0


def test_source_action_requires_admin_login(app, source_user):
    anonymous = app.test_client()
    response = anonymous.get(f"/invite?source_user_id={source_user.id}", headers=HX)
    assert response.status_code in (302, 401)
    assert source_user.email not in response.text


@pytest.mark.parametrize(
    "state, label",
    [("pending", "Pending"), ("used", "Accepted"), ("expired", "Expired")],
)
def test_source_user_details_show_destination_invitation_history(
    admin_client, source_user, mail_setup, session, state, label
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    invite = Invitation.query.one()
    if state == "used":
        invite.used = True
    elif state == "expired":
        invite.expires = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    response = admin_client.get(f"/user/{source_user.id}/details", headers=HX)
    assert response.status_code == 200
    assert invite.code in response.text and mail_setup.name in response.text
    assert label in response.text
    assert source_user.token not in response.text


def test_deleting_source_keeps_destination_invitation(
    admin_client, source_user, mail_setup, session
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    invite_id = Invitation.query.one().id
    session.delete(source_user)
    session.commit()
    session.expire_all()
    invite = session.get(Invitation, invite_id)
    assert invite is not None
    assert invite.source_user_id is None
    assert [server.id for server in invite.servers] == [mail_setup.id]


def test_source_metadata_does_not_leak_into_public_onboarding(
    admin_client, source_user, mail_setup
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    invite = Invitation.query.one()
    response = admin_client.get(f"/emby/connect/{invite.code}")
    assert response.status_code == 200
    assert source_user.email in response.text
    for secret in (
        source_user.token,
        source_user.notes,
        source_user.username,
        "PRIVATE-SOURCE-KEY",
    ):
        assert secret not in response.text


@pytest.mark.parametrize("finished_state", ["expired", "accepted"])
def test_reused_action_stays_consumed_after_original_invite_finishes(
    admin_client, source_user, mail_setup, session, finished_state
):
    first = draft(admin_client, source_user, mail_setup)
    first["send_email"] = "true"
    second = draft(admin_client, source_user, mail_setup)
    second["send_email"] = "true"
    assert submit(admin_client, first).status_code == 200
    original = Invitation.query.one()
    assert submit(admin_client, second).status_code == 200
    if finished_state == "expired":
        original.expires = datetime.now(UTC) - timedelta(seconds=1)
    else:
        original.used = True
    session.commit()
    assert submit(admin_client, second).status_code == 200
    assert Invitation.query.count() == 1
    assert Invitation.query.one().id == original.id
    assert len(FakeSMTP.messages) == 1


def test_reused_action_remains_consumed_after_original_invitation_deleted(
    admin_client, source_user, mail_setup, session
):
    first = draft(admin_client, source_user, mail_setup)
    first["send_email"] = "true"
    second = draft(admin_client, source_user, mail_setup)
    second["send_email"] = "true"
    assert submit(admin_client, first).status_code == 200
    assert submit(admin_client, second).status_code == 200
    session.delete(Invitation.query.one())
    session.commit()
    response = submit(admin_client, second)
    assert response.status_code == 400
    assert "reopen" in response.text.lower()
    assert Invitation.query.count() == 0
    assert len(FakeSMTP.messages) == 1


def test_source_library_picker_shows_only_enabled_destination_libraries(
    admin_client, source_user, mail_setup, monkeypatch
):
    monkeypatch.setattr(
        "app.blueprints.admin.routes.scan_libraries_for_server",
        lambda _server: ([], False),
    )
    response = admin_client.post(
        "/invite/scan-libraries",
        data={"server_id": str(mail_setup.id), "enabled_only": "true"},
        headers=HX,
    )
    assert response.status_code == 200
    assert "Emby Movies" in response.text
    assert "Emby Hidden" not in response.text and "Plex Private" not in response.text
    # Opening the picker changes neither the server's defaults nor source access.
    assert (
        Library.query.filter_by(server_id=mail_setup.id, name="Emby Hidden")
        .one()
        .enabled
        is False
    )
    assert source_user.accessible_libraries == '["Plex Private"]'


def test_source_default_library_selection_snapshots_only_enabled_destination_libraries(
    admin_client, source_user, mail_setup
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    invite = Invitation.query.one()
    assert [library.name for library in invite.libraries] == ["Emby Movies"]
    assert source_user.accessible_libraries == '["Plex Private"]'


@pytest.mark.parametrize("target_type", ["emby", "jellyfin", "plex"])
def test_source_invitation_cannot_grant_all_when_no_enabled_libraries(
    admin_client, source_user, mail_setup, session, target_type
):
    mail_setup.server_type = target_type
    Library.query.filter_by(server_id=mail_setup.id).update({Library.enabled: False})
    session.commit()
    before = (
        source_user.server_id,
        source_user.token,
        source_user.allow_downloads,
        source_user.accessible_libraries,
    )
    response = submit(admin_client, draft(admin_client, source_user, mail_setup))
    assert response.status_code == 400
    assert "librar" in response.text.lower()
    assert Invitation.query.count() == 0 and not FakeSMTP.messages
    assert (
        source_user.server_id,
        source_user.token,
        source_user.allow_downloads,
        source_user.accessible_libraries,
    ) == before


def test_reused_action_returns_original_after_destination_account_is_linked(
    admin_client, source_user, mail_setup, session
):
    first = draft(admin_client, source_user, mail_setup)
    first["send_email"] = "true"
    second = draft(admin_client, source_user, mail_setup)
    second["send_email"] = "true"
    assert submit(admin_client, first).status_code == 200
    original = Invitation.query.one()
    assert submit(admin_client, second).status_code == 200
    original.used = True
    identity = Identity(primary_email=source_user.email)
    source_user.identity = identity
    session.add(
        User(
            server_id=mail_setup.id,
            username="accepted-family",
            email=source_user.email,
            token="destination-user-id",
            code=original.code,
            identity=identity,
        )
    )
    session.commit()
    # Target is no longer eligible for a new invitation, but this consumed action
    # must still return its original result without issuing another email.
    response = submit(admin_client, second)
    assert response.status_code == 200
    assert original.code in response.text
    assert Invitation.query.count() == 1 and User.query.count() == 2
    assert len(FakeSMTP.messages) == 1


def test_view_expired_invitation_does_not_issue_a_replacement(
    admin_client, source_user, mail_setup, session
):
    assert (
        submit(admin_client, draft(admin_client, source_user, mail_setup)).status_code
        == 200
    )
    original = Invitation.query.one()
    page = admin_client.get(f"/invite?source_user_id={source_user.id}", headers=HX)
    data = {
        "source_user_id": str(source_user.id),
        "server_ids": str(mail_setup.id),
        "creation_token": field(page.text, "creation_token"),
        "view_invitation": field(page.text, "view_invitation"),
    }
    original.expires = datetime.now(UTC) - timedelta(seconds=15)
    session.commit()
    response = submit(admin_client, data)
    assert response.status_code == 400
    assert "changed or expired" in response.text
    assert Invitation.query.count() == 1
    assert not FakeSMTP.messages
