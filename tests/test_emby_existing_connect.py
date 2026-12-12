"""Existing-account setup never provisions or changes local accounts/policies."""

import copy
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest

from app.extensions import db
from app.models import EmbyConnectSetup, Invitation, MediaServer, User
from app.services import emby_existing_connect as service
from tests.test_emby_connect import UID, FakeEmby

CODE = "e" * 64
PATH = "/emby/setup/" + CODE
EMAIL = "connect@example.com"


@pytest.fixture
def existing(session, monkeypatch):
    session.query(EmbyConnectSetup).delete()
    server = MediaServer(
        name="Existing Family Server",
        server_type="emby",
        url="https://emby.invalid",
        api_key="ADMIN-SECRET",
    )
    session.add(server)
    session.flush()
    user = User(
        username="Existing family",
        email="family@example.com",
        code="ORIGINAL",
        token=UID,
        server_id=server.id,
        expires=datetime(2035, 1, 1, tzinfo=UTC).replace(tzinfo=None),
        notes="Private note",
        is_disabled=False,
        accessible_libraries='["Movies"]',
    )
    session.add(user)
    session.flush()
    setup = EmbyConnectSetup(
        code=CODE,
        user_id=user.id,
        server_id=server.id,
        external_user_id=UID,
        username=user.username,
        email=user.email,
        recipient_email=user.email,
        expires_at=datetime.now(UTC) + timedelta(days=1),
        active_key="active-existing",
    )
    session.add(setup)
    session.commit()
    fake = FakeEmby()
    fake.user = {
        "Id": UID,
        "Name": user.username,
        "Policy": {
            "EnableAllFolders": False,
            "EnabledFolders": ["movies"],
            "IsDisabled": False,
            "IsHidden": True,
        },
        "HasPassword": True,
    }
    original_request = fake.request

    def restricted_request(method, url, **kwargs):
        path = urlsplit(url).path
        assert (method, path) in {
            ("GET", f"/Users/{UID}"),
            ("POST", f"/Users/{UID}/Connect/Link"),
        }, "Account/policy/password mutation is forbidden"
        return original_request(method, url, **kwargs)

    monkeypatch.setattr(fake, "request", restricted_request)
    monkeypatch.setattr("app.services.emby_connect.get_http_session", lambda: fake)
    create = Mock(return_value="123456")
    check = Mock(return_value="waiting")
    monkeypatch.setattr(service, "create_pin", create)
    monkeypatch.setattr(service, "check_pin", check)
    before = {
        column.key: getattr(user, column.key) for column in User.__table__.columns
    }
    policy = copy.deepcopy(fake.user["Policy"])
    yield setup, user, server, fake, create, check
    # This assertion applies even to failed/partial setup and polling.
    current = session.get(User, user.id)
    if current is not None and current.token == UID and current.server_id == server.id:
        assert {
            column.key: getattr(current, column.key)
            for column in User.__table__.columns
        } == before
    assert fake.user is None or fake.user.get("Policy") == policy
    assert Invitation.query.count() == 0


def prepare(client):
    return client.post(PATH, data={"action": "prepare_signup", "connect_email": EMAIL})


def finish(client):
    return client.post(PATH, data={"action": "finish", "connect_email": EMAIL})


def test_get_does_not_claim_or_contact_emby(app, client, existing):
    setup, _user, _server, fake, create, _check = existing
    for browser in (client, app.test_client()):
        response = browser.get(PATH)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert response.headers["Referrer-Policy"] == "no-referrer"
        assert 'name="password"' not in response.text
    assert setup.owner_hash is None
    assert fake.calls == []
    create.assert_not_called()


def test_prepare_is_local_only_and_other_browser_cannot_claim(app, client, existing):
    setup, user, server, fake, create, _check = existing
    assert prepare(client).status_code == 302
    assert setup.owner_hash
    assert setup.state == "connect_waiting"
    assert setup.connect_email == EMAIL
    assert fake.calls == []
    other = app.test_client()
    response = other.get(PATH)
    assert response.status_code == 410
    assert user.username not in response.text
    assert server.name not in response.text
    assert other.post(PATH + "/resume").status_code == 403
    assert finish(other).status_code == 410
    create.assert_not_called()


@pytest.mark.parametrize("email", ["", "bad", "wrong.example.com"])
def test_invalid_first_post_does_not_claim(client, existing, email):
    setup, _user, _server, fake, _create, _check = existing
    assert (
        client.post(PATH, data={"action": "finish", "connect_email": email}).status_code
        == 200
    )
    assert setup.owner_hash is None
    assert setup.state == "connect_details"
    assert fake.calls == []


