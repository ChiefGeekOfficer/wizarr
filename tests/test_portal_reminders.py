from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.models import MediaServer, Settings, User
from app.services import invitation_email
from app.services.portal_auth import PortalReminder, PortalToken, grant_portal
from app.tasks.portal_reminders import send_expiry_reminders
from tests.test_scheduler_jobs import _registered_jobs


@pytest.fixture
def reminders(app, session, monkeypatch):
    monkeypatch.setitem(app.config, "PORTAL_EXPIRY_REMINDERS", True)
    config = {
        "enabled": "true",
        "host": "smtp.example.org",
        "from_email": "portal@example.org",
        "public_url": "https://media.example.org",
    }
    monkeypatch.setattr(invitation_email, "settings", lambda: config)
    deliveries = []

    def record(message, recipient, *_):
        deliveries.append((message.get_content(), recipient))
        return SimpleNamespace(state="sent", stage="accepted")

    monkeypatch.setattr(invitation_email, "_deliver", record)
    return deliveries


def _approved(session, days=3, platform="emby", email="member@example.org"):
    user = User(
        username="member",
        token="remote-user",
        code="private-code",
        email=email,
        server=MediaServer(
            name="Home",
            server_type=platform,
            url="https://server.example.org",
            api_key="private-key",
        ),
        expires=datetime.now(UTC) + timedelta(days=days) if days else None,
    )
    session.add(user)
    session.commit()
    grant_portal([user], True)
    session.commit()
    return user


def test_opt_in_job_timing_and_disabled_behavior(app, session, reminders, monkeypatch):
    _approved(session)
    jobs, now = _registered_jobs(app)
    job = jobs["portal_expiry_reminders"]
    assert job["func"] is send_expiry_reminders
    assert job["next_run_time"] == now + timedelta(minutes=3)
    assert job["hours"] == job["max_instances"] == 1
    monkeypatch.setitem(app.config, "PORTAL_EXPIRY_REMINDERS", False)
    assert "portal_expiry_reminders" not in _registered_jobs(app)[0]
    send_expiry_reminders(app)
    assert not reminders


def test_reminders_once_per_expiry_without_credentials(app, session, reminders):
    user = _approved(session)
    before = PortalToken.query.count()
    send_expiry_reminders(app)
    send_expiry_reminders(app)
    assert len(reminders) == 1
    message, recipient = reminders[0]
    assert recipient == user.email
    assert (
        "Home" in message and user.expires.strftime("%Y-%m-%d at %H:%M UTC") in message
    )
    assert "https://media.example.org/account" in message
    assert "token=" not in message and "private-" not in message
    assert PortalToken.query.count() == before
    assert PortalReminder.query.one().state == "sent"
    assert "Request access" not in message
    session.add(Settings(key="portal_requests_enabled", value="true"))
    user.expires += timedelta(days=1)
    session.commit()
    send_expiry_reminders(app)
    assert len(reminders) == 2
    assert "Contact your administrator" in reminders[-1][0]
    assert "Request access" not in reminders[-1][0]


def test_skip_ambiguous_accounts_and_revoked_or_ineligible_users(
    app, session, reminders
):
    _approved(session)
    _approved(session, platform="jellyfin")
    revoked = _approved(session, email="revoked@example.org")
    grant_portal([revoked], False)
    _approved(session, email="disabled@example.org").is_disabled = True
    _approved(session, email="expired@example.org").expires = datetime.now(
        UTC
    ) - timedelta(days=1)
    _approved(session, days=8, email="future@example.org")
    _approved(session, days=None, email="never@example.org")
    session.commit()
    send_expiry_reminders(app)
    assert not reminders
    assert PortalReminder.query.count() == 0


def test_failed_smtp_not_repeated(app, session, reminders, monkeypatch):
    _approved(session)
    attempts = []

    def fail(*_):
        attempts.append(True)
        return SimpleNamespace(state="unknown", stage="submission")

    monkeypatch.setattr(invitation_email, "_deliver", fail)
    send_expiry_reminders(app)
    send_expiry_reminders(app)
    assert len(attempts) == 1
    assert PortalReminder.query.one().state == "unknown"
