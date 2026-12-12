"""Admin status uses live exact-account data, never presence of an email or name search."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from app.models import (
    EmbyConnectOnboarding,
    EmbyConnectSetup,
    Invitation,
    MediaServer,
    User,
)
from app.services import emby_account_status as status
from app.services.emby_connect import ConnectAPIError


@pytest.fixture
def account(session, monkeypatch):
    server = MediaServer(
        name="Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="PRIVATE-KEY",
    )
    user = User(
        server=server,
        username="Family",
        token="exact-id",
        code="empty",
        email="known@example.com",
    )
    session.add(user)
    session.commit()
    raw = {"Id": "exact-id", "Policy": {"IsDisabled": False}}
    calls = []

    def request(client, method, path, **kwargs):
        calls.append((method, path))
        assert client.url == server.url
        return deepcopy(raw)

    monkeypatch.setattr(status, "connect_request", request)
    return user, raw, calls


def evidence(session, user, model=EmbyConnectSetup, **values):
    common = {
        "server_id": user.server_id,
        "user_id": user.id,
        "external_user_id": user.token,
        "username": user.username,
        "email": user.email,
        "connect_email": user.email,
        "connect_name": "family-connect",
        "state": "complete",
        "link_is_pending": False,
        "link_is_new_user_invitation": False,
    }
    if model is EmbyConnectSetup:
        common.update(code="a" * 64, expires_at=datetime.now(UTC) + timedelta(days=7))
    else:
        invitation = Invitation(code="KNOWN", server_id=user.server_id, used=True)
        session.add(invitation)
        session.flush()
        common.update(invitation_id=invitation.id, slot="single", owner_hash="private")
    row = model(**(common | values))
    session.add(row)
    session.commit()
    return row


def test_unlinked_is_checked_by_exact_id_every_time(account):
    user, raw, calls = account
    assert status.check_user(user)["can_setup"] is True
    raw.update(ConnectUserName="family-connect", ConnectLinkType="LinkedUser")
    result = status.check_user(user)
    assert (
        result["state"] == "linked" and result["can_verify"] and not result["can_setup"]
    )
    assert calls == [("GET", "/Users/exact-id")] * 2


@pytest.mark.parametrize("model", [EmbyConnectSetup, EmbyConnectOnboarding])
def test_verified_requires_same_live_link_and_saved_proof(account, session, model):
    user, raw, _ = account
    row = evidence(session, user, model)
    # A completed historical record does not imply the current account remains linked.
    assert status.check_user(user)["state"] == "unlinked"
    raw.update(ConnectUserName="another", ConnectLinkType="LinkedUser")
    assert status.check_user(user)["state"] == "linked"
    raw["ConnectUserName"] = row.connect_name
    result = status.check_user(user)
    assert (
        result["state"] == "verified"
        and not result["can_setup"]
        and not result["can_verify"]
    )
    row.link_is_pending = None
    row.link_is_new_user_invitation = None
    session.commit()
    assert status.check_user(user)["state"] == "linked"
    row.connect_verified_at = datetime.now(UTC)
    session.commit()
    assert status.check_user(user)["state"] == "verified"


@pytest.mark.parametrize("model", [EmbyConnectSetup, EmbyConnectOnboarding])
def test_completed_pin_proof_resolves_its_own_pending_response(account, session, model):
    user, raw, _ = account
    raw.update(ConnectUserName="family-connect", ConnectLinkType="LinkedUser")
    evidence(
        session,
        user,
        model,
        link_is_pending=True,
        connect_verified_at=datetime.now(UTC),
    )
    result = status.check_user(user)
    assert result["state"] == "verified"
    assert result["verified_at"] is not None
    assert not result["can_verify"]


def test_pending_is_saved_evidence_not_guessed_from_link_metadata(account, session):
    user, raw, _ = account
    raw.update(ConnectUserName="family-connect", ConnectLinkType="LinkedUser")
    assert status.check_user(user)["state"] == "linked"
    evidence(session, user, state="pending", link_is_pending=True)
    result = status.check_user(user)
    assert (
        result["state"] == "pending"
        and result["can_verify"]
        and not result["can_setup"]
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"Id": "another-id"},
        {"ConnectUserName": True},
        {"ConnectLinkType": {}},
        {"ConnectUserName": "\nprivate"},
        {"ConnectUserName": "x" * 256},
    ],
)
def test_invalid_responses_fail_closed(account, patch):
    user, raw, _ = account
    raw.update(patch)
    result = status.check_user(user)
    assert (
        result["state"] == "unavailable"
        and not result["can_setup"]
        and not result["can_verify"]
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"ConnectLinkType": "LinkedUser"},
        {"ConnectUserName": "family"},
        {"ConnectUserName": "family", "ConnectLinkType": "Guest"},
        {"ConnectUserId": "central-id"},
        {"Policy": {"IsDisabled": True}},
    ],
)
def test_partial_existing_links_and_disabled_accounts_need_review(account, patch):
    user, raw, _ = account
    raw.update(patch)
    result = status.check_user(user)
    assert (
        result["state"] == "review"
        and not result["can_setup"]
        and not result["can_verify"]
    )


@pytest.mark.parametrize(
    "error",
    [
        ConnectAPIError(401),
        ConnectAPIError(404),
        ConnectAPIError(code="timeout"),
        RuntimeError("PRIVATE-KEY sensitive body"),
    ],
)
def test_failed_check_has_no_setup_fallback_or_sensitive_output(
    account, monkeypatch, caplog, error
):
    user, _, _ = account

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(status, "connect_request", fail)
    result = status.check_user(user)
    assert result["state"] == "unavailable" and not result["can_setup"]
    assert "PRIVATE" not in str(result) + caplog.text


@pytest.mark.parametrize("change", ["token", "url", "key", "delete"])
def test_binding_changes_during_read_are_not_authorization(
    account, session, monkeypatch, change
):
    user, raw, _ = account

    def request(*args, **kwargs):
        if change == "token":
            user.token = "replacement"
        elif change == "url":
            user.server.url = "http://changed.invalid"
        elif change == "key":
            user.server.api_key = "replacement-key"
        else:
            session.delete(user)
        session.commit()
        return raw

    monkeypatch.setattr(status, "connect_request", request)
    result = status.check_user(user)
    assert result["state"] == "unavailable" and not result["can_setup"]


def test_active_setup_lease_prevents_competing_admin_action(account, session):
    user, _, _ = account
    evidence(session, user, state="linking", locked_at=datetime.now(UTC))
    result = status.check_user(user)
    assert result["state"] == "review" and not result["can_setup"]


def test_original_unfinished_invitation_cannot_compete_with_new_setup(account, session):
    user, raw, _ = account
    row = evidence(
        session,
        user,
        EmbyConnectOnboarding,
        state="connect_waiting",
        link_is_pending=None,
        link_is_new_user_invitation=None,
    )
    assert status.check_user(user)["state"] == "review"
    raw.update(ConnectUserName="family-connect", ConnectLinkType="LinkedUser")
    assert not status.check_user(user)["can_verify"]
    row.state = "local_complete"
    session.commit()
    assert status.check_user(user)["state"] == "linked"


def test_new_pending_attempt_supersedes_old_same_name_proof(account, session):
    user, raw, _ = account
    evidence(
        session,
        user,
        EmbyConnectOnboarding,
        created_at=datetime.now(UTC) - timedelta(days=2),
    )
    evidence(session, user, state="pending", link_is_pending=True)
    raw.update(ConnectUserName="family-connect", ConnectLinkType="LinkedUser")
    assert status.check_user(user)["state"] == "pending"