@pytest.mark.parametrize("suffix", ["", "/resume", "/status", "/pin"])
def test_all_mutations_require_csrf(app, client, existing, monkeypatch, suffix):
    setup, _user, _server, fake, _create, _check = existing
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert (
        client.post(
            PATH + suffix, data={"action": "finish", "connect_email": EMAIL}
        ).status_code
        == 400
    )
    assert setup.owner_hash is None
    assert fake.calls == []


def test_verified_link_completes_only_setup_and_replay_is_inert(client, existing):
    setup, _user, _server, fake, create, _check = existing
    assert finish(client).status_code == 302
    assert setup.state == "complete"
    assert setup.finished_at is not None
    assert setup.active_key == "active-existing"
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert fake.count("/Users/New") == 0
    create.assert_not_called()
    before = len(fake.calls)
    finish(client)
    client.post(PATH + "/resume")
    client.post(PATH + "/status")
    assert len(fake.calls) == before


def test_signup_resume_is_one_shot(client, existing):
    setup, _user, _server, fake, create, _check = existing
    prepare(client)
    fake.result["IsNewUserInvitation"] = True
    assert client.post(PATH + "/resume").status_code == 200
    assert setup.state == "signup"
    assert setup.finished_at is None
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before
    create.assert_not_called()


def test_pending_autostarts_pin_but_never_claims_confirmation(client, existing):
    setup, _user, _server, fake, create, _check = existing
    fake.result["IsPending"] = True
    finish(client)
    assert setup.state == "pending"
    assert setup.finished_at is None
    create.assert_called_once()
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    client.post(PATH + "/status")
    assert setup.state == "pending"
    assert fake.count("/Connect/Pending") == 0
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


@pytest.mark.parametrize(
    "change",
    [
        {"ConnectUserId": "already-linked"},
        {"ConnectUserName": "partial"},
        {"ConnectUserName": "guest", "ConnectLinkType": "Guest"},
        {"Policy": {"IsDisabled": True}},
    ],
)
def test_changed_account_requires_review_before_link_or_pin(
    client, existing, monkeypatch, change
):
    setup, _user, _server, fake, create, _check = existing
    prepare(client)
    with monkeypatch.context() as patch:
        for key, value in change.items():
            patch.setitem(fake.user, key, value)
        client.post(PATH + "/resume")
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create.assert_not_called()
    assert setup.state == "support"
    assert setup.finished_at is None


def test_already_linked_requires_pin_and_never_overwrites(client, existing):
    setup, _user, _server, fake, create, check = existing
    fake.user.update(
        ConnectUserName="preexisting-account", ConnectLinkType="LinkedUser"
    )
    finish(client)
    assert setup.state == "unverified"
    assert setup.link_is_pending is None
    assert setup.finished_at is None
    assert setup.connect_name == "preexisting-account"
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create.assert_called_once()
    setup.connect_pin_secret = "PIN-STUB"
    db.session.commit()

    def proof(saved, _client):
        saved.connect_pin_secret = None
        saved.connect_verified_at = datetime.now(UTC).replace(tzinfo=None)
        db.session.commit()
        return "verified"

    check.side_effect = proof
    client.post(PATH + "/status")
    assert setup.state == "complete"
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0


def test_changed_link_stops_polling_and_clears_pin(client, existing):
    setup, _user, _server, fake, _create, check = existing
    fake.result["IsPending"] = True
    finish(client)
    setup.connect_pin_secret = "PIN-STUB"
    db.session.commit()
    fake.user["ConnectUserName"] = "replacement"
    response = client.post(PATH + "/status")
    assert response.json["outcome"] == "support"
    assert setup.connect_pin_secret is None
    check.assert_not_called()


def test_expired_pin_can_be_replaced_without_status_poll(client, existing):
    setup, _user, _server, fake, create, _check = existing
    fake.result["IsPending"] = True
    finish(client)
    create.reset_mock()
    setup.connect_pin_secret = "expired"
    setup.connect_pin_created_at = datetime.now(UTC) - timedelta(hours=1)
    db.session.commit()
    assert client.post(PATH + "/pin").status_code == 302
    create.assert_called_once()
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1


def test_wrong_pin_account_keeps_link_and_setup_incomplete(client, existing):
    setup, _user, _server, fake, _create, check = existing
    fake.user.update(
        ConnectUserName="preexisting-account", ConnectLinkType="LinkedUser"
    )
    finish(client)
    setup.connect_pin_secret = "PIN-STUB"
    db.session.commit()
    check.return_value = "wrong_account"
    response = finish(client)
    assert response.status_code == 200
    assert setup.state == "unverified"
    assert setup.finished_at is None
    assert fake.user["ConnectUserName"] == "preexisting-account"
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0


