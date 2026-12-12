"""Connect-only setup for an existing, immutable Emby account binding.

This service deliberately has no invitation/provisioning dependency. Its sole
remote mutation is Connect/Link; account creation, passwords and policy are not
part of this state machine.
"""

import hmac
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from sqlalchemy import or_

from app.extensions import db
from app.models import EmbyConnectSetup, MediaServer, User
from app.services.emby_connect import (
    ConnectAPIError,
    _record_failure,
    browser_owner,
    connect_request,
    remote_link_state,
)
from app.services.emby_connect_pin import check_pin, clear_pin, create_pin
from app.services.invitation_email import email_address
from app.services.media.emby import EmbyClient

CHECK_INTERVAL = 15
LOCK_TIMEOUT = timedelta(minutes=10)
CHECKABLE = frozenset({"pending", "unverified", "signup", "link_error", "linking"})
STATES = CHECKABLE | {
    "connect_details",
    "connect_waiting",
    "email_unavailable",
    "ready",
    "verify_ready",
}


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _naive(value):
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def safe_target(setup):
    """Return the exact saved local account/server; never search by name/email."""
    user = (
        db.session.get(User, setup.user_id, populate_existing=True)
        if setup.user_id
        else None
    )
    server = (
        db.session.get(MediaServer, setup.server_id, populate_existing=True)
        if setup.server_id
        else None
    )
    if (
        user is None
        or server is None
        or server.server_type != "emby"
        or user.server_id != server.id
        or not setup.external_user_id
        or user.token != setup.external_user_id
    ):
        raise ValueError(
            "This account setup is unavailable. Contact your administrator."
        )
    return user, server


def available(setup):
    if setup.revoked_at or not setup.expires_at or _naive(setup.expires_at) <= _now():
        return False
    try:
        safe_target(setup)
    except ValueError:
        return False
    return True


def owned(setup):
    return bool(setup.owner_hash) and hmac.compare_digest(
        setup.owner_hash, browser_owner()
    )


def claim_owner(setup):
    """Only call after a valid CSRF-protected recipient POST, never from GET."""
    if not available(setup):
        return False
    if setup.owner_hash:
        return owned(setup)
    owner = browser_owner()
    changed = db.session.execute(
        db.update(EmbyConnectSetup)
        .where(
            EmbyConnectSetup.id == setup.id,
            EmbyConnectSetup.owner_hash.is_(None),
            EmbyConnectSetup.revoked_at.is_(None),
            EmbyConnectSetup.expires_at > _now(),
        )
        .values(owner_hash=owner)
    ).rowcount
    db.session.commit()
    db.session.refresh(setup)
    return bool(changed) or owned(setup)


def _save(setup, state):
    setup.state = state
    db.session.commit()


class _ReviewRequired(Exception):
    """The live account is no longer eligible for self-service setup."""


def _raw_user(client, setup):
    db.session.refresh(setup)
    if not available(setup) or not owned(setup):
        raise ConnectAPIError(code="invalid_response")
    safe_target(setup)
    value = connect_request(
        client, "GET", "/Users/" + quote(setup.external_user_id, safe="")
    )
    if not isinstance(value, dict) or value.get("Id") != setup.external_user_id:
        raise ConnectAPIError(code="invalid_response")
    if remote_link_state(value) in ("disabled", "review") or (
        setup.connect_name and value.get("ConnectUserName") != setup.connect_name
    ):
        clear_pin(setup)
        _save(setup, "support")
        raise _ReviewRequired
    return value


def _complete(setup):
    # Revalidate after remote calls too: deletion/replacement never adopts a user.
    db.session.refresh(setup)
    if not available(setup) or not owned(setup):
        return False
    setup.state = "complete"
    setup.finished_at = _now()
    clear_pin(setup)
    db.session.commit()
    return True


def _verify_readback(client, setup):
    user = _raw_user(client, setup)
    if not setup.connect_name or user.get("ConnectUserName") != setup.connect_name:
        _save(setup, "support")
        return False
    if user.get("ConnectLinkType") != "LinkedUser":
        _save(setup, "unverified")
        return False
    if setup.connect_verified_at is not None or (
        setup.link_is_pending is False and setup.link_is_new_user_invitation is False
    ):
        return _complete(setup)
    return False


