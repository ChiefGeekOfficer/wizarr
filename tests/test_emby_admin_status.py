"""Saved progress is understandable, per recipient, and never triggers Emby calls."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from app.models import EmbyConnectOnboarding, Invitation, MediaServer


@pytest.fixture
def progress_setup(admin_client, session, monkeypatch):
    server = MediaServer(
        name="Emby",
        server_type="emby",
        url="https://unused.invalid",
        api_key="PRIVATE-KEY",
    )
    invite = Invitation(
        code="PROGRESS1", servers=[server], emby_account_mode="optional"
    )
    session.add(invite)
    session.flush()
    attempt = EmbyConnectOnboarding(
        invitation_id=invite.id,
        server_id=server.id,
        slot="single",
        owner_hash="PRIVATE-OWNER",
        username="Recipient One",
        email="PRIVATE-EMAIL@example.invalid",
        connect_email="PRIVATE-CONNECT@example.invalid",
        external_user_id="PRIVATE-REMOTE-ID",
        state="connect_waiting",
        diagnostic_code="timeout",
    )
    session.add(attempt)
    session.commit()
    remote = Mock(side_effect=AssertionError("Admin status must never contact Emby"))
    monkeypatch.setattr("app.services.emby_connect.connect_request", remote)
    monkeypatch.setattr("app.services.emby_diagnostics.probe_server", remote)
    return invite, attempt, remote


def path(invite):
    return f"/invitation/{invite.id}/emby-status"


def snapshot(row):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


@pytest.mark.parametrize(
    "state,label",
    [
        ("new", "Local setup not started"),
        ("creating", "Creating local account"),
        ("password", "Local setup unfinished"),
        ("configuring", "Applying account settings"),
        ("local_ready", "Choosing sign-in option"),
        ("connect_details", "Choosing Connect account"),
        ("connect_waiting", "Waiting for Connect signup"),
        ("signup", "Signup / email step"),
        ("pending", "Awaiting Connect verification"),
        ("unverified", "Awaiting Connect verification"),
        ("linking", "Link request unfinished"),
        ("link_error", "Connect link needs retry"),
        ("email_unavailable", "Check Connect email"),
        ("support", "Administrator review"),
        ("complete", "Connect verified"),
        ("local_complete", "Local only"),
        ("UNKNOWN-RAW-STATE", "Administrator review"),
    ],
)
def test_individual_progress_is_specific_and_read_only(
    admin_client, session, progress_setup, state, label
):
    invite, attempt, remote = progress_setup
    attempt.state = state
    attempt.diagnostic_code = None
    if state == "local_ready":
        attempt.connect_email = ""
    session.commit()
    before = snapshot(attempt), snapshot(invite)
    response = admin_client.get(path(invite))
    assert (
        response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    )
    assert (
        label in response.text
        and "Recipient One" in response.text
        and f"EC-{attempt.id}" in response.text
    )
    assert 'hx-swap-oob="outerHTML"' in response.text
    assert "PRIVATE" not in response.text and "UNKNOWN-RAW-STATE" not in response.text
    session.expire_all()
    assert (snapshot(attempt), snapshot(invite)) == before
    remote.assert_not_called()


def test_signup_status_does_not_claim_account_or_email_confirmation(
    admin_client, progress_setup
):
    invite, _attempt, _remote = progress_setup
    html = admin_client.get(path(invite)).text
    assert "cannot see whether central signup or email confirmation is finished" in html
    assert "Connect verified" not in html


@pytest.mark.parametrize(
    "age,label", [(1, "Waiting for PIN verification"), (11, "Verification PIN expired")]
)
def test_pin_progress_uses_deadline_not_presence_alone(
    admin_client, session, progress_setup, age, label
):
    invite, attempt, _remote = progress_setup
    attempt.state = "pending"
    attempt.connect_pin_secret = "PRIVATE-CIPHERTEXT"
    attempt.connect_pin_created_at = datetime.now(UTC) - timedelta(minutes=age)
    session.commit()
    html = admin_client.get(path(invite)).text
    assert label in html and "PRIVATE" not in html
    assert "Connect verified" not in html


def test_reusable_invite_counts_terminal_and_unfinished_recipients(
    admin_client, session, progress_setup
):
    invite, attempt, remote = progress_setup
    invite.unlimited = True
    attempt.state = "complete"
    for index, state in enumerate(
        ("complete", "local_complete", "pending", "support"), start=2
    ):
        session.add(
            EmbyConnectOnboarding(
                invitation_id=invite.id,
                server_id=attempt.server_id,
                slot=f"slot-{index}",
                owner_hash=f"PRIVATE-{index}",
                username=f"Recipient {index}",
                email="private@example.invalid",
                connect_email="private@example.invalid",
                state=state,
            )
        )
    session.commit()
    response = admin_client.get(path(invite))
    assert "2 verified · 1 local only · 2 unfinished" in response.text
    for index in range(2, 6):
        assert f"Recipient {index}" in response.text
    assert "Connect verified" in response.text and "Local only" in response.text
    assert "Administrator review" in response.text
    assert "private@example.invalid" not in response.text
    remote.assert_not_called()


def test_no_journal_does_not_imply_email_recipient_signed_up(
    admin_client, session, progress_setup
):
    invite, attempt, _remote = progress_setup
    session.delete(attempt)
    invite.recipient_email = "recipient@example.invalid"
    invite.email_status = "sent"
    session.commit()
    html = admin_client.get(path(invite)).text
    assert "Connect setup not started" in html
    assert "does not confirm that a Connect account exists" in html


@pytest.mark.parametrize("kind", ["plex", "jellyfin"])
def test_other_media_has_no_connect_status_even_with_stray_journal(
    admin_client, session, progress_setup, kind
):
    invite, _attempt, remote = progress_setup
    invite.servers[0].server_type = kind
    session.commit()
    assert admin_client.get(path(invite)).status_code == 404
    html = admin_client.post("/invite/table", data={"status": "all"}).text
    assert f"emby-setup-badge-{invite.id}" not in html
    remote.assert_not_called()


def test_legacy_local_only_invite_without_journal_is_unchanged(
    admin_client, session, progress_setup
):
    invite, attempt, _remote = progress_setup
    session.delete(attempt)
    invite.emby_account_mode = None
    session.commit()
    assert admin_client.get(path(invite)).status_code == 404
    assert "Connect progress" not in admin_client.post("/invite/table").text


def test_status_requires_admin_and_missing_invite_is_404(
    app, admin_client, progress_setup
):
    invite, _attempt, remote = progress_setup
    assert app.test_client().get(path(invite)).status_code in (302, 401)
    assert admin_client.get("/invitation/999999/emby-status").status_code == 404
    remote.assert_not_called()


def test_refresh_updates_saved_completion_badge_without_remote_request(
    admin_client, session, progress_setup
):
    invite, attempt, remote = progress_setup
    assert "Waiting for Connect signup" in admin_client.get(path(invite)).text
    attempt.state = "complete"
    session.commit()
    html = admin_client.get(path(invite)).text
    assert "Connect verified" in html and "Waiting for Connect signup" not in html
    assert f'id="emby-setup-badge-{invite.id}"' in html
    remote.assert_not_called()


@pytest.mark.parametrize(
    "lease_age,label",
    [
        (None, "Connect setup needs retry"),
        (11, "Connect setup needs retry"),
        (1, "Finishing Connect setup"),
    ],
)
def test_local_ready_with_saved_connect_email_is_resume_not_choice(
    admin_client, session, progress_setup, lease_age, label
):
    invite, attempt, remote = progress_setup
    attempt.state = "local_ready"
    attempt.locked_at = (
        datetime.now(UTC) - timedelta(minutes=lease_age)
        if lease_age is not None
        else None
    )
    session.commit()
    html = admin_client.get(path(invite)).text
    assert label in html
    assert "Choosing sign-in option" not in html
    assert "PRIVATE" not in html
    remote.assert_not_called()


@pytest.mark.parametrize(
    "state,stage",
    [
        ("new", "preflight"),
        ("password", "set_password"),
        ("configuring", "configure_user"),
    ],
)
def test_failed_local_setup_is_attention_not_not_started(
    admin_client, session, progress_setup, state, stage
):
    invite, attempt, remote = progress_setup
    attempt.state = state
    attempt.diagnostic_stage = stage
    attempt.diagnostic_code = "connection"
    session.commit()
    html = admin_client.get(path(invite)).text
    assert "Local setup needs retry" in html
    assert "Review Setup diagnostics" in html
    assert "Last automatic status check" in html
    remote.assert_not_called()


@pytest.mark.parametrize(
    "state,stage,running,label",
    [
        ("new", "preflight", True, "Local setup not started"),
        ("configuring", "configure_user", True, "Applying account settings"),
        ("configuring", "preflight", False, "Applying account settings"),
        ("complete", "configure_user", False, "Connect verified"),
        ("local_complete", "preflight", False, "Local only"),
    ],
)
def test_historical_failure_does_not_override_active_or_later_progress(
    admin_client, session, progress_setup, state, stage, running, label
):
    invite, attempt, remote = progress_setup
    attempt.state = state
    attempt.diagnostic_stage = stage
    attempt.locked_at = datetime.now(UTC) if running else None
    session.commit()
    html = admin_client.get(path(invite)).text
    assert label in html
    assert "Local setup needs retry" not in html
    remote.assert_not_called()