def test_link_changed_out_of_band_requires_support(client, existing):
    setup, _user, _server, fake, _create, _check = existing
    fake.result["IsPending"] = True
    finish(client)
    fake.user["ConnectUserName"] = "different-account"
    finish(client)
    assert setup.state == "support"
    assert setup.finished_at is None
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert fake.user["ConnectUserName"] == "different-account"


@pytest.mark.parametrize("failure", ["http", "lost"])
def test_link_failure_has_no_automatic_relink(client, existing, failure):
    setup, _user, _server, fake, create, _check = existing
    prepare(client)
    if failure == "http":
        fake.fail_path = f"/Users/{UID}/Connect/Link"
    else:
        fake.lose_link = True
    response = client.post(PATH + "/resume")
    assert setup.state == "link_error"
    assert setup.finished_at is None
    assert "DO-NOT-EXPOSE" not in response.text
    create.assert_not_called()
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before
    fake.fail_path = None
    fake.lose_link = False
    finish(client)
    if failure == "lost":
        assert setup.state == "unverified"
        assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    else:
        assert setup.state == "complete"
        assert fake.count(f"/Users/{UID}/Connect/Link") == 2


@pytest.mark.parametrize(
    "change", ["expired", "revoked", "deleted_user", "remote_id", "server_type"]
)
def test_invalidated_binding_never_calls_remote_or_claims(client, existing, change):
    setup, user, server, fake, create, _check = existing
    if change == "expired":
        setup.expires_at = datetime.now(UTC) - timedelta(days=1)
    elif change == "revoked":
        setup.revoked_at = datetime.now(UTC)
    elif change == "deleted_user":
        db.session.delete(user)
    elif change == "remote_id":
        user.token = "replacement-user"
    else:
        server.server_type = "plex"
    db.session.commit()
    response = finish(client)
    assert response.status_code == 410
    assert setup.owner_hash is None
    assert setup.finished_at is None
    assert setup.state == "connect_details"
    assert fake.calls == []
    create.assert_not_called()


def test_missing_remote_user_cannot_be_recreated(client, existing):
    setup, _user, _server, fake, create, _check = existing
    fake.user = None
    finish(client)
    assert setup.finished_at is None
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    assert fake.count("/Users/New") == 0
    create.assert_not_called()


def test_poll_uses_shared_lease_and_fifteen_second_throttle(client, existing):
    setup, _user, _server, fake, _create, _check = existing
    fake.result["IsPending"] = True
    finish(client)
    response = client.post(PATH + "/status")
    assert response.json["retry_after"] == 15
    assert response.headers["Retry-After"] == "15"
    before = len(fake.calls)
    assert client.post(PATH + "/status").json["outcome"] == "busy"
    assert len(fake.calls) == before
    assert setup.locked_at is None
    setup.locked_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()
    lease = setup.locked_at
    finish(client)
    assert setup.locked_at == lease
    assert len(fake.calls) == before


@pytest.mark.parametrize(
    "path",
    [
        "/j/" + CODE,
        "/join?code=" + CODE,
        "/emby/connect/" + CODE,
        "/j/" + CODE + "/password",
    ],
)
def test_setup_code_is_not_an_invitation_get(client, existing, path):
    setup, _user, _server, fake, _create, _check = existing
    response = client.get(path)
    assert response.status_code in (200, 302, 404)
    assert setup.owner_hash is None
    assert fake.calls == []
    assert Invitation.query.count() == 0


@pytest.mark.parametrize(
    "path",
    [
        "/join",
        "/invitation/process",
        "/emby/join",
        "/jellyfin/join",
        "/romm/join",
        "/kavita/join",
    ],
)
def test_setup_code_cannot_provision_through_any_join_route(client, existing, path):
    setup, _user, _server, fake, _create, _check = existing
    client.post(
        path,
        data={
            "code": CODE,
            "username": "new-user",
            "email": "new@example.com",
            "password": "NeverCreate123",
            "confirm_password": "NeverCreate123",
        },
    )
    assert setup.owner_hash is None
    assert fake.calls == []
    assert User.query.count() == 1
    assert Invitation.query.count() == 0


