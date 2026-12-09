"""Fresh service-level checks cannot be bypassed by stale pages or direct calls."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from app.extensions import db
from app.models import (
    EmbyConnectSetup,
    EmbyConnectSetupAction,
    EmbyConnectSetupMail,
    User,
)
from app.services import emby_account_status, emby_setup_email, emby_setup_links
from tests.test_emby_connect import UID, FakeEmby
from tests.test_invitation_email import FakeSMTP, mail_setup  # noqa: F401


def status(state="unlinked", name=None):
    return {
        "state": state,
        "can_setup": state == "unlinked",
        "can_verify": state in ("linked", "pending"),
        "connect_name": name,
    }


@pytest.fixture
def preflight(mail_setup, monkeypatch):  # noqa: F811
    user = User(
        server_id=mail_setup.id,
        username="Existing owner",
        email="owner@example.com",
        code="UNCHANGED",
        token=UID,
    )
    db.session.add(user)
    db.session.commit()
    check = Mock(return_value=status())
    monkeypatch.setattr(emby_account_status, "check_user", check)
    return user, check


@pytest.mark.parametrize(
    "state,name",
    [
        ("linked", "family"),
        ("pending", "family"),
        ("verified", "family"),
        ("unavailable", None),
        ("review", None),
    ],
)
def test_normal_create_rejects_non_unlinked_live_status(preflight, state, name):
    user, check = preflight
    check.return_value = status(state, name)
    with pytest.raises(ValueError):
        emby_setup_links.create_or_reuse(user, "blocked", user.email)
    assert EmbyConnectSetup.query.count() == EmbyConnectSetupAction.query.count() == 0
    assert not FakeSMTP.connections
    check.assert_called_once()


def test_reuse_does_not_trust_original_unlinked_check(preflight):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "created", user.email)
    check.return_value = status("linked", "family")
    for key in ("created", "new-action"):
        with pytest.raises(ValueError):
            emby_setup_links.create_or_reuse(user, key, user.email)
    assert EmbyConnectSetup.query.count() == EmbyConnectSetupAction.query.count() == 1
    assert saved.connect_name is None and saved.owner_hash is None


@pytest.mark.parametrize(
    "state,name",
    [
        ("linked", "family"),
        ("pending", "family"),
        ("verified", "family"),
        ("unavailable", None),
    ],
)
def test_send_rechecks_link_created_since_generation(preflight, state, name):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "created", user.email)
    check.return_value = status(state, name)
    assert emby_setup_email.send_setup(saved, "stale-send")
    assert EmbyConnectSetupMail.query.count() == 0
    assert saved.email_status is None
    assert not FakeSMTP.connections


def test_live_check_exception_is_sanitized_and_writes_nothing(preflight, caplog):
    user, check = preflight
    check.side_effect = RuntimeError("SECRET-TOKEN PRIVATE-API-KEY")
    with pytest.raises(ValueError) as exc:
        emby_setup_links.create_or_reuse(user, "failed", user.email)
    assert "SECRET" not in str(exc.value)
    assert "PRIVATE" not in caplog.text
    assert EmbyConnectSetup.query.count() == EmbyConnectSetupAction.query.count() == 0


def test_normal_link_with_prior_checkpoint_is_not_resent_after_remote_unlink(preflight):
    user, _check = preflight
    saved = emby_setup_links.create_or_reuse(user, "created", user.email)
    saved.connect_name = "previous-family"
    db.session.commit()
    assert emby_setup_email.send_setup(saved, "no-resend")
    with pytest.raises(ValueError, match="review"):
        emby_setup_links.create_or_reuse(user, "no-reuse", user.email)
    assert saved.connect_name == "previous-family"
    assert EmbyConnectSetupMail.query.count() == 0 and not FakeSMTP.connections


@pytest.mark.parametrize("state", ["linked", "pending"])
def test_explicit_verification_snapshots_exact_name_and_sends_distinct_email(
    preflight, state
):
    user, check = preflight
    check.return_value = status(state, "ExactConnectName")
    saved = emby_setup_links.create_or_reuse(
        user, "verification", user.email, verification=True
    )
    assert saved.connect_name == "ExactConnectName"
    assert saved.state == "verify_ready"
    assert saved.connect_verified_at is None
    assert saved.link_is_pending is None
    assert emby_setup_email.send_setup(saved, "verify-send", verification=True) is None
    assert len(FakeSMTP.messages) == 1
    message, _envelope = FakeSMTP.messages[0]
    assert message["Subject"] == "Verify Emby Connect for your existing account"
    assert "already has a Connect link" in message.get_content()
    assert "will not replace the link" in message.get_content()
    assert "signup" not in message.get_content()
    assert "PIN page" in message.get_content()
    assert user.code == "UNCHANGED"


@pytest.mark.parametrize(
    "state,name",
    [("unlinked", None), ("verified", "family"), ("unavailable", None), ("linked", "")],
)
def test_verification_requires_current_link_without_saved_verified_proof(
    preflight, state, name
):
    user, check = preflight
    check.return_value = status(state, name)
    with pytest.raises(ValueError):
        emby_setup_links.create_or_reuse(
            user, "blocked-verification", user.email, verification=True
        )
    assert EmbyConnectSetup.query.count() == 0


@pytest.mark.parametrize("claimed", [False, True])
def test_normal_journal_is_never_coerced_to_verification(preflight, claimed):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "normal", user.email)
    if claimed:
        saved.owner_hash = "old-browser"
        saved.state = "connect_waiting"
        saved.connect_email = "chosen@example.com"
        db.session.commit()
    before = (saved.owner_hash, saved.state, saved.connect_email, saved.connect_name)
    check.return_value = status("linked", "linked-since-generation")
    with pytest.raises(ValueError, match="Revoke"):
        emby_setup_links.create_or_reuse(
            user, "verification", user.email, verification=True
        )
    assert (
        saved.owner_hash,
        saved.state,
        saved.connect_email,
        saved.connect_name,
    ) == before
    assert EmbyConnectSetupAction.query.count() == 1
    assert emby_setup_email.send_setup(saved, "verify-send", verification=True)
    assert not FakeSMTP.connections


def test_verification_reuse_requires_same_checkpoint(preflight):
    user, check = preflight
    check.return_value = status("linked", "FirstName")
    saved = emby_setup_links.create_or_reuse(
        user, "first", user.email, verification=True
    )
    assert (
        emby_setup_links.create_or_reuse(
            user, "second", user.email, verification=True
        ).id
        == saved.id
    )
    check.return_value = status("linked", "ChangedName")
    with pytest.raises(ValueError):
        emby_setup_links.create_or_reuse(user, "third", user.email, verification=True)
    assert emby_setup_email.send_setup(saved, "changed-send", verification=True)
    assert saved.connect_name == "FirstName"
    assert not FakeSMTP.connections


def test_same_send_key_remains_consumed_without_rechecking_or_resending(preflight):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "create", user.email)
    assert emby_setup_email.send_setup(saved, "once") is None
    calls = check.call_count
    check.side_effect = RuntimeError("Server went offline")
    assert emby_setup_email.send_setup(saved, "once")
    assert check.call_count == calls
    assert len(FakeSMTP.messages) == 1


def test_account_rebinding_during_live_check_prevents_issuance(preflight):
    user, check = preflight

    def changed(_user):
        db.session.execute(
            db.update(User)
            .where(User.id == user.id)
            .values(token="different-user")
            .execution_options(synchronize_session=False)
        )
        db.session.commit()
        return status()

    check.side_effect = changed
    with pytest.raises(ValueError, match="changed"):
        emby_setup_links.create_or_reuse(user, "changed", user.email)
    assert EmbyConnectSetup.query.count() == EmbyConnectSetupAction.query.count() == 0


def test_account_rebinding_during_live_check_prevents_mail_claim(preflight):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "created", user.email)

    def changed(_user):
        db.session.execute(
            db.update(User)
            .where(User.id == user.id)
            .values(token="different-user")
            .execution_options(synchronize_session=False)
        )
        db.session.commit()
        return status()

    check.side_effect = changed
    assert emby_setup_email.send_setup(saved, "changed-send")
    assert EmbyConnectSetupMail.query.count() == 0 and not FakeSMTP.connections


def test_revoke_stays_available_offline(preflight):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "created", user.email)
    check.reset_mock()
    check.side_effect = RuntimeError("offline")
    emby_setup_links.revoke(saved)
    check.assert_not_called()
    assert saved.revoked_at and saved.active_key is None


def test_verification_link_removed_before_open_never_posts_link(
    client, preflight, monkeypatch
):
    user, check = preflight
    check.return_value = status("linked", "ExistingName")
    saved = emby_setup_links.create_or_reuse(
        user, "verify", user.email, verification=True
    )
    fake = FakeEmby()
    fake.user = {"Id": UID, "Name": user.username, "Policy": {}}
    monkeypatch.setattr("app.services.emby_connect.get_http_session", lambda: fake)
    client.post(
        "/emby/setup/" + saved.code,
        data={"action": "finish", "connect_email": "other@example.com"},
    )
    assert saved.state == "support"
    assert saved.finished_at is None
    assert fake.count(f"/Users/{UID}/Connect/Link") == 0


def test_operation_in_flight_blocks_smtp_claim_even_with_stale_allowed_status(
    preflight,
):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "create", user.email)
    saved.locked_at = datetime.now(UTC)
    db.session.commit()
    assert emby_setup_email.send_setup(saved, "blocked")
    assert EmbyConnectSetupMail.query.count() == 0 and not FakeSMTP.connections
    saved.locked_at = datetime.now(UTC) - timedelta(minutes=11)
    db.session.commit()
    assert emby_setup_email.send_setup(saved, "later") is None


@pytest.mark.parametrize("state", ["support", "linking"])
@pytest.mark.parametrize("verification", [False, True])
def test_manual_review_journals_are_never_reissued_or_emailed(
    preflight, state, verification
):
    user, check = preflight
    if verification:
        check.return_value = status("linked", "ExistingName")
    saved = emby_setup_links.create_or_reuse(
        user, "created", user.email, verification=verification
    )
    saved.state = state
    db.session.commit()
    with pytest.raises(ValueError, match="administrator review"):
        emby_setup_links.create_or_reuse(
            user, "do-not-reissue", user.email, verification=verification
        )
    assert emby_setup_email.send_setup(saved, "do-not-send", verification=verification)
    assert EmbyConnectSetupAction.query.count() == 1
    assert EmbyConnectSetupMail.query.count() == 0
    assert not FakeSMTP.connections
    assert saved.state == state


def test_shared_ui_eligibility_rejects_unavailable_status_without_network(preflight):
    user, check = preflight
    saved = emby_setup_links.create_or_reuse(user, "created", user.email)
    check.reset_mock()
    with pytest.raises(ValueError):
        emby_setup_links.validate_setup(saved, user, status("unavailable"))
    check.assert_not_called()