def _acquire(setup, *, poll=False):
    if not available(setup) or not owned(setup):
        return None
    now = _now()
    conditions = [
        EmbyConnectSetup.id == setup.id,
        EmbyConnectSetup.owner_hash == browser_owner(),
        EmbyConnectSetup.revoked_at.is_(None),
        EmbyConnectSetup.expires_at > now,
        or_(
            EmbyConnectSetup.locked_at.is_(None),
            EmbyConnectSetup.locked_at < now - LOCK_TIMEOUT,
        ),
    ]
    values = {"locked_at": now}
    if poll:
        conditions.extend(
            [
                EmbyConnectSetup.state.in_(CHECKABLE),
                or_(
                    EmbyConnectSetup.last_checked_at.is_(None),
                    EmbyConnectSetup.last_checked_at
                    <= now - timedelta(seconds=CHECK_INTERVAL),
                ),
            ]
        )
        values["last_checked_at"] = now
    acquired = db.session.execute(
        db.update(EmbyConnectSetup)
        .where(*conditions)
        .values(**values)
        .returning(EmbyConnectSetup.id)
    ).scalar_one_or_none()
    db.session.commit()
    db.session.refresh(setup)
    return now if acquired else None


def _release(setup, lease):
    db.session.execute(
        db.update(EmbyConnectSetup)
        .where(EmbyConnectSetup.id == setup.id, EmbyConnectSetup.locked_at == lease)
        .values(locked_at=None)
    )
    db.session.commit()


def _pin_check(setup, client):
    outcome = check_pin(setup, client)
    if outcome == "verified":
        return "complete" if _verify_readback(client, setup) else "support"
    if outcome == "expired":
        return "pin_expired"
    if outcome == "wrong_account":
        _record_failure(setup, ConnectAPIError(code="account_mismatch"))
    elif outcome == "error":
        _record_failure(setup, ConnectAPIError(code="pin_verification"))
        return "error" if setup.connect_pin_secret else "pin_error"
    return outcome


def _start_pin_for_link(setup, client, user=None):
    db.session.refresh(setup)
    if not available(setup) or not owned(setup):
        return False
    user = user if user is not None else _raw_user(client, setup)
    if not user.get("ConnectUserName"):
        return False
    # A read-back is a checkpoint, not proof of account ownership or confirmation.
    name = user.get("ConnectUserName")
    if setup.connect_name and name != setup.connect_name:
        _save(setup, "support")
        return False
    if not setup.connect_name and isinstance(name, str) and name:
        setup.connect_name = name
        db.session.commit()
    # create_pin reuses a valid challenge and replaces expired ciphertext.
    create_pin(setup, client)
    return True


def process(setup, action, email=""):
    """Advance only Connect setup. Resume consumes its saved intent once."""
    if not owned(setup) or not available(setup):
        return "This setup link is unavailable. Contact your administrator."
    if setup.state == "complete":
        return None
    if action not in ("prepare_signup", "finish", "resume"):
        return "Choose a setup action."
    lease = _acquire(setup)
    if lease is None:
        return "Setup is already running. Please try again shortly."
    try:
        if not available(setup) or not owned(setup):
            return "This setup link is unavailable. Contact your administrator."
        if setup.state not in STATES:
            return None
        if action == "resume" and setup.state != "connect_waiting":
            return None
        if action == "prepare_signup" and setup.state != "connect_details":
            return None
        if setup.state == "connect_details":
            try:
                confirmed_email = email_address(email)
            except ValueError:
                return "Enter a valid Emby Connect email."
            if not confirmed_email or len(confirmed_email) > 320:
                return "Enter a valid Emby Connect email."
            setup.connect_email = confirmed_email
            _save(setup, "connect_waiting" if action == "prepare_signup" else "ready")
            if action == "prepare_signup":
                return None
        elif setup.state == "connect_waiting":
            _save(setup, "ready")  # Consume automatic return before any HTTP.
        setup._operation_stage = "verify_link"
        _user, server = safe_target(setup)
        client = EmbyClient(media_server=server)
        client.timeout = (3, 10)
        raw = _raw_user(client, setup)
        if setup.connect_pin_secret:
            result = _pin_check(setup, client)
            if result == "wrong_account":
                return "Connect access to this server account could not be verified. Check that you used the linked Connect account and completed any email confirmation."
            if result in ("complete", "waiting", "support"):
                return None
            if setup.connect_pin_secret:
                return "Verification could not finish. Please try again."
        if raw.get("ConnectUserName"):
            # Existing/out-of-band links are verification-only. Never overwrite.
            if setup.connect_name and _verify_readback(client, setup):
                return None
            _save(setup, "pending" if setup.link_is_pending is True else "unverified")
            _start_pin_for_link(setup, client, raw)
            return None
        if setup.connect_name or setup.state in ("pending", "linking"):
            _save(setup, "support")
            return "The saved account link needs administrator review."
        setup.link_is_pending = None
        setup.link_is_new_user_invitation = None
        _save(setup, "linking")
        setup._operation_stage = "link_account"
        if not available(setup) or not owned(setup):
            return "This setup link is unavailable. Contact your administrator."
        try:
            result = connect_request(
                client,
                "POST",
                "/Users/" + quote(setup.external_user_id, safe="") + "/Connect/Link",
                params={"ConnectUsername": setup.connect_email},
            )
        except ConnectAPIError as exc:
            _record_failure(setup, exc)
            _save(
                setup,
                "email_unavailable" if exc.status in (400, 404, 409) else "link_error",
            )
            return "Emby could not link this email. Check your Connect account and try again."
        if not isinstance(result, dict) or any(
            type(result.get(key)) is not bool
            for key in ("IsPending", "IsNewUserInvitation")
        ):
            _record_failure(setup, ConnectAPIError(code="invalid_response"))
            _save(setup, "unverified")
            return "The link response could not be verified. Try Finish setup again."
        setup.link_is_pending = result["IsPending"]
        setup.link_is_new_user_invitation = result["IsNewUserInvitation"]
        if result["IsNewUserInvitation"]:
            _save(setup, "signup")
            return None
        _save(setup, "pending" if result["IsPending"] else "unverified")
        setup._operation_stage = "verify_link"
        raw = _raw_user(client, setup)
        name = raw.get("ConnectUserName")
        if isinstance(name, str) and name:
            setup.connect_name = name
            db.session.commit()
        if not result["IsPending"] and _verify_readback(client, setup):
            return None
        _start_pin_for_link(setup, client, raw)
    except _ReviewRequired:
        return "The saved account link needs administrator review."
    except Exception as exc:
        _record_failure(setup, exc)
        return "Emby could not finish this step. Your progress is saved. Try again or contact your administrator."
    finally:
        _release(setup, lease)
    return None