@pytest.mark.parametrize(
    "outcome,expected", [("expired", "pin_expired"), ("error", "pin_error")]
)
def test_consumed_pin_status_uses_shared_browser_outcomes(
    client, existing, outcome, expected
):
    setup, _user, _server, fake, _create, check = existing
    fake.result["IsPending"] = True
    finish(client)
    setup.connect_pin_secret = "PIN-STUB"
    db.session.commit()

    def consumed(saved, _client):
        saved.connect_pin_secret = None
        db.session.commit()
        return outcome

    check.side_effect = consumed
    response = client.post(PATH + "/status")
    assert response.json["outcome"] == expected
    assert setup.state == "pending"
    assert setup.finished_at is None


def test_pin_failure_redirects_to_human_readable_page(client, existing):
    _setup, _user, _server, fake, create, _check = existing
    fake.result["IsPending"] = True
    finish(client)
    create.side_effect = RuntimeError("DO-NOT-EXPOSE")
    response = client.post(PATH + "/pin", follow_redirects=True)
    assert response.status_code == 200
    assert "PIN verification could not start" in response.text
    assert "DO-NOT-EXPOSE" not in response.text


def test_stale_local_identity_cache_cannot_retarget_setup(client, existing):
    setup, user, _server, fake, _create, _check = existing
    db.session.execute(
        db.update(User)
        .where(User.id == user.id)
        .values(token="changed-remotely")
        .execution_options(synchronize_session=False)
    )
    # No identity-map expiry: safe_target must re-read this changed row itself.
    assert user.token == UID
    assert not service.available(setup)
    assert user.token == "changed-remotely"
    assert finish(client).status_code == 410
    assert fake.calls == []


def test_revocation_during_link_blocks_completion_and_pin(
    client, existing, monkeypatch
):
    setup, _user, _server, fake, create, _check = existing
    original = fake.request

    def revoke_after_link(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if method == "POST":
            setup.revoked_at = datetime.now(UTC).replace(tzinfo=None)
            db.session.commit()
        return response

    monkeypatch.setattr(fake, "request", revoke_after_link)
    finish(client)
    assert setup.state != "complete"
    assert setup.finished_at is None
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    create.assert_not_called()


@pytest.mark.parametrize("status", [400, 404, 409, 401, 403])
def test_rejected_link_preserves_existing_account_and_requires_explicit_retry(
    client, existing, status
):
    setup, _user, _server, fake, create, _check = existing
    prepare(client)
    fake.fail_path = f"/Users/{UID}/Connect/Link"
    fake.status = status
    response = client.post(PATH + "/resume")
    assert setup.state == (
        "email_unavailable" if status in (400, 404, 409) else "link_error"
    )
    assert setup.finished_at is None
    assert "DO-NOT-EXPOSE" not in response.text
    assert "ADMIN-SECRET" not in response.text
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    before = len(fake.calls)
    client.post(PATH + "/resume")
    assert len(fake.calls) == before
    create.assert_not_called()


def test_exact_remote_readback_id_is_mandatory(client, existing):
    setup, _user, _server, fake, create, _check = existing
    fake.user["Id"] = "another-remote-user"
    finish(client)
    assert setup.finished_at is None
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create.assert_not_called()


def test_user_deleted_during_remote_read_gets_generic_unavailable_page(
    client, existing, monkeypatch
):
    setup, user, server, fake, create, _check = existing
    original = fake.request
    name = user.username

    def delete_after_read(method, url, **kwargs):
        response = original(method, url, **kwargs)
        db.session.delete(user)
        db.session.commit()
        return response

    monkeypatch.setattr(fake, "request", delete_after_read)
    response = finish(client)
    assert response.status_code == 410
    assert name not in response.text
    assert server.name not in response.text
    assert setup.finished_at is None
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0
    create.assert_not_called()


@pytest.mark.parametrize("link", ["same", "removed", "changed"])
def test_verification_only_link_never_offers_signup_or_posts_link(
    client, existing, link
):
    setup, _, _, fake, create_pin, _ = existing
    setup.state = "verify_ready"
    setup.connect_name = "existing-connect"
    db.session.commit()
    if link != "removed":
        fake.user.update(
            ConnectUserName="existing-connect" if link == "same" else "another",
            ConnectLinkType="LinkedUser",
        )
    page = client.get(PATH)
    assert page.status_code == 200 and "Verify my Connect access" in page.text
    assert (
        'name="connect_email"' not in page.text
        and 'value="prepare_signup"' not in page.text
    )
    result = client.post(PATH, data={"action": "finish"})
    assert result.status_code in (200, 302)
    assert not any(method == "POST" for method, _, _ in fake.calls)
    assert create_pin.call_count == (1 if link == "same" else 0)
    if link != "same":
        assert setup.state == "support"