def snapshot(setup, outcome=None, retry_after=CHECK_INTERVAL):
    if outcome is None:
        outcome = (
            "complete"
            if setup.state == "complete"
            else "support"
            if setup.state == "support"
            else "retry_required"
            if setup.state
            in (
                "signup",
                "link_error",
                "email_unavailable",
                "ready",
                "verify_ready",
                "linking",
            )
            else "waiting"
        )
    checked = setup.last_checked_at
    return {
        "state": setup.state,
        "outcome": outcome,
        "retry_after": retry_after,
        "checked_at": _naive(checked).replace(tzinfo=UTC).isoformat()
        if checked
        else None,
    }


def check_status(setup):
    if not available(setup) or not owned(setup):
        return snapshot(setup, "expired")
    if setup.state not in CHECKABLE:
        return snapshot(setup)
    lease = _acquire(setup, poll=True)
    if lease is None:
        return snapshot(setup, "busy")
    try:
        if not available(setup) or not owned(setup):
            return snapshot(setup, "expired")
        setup._operation_stage = "verify_link"
        _user, server = safe_target(setup)
        client = EmbyClient(media_server=server)
        raw = _raw_user(client, setup)
        if setup.connect_pin_secret:
            return snapshot(setup, _pin_check(setup, client))
        if raw.get("ConnectUserName"):
            if setup.connect_name:
                _verify_readback(client, setup)
            else:
                _save(setup, "unverified")
        elif setup.state in ("signup", "link_error", "unverified"):
            return snapshot(setup, "retry_required")
        return snapshot(setup)
    except _ReviewRequired:
        return snapshot(setup, "support")
    except Exception as exc:
        _record_failure(setup, exc)
        return snapshot(setup, "error", 30)
    finally:
        _release(setup, lease)


def start_pin(setup):
    if (
        not owned(setup)
        or not available(setup)
        or setup.state not in {"pending", "unverified", "link_error"}
    ):
        return "unavailable"
    lease = _acquire(setup)
    if lease is None:
        return "busy"
    try:
        if not available(setup) or not owned(setup):
            return "unavailable"
        setup._operation_stage = "verify_link"
        _user, server = safe_target(setup)
        return (
            None
            if _start_pin_for_link(setup, EmbyClient(media_server=server))
            else "unavailable"
        )
    except _ReviewRequired:
        return "unavailable"
    except Exception as exc:
        _record_failure(setup, exc)
        return "unavailable"
    finally:
        _release(setup, lease)
