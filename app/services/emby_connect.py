"""Resumable Emby onboarding. Remote mutations are journaled before they start.

Emby has no idempotency key for Users/New. An ambiguous create is deliberately
not retried. Only the ID returned by that operation can ever be linked.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

import requests
from flask import session
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation, User
from app.services.expiry import calculate_user_expiry
from app.services.invites import is_invite_valid, mark_server_used
from app.services.media.client_base import get_http_session
from app.services.media.emby import EmbyClient

LOCK_TIMEOUT = timedelta(minutes=10)


class ConnectAPIError(Exception):
    """A sanitized failure, with no response body, URL, or credentials."""

    def __init__(self, status=None, code="http"):
        self.status = status
        self.code = code
        super().__init__("Emby could not complete this request.")


def connect_request(client, method, path, **kwargs):
    """Keep credentials in headers and forbid even same-host redirects."""
    try:
        response = get_http_session().request(
            method,
            f"{client.url.rstrip('/')}{path}",
            headers=client._headers(),
            timeout=(3, 10),
            allow_redirects=False,
            **kwargs,
        )
        if not 200 <= response.status_code < 300:
            raise ConnectAPIError(response.status_code)
        try:
            return response.json()
        except ValueError:
            raise ConnectAPIError(code="invalid_response") from None
    except ConnectAPIError:
        raise
    except requests.exceptions.SSLError:
        raise ConnectAPIError(code="tls") from None
    except requests.Timeout:
        raise ConnectAPIError(code="timeout") from None
    except requests.ConnectionError:
        raise ConnectAPIError(code="connection") from None
    except Exception:
        raise ConnectAPIError(code="unexpected") from None


def _record_failure(attempt, exc):
    """Persist only allowlisted categories, never exception text or API bodies."""
    stage = getattr(attempt, "_operation_stage", "preflight")
    if stage not in {
        "preflight",
        "create_user",
        "secure_user",
        "set_password",
        "configure_user",
        "enable_user",
        "save_user",
        "link_account",
        "verify_link",
    }:
        stage = "preflight"
    status = None
    if isinstance(exc, ConnectAPIError):
        code, status = exc.code, exc.status
    elif isinstance(exc, requests.exceptions.SSLError):
        code = "tls"
    elif isinstance(exc, requests.Timeout):
        code = "timeout"
    elif isinstance(exc, requests.ConnectionError):
        code = "connection"
    elif isinstance(exc, requests.HTTPError):
        code = "http"
        status = getattr(exc.response, "status_code", None)
    elif isinstance(exc, SQLAlchemyError):
        code = "database"
    elif isinstance(exc, (ValueError, KeyError, TypeError)):
        code = "invalid_response"
    else:
        code = "unexpected"
    if code not in {
        "tls",
        "timeout",
        "connection",
        "http",
        "database",
        "invalid_response",
        "unexpected",
        "account_mismatch",
        "pin_verification",
    }:
        code = "unexpected"
    db.session.rollback()
    attempt.diagnostic_stage = stage
    attempt.diagnostic_code = code
    attempt.diagnostic_http_status = (
        status if type(status) is int and 100 <= status <= 599 else None
    )
    attempt.diagnostic_at = datetime.now(UTC).replace(tzinfo=None)
    db.session.commit()


def browser_owner() -> str:
    nonce = session.get("emby_connect_owner")
    if not nonce:
        nonce = secrets.token_hex(32)
        session["emby_connect_owner"] = nonce
    return hashlib.sha256(nonce.encode()).hexdigest()


def owned_attempt(invitation: Invitation):
    return EmbyConnectOnboarding.query.filter_by(
        invitation_id=invitation.id, owner_hash=browser_owner()
    ).first()


def emby_server(invitation):
    servers = list(invitation.servers) or (
        [invitation.server] if invitation.server else []
    )
    if (
        len(servers) != 1
        or servers[0].server_type != "emby"
        or invitation.create_ldap_user
    ):
        raise ValueError("Use a dedicated invitation for one Emby server without LDAP.")
    return servers[0]


def reserve(invitation, form):
    """Reserve the recipient before any remote call; unique constraints arbitrate races."""
    server = emby_server(invitation)
    owner = browser_owner()
    attempt = EmbyConnectOnboarding(
        invitation_id=invitation.id,
        server_id=server.id,
        slot=owner if invitation.unlimited else "single",
        owner_hash=owner,
        username=form.username.data,
        email=form.email.data,
        connect_email=form.connect_email.data if hasattr(form, "connect_email") else "",
        state="new",
    )
    db.session.add(attempt)
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ValueError(
            "This invitation or username is already being set up. Continue in the original browser or contact the server administrator."
        ) from None
    return attempt


def _save(attempt, state):
    attempt.state = state
    db.session.commit()


def _raw_user(client, attempt):
    data = connect_request(client, "GET", f"/Users/{attempt.external_user_id}")
    if not isinstance(data, dict) or data.get("Id") != attempt.external_user_id:
        raise ConnectAPIError(code="invalid_response")
    return data


def remote_link_state(raw):
    """Classify the same live Emby fields at issuance and at recipient setup."""
    name = raw.get("ConnectUserName")
    kind = raw.get("ConnectLinkType")
    connect_id = raw.get("ConnectUserId")
    policy = raw.get("Policy", {})
    if (
        not isinstance(policy, dict)
        or type(policy.get("IsDisabled", False)) is not bool
        or any(
            value is not None and not isinstance(value, str)
            for value in (name, kind, connect_id)
        )
        or (
            name
            and (not name.strip() or len(name) > 255 or any(ord(c) < 32 for c in name))
        )
    ):
        raise ConnectAPIError(code="invalid_response")
    if policy.get("IsDisabled"):
        return "disabled"
    if not (name or kind or connect_id):
        return "unlinked"
    if not name or kind != "LinkedUser":
        return "review"
    return "linked"


def _has_link(user):
    return any(
        user.get(key) for key in ("ConnectUserName", "ConnectLinkType", "ConnectUserId")
    )


def _finish(invitation, attempt, *, state="complete"):
    user = db.session.get(User, attempt.user_id)
    if (
        not user
        or user.token != attempt.external_user_id
        or user.server_id != attempt.server_id
    ):
        _save(attempt, "support")
        return
    # mark_server_used commits both completion and usage in the same transaction.
    attempt.connect_pin_secret = None
    attempt.connect_pin_created_at = None
    attempt.state = state
    mark_server_used(invitation, attempt.server_id, user)


def _verify(client, invitation, attempt):
    attempt._operation_stage = "verify_link"
    user = _raw_user(client, attempt)
    if not attempt.connect_name or user.get("ConnectUserName") != attempt.connect_name:
        _save(attempt, "support")
        return
    if user.get("ConnectLinkType") != "LinkedUser":
        _save(attempt, "unverified")
        return
    # LinkedUser alone can appear before email confirmation. Only a known,
    # non-pending response for THIS attempt proves the server acknowledged it.
    # /Connect/Pending is an unrelated, untyped guest-invitation list.
    if (
        attempt.link_is_pending is False
        and attempt.link_is_new_user_invitation is False
    ) or attempt.connect_verified_at is not None:
        _finish(invitation, attempt)
    else:
        _save(attempt, "pending" if attempt.link_is_pending is True else "unverified")


def _link(client, invitation, attempt):
    attempt._operation_stage = "verify_link"
    if attempt.connect_pin_secret:
        return _check_pin_proof(client, invitation, attempt)
    user = _raw_user(client, attempt)
    state = remote_link_state(user)
    if state in ("disabled", "review"):
        _save(attempt, "support")
        return None
    if state == "linked":
        # Never POST over any established link, even if its name looks familiar.
        # A lost response needs explicit PIN proof of this exact account.
        if attempt.connect_name:
            _verify(client, invitation, attempt)
        else:
            _save(attempt, "unverified")
        return None
    if attempt.state == "pending":
        # Don't resend confirmation emails while acceptance is still pending.
        return None
    attempt.link_is_pending = None
    attempt.link_is_new_user_invitation = None
    _save(attempt, "linking")
    attempt._operation_stage = "link_account"
    try:
        result = connect_request(
            client,
            "POST",
            f"/Users/{attempt.external_user_id}/Connect/Link",
            params={"ConnectUsername": attempt.connect_email},
        )
    except ConnectAPIError as exc:
        _record_failure(attempt, exc)
        _save(
            attempt,
            "email_unavailable" if exc.status in (400, 404, 409) else "link_error",
        )
        return None
    if not isinstance(result, dict) or any(
        type(result.get(key)) is not bool
        for key in ("IsPending", "IsNewUserInvitation")
    ):
        _record_failure(attempt, ConnectAPIError(code="invalid_response"))
        _save(attempt, "unverified")
        return None
    attempt.link_is_pending = result["IsPending"]
    attempt.link_is_new_user_invitation = result["IsNewUserInvitation"]
    if result["IsNewUserInvitation"]:
        _save(attempt, "signup")
        return None
    # Store only the account name needed for later read-only reconciliation.
    name = result.get("GuestDisplayName")
    attempt.connect_name = name if isinstance(name, str) and name else None
    _save(attempt, "pending" if result["IsPending"] else "unverified")
    attempt._operation_stage = "verify_link"
    user = _raw_user(client, attempt)
    linked_name = user.get("ConnectUserName")
    if linked_name:
        attempt.connect_name = linked_name
        db.session.commit()
    if result["IsPending"]:
        return None
    # Even a non-pending link response needs a read-back of the exact local ID.
    _verify(client, invitation, attempt)
    return None


def _provision(client, invitation, attempt, password):
    attempt._operation_stage = "preflight"
    if attempt.state == "creating":
        # Users/New may have succeeded without returning its ID. Never search
        # by email/name and never issue another create in this journal.
        _save(attempt, "support")
        return False
    if attempt.state == "new":
        existing = User.query.filter(
            User.server_id == attempt.server_id,
            or_(
                db.func.lower(User.username) == attempt.username.lower(),
                User.email == attempt.email,
            ),
        ).first()
        if existing:
            _save(attempt, "support")
            return False
        # Reject an existing remote account as well as an imported Wizarr row.
        # This is only a guard: no user found here is ever adopted or linked.
        remote_users = connect_request(client, "GET", "/Users")
        if not isinstance(remote_users, list) or any(
            not isinstance(user, dict) or not isinstance(user.get("Id"), str)
            for user in remote_users
        ):
            raise ConnectAPIError(code="invalid_response")
        existing_ids = {user["Id"] for user in remote_users}
        if any(
            str(user.get("Name", "")).casefold() == attempt.username.casefold()
            for user in remote_users
        ):
            _save(attempt, "support")
            return False
        attempt._operation_stage = "create_user"
        _save(attempt, "creating")

        def remember_id(user_id):
            if not isinstance(user_id, str) or user_id in existing_ids:
                _save(attempt, "support")
                raise ConnectAPIError(code="invalid_response")
            attempt.external_user_id = user_id
            _save(attempt, "password")
            attempt._operation_stage = "secure_user"
            client.set_policy(
                user_id,
                {
                    "IsDisabled": True,
                    "IsAdministrator": False,
                    "EnableAllFolders": False,
                    "EnabledFolders": [],
                },
            )

            attempt._operation_stage = "set_password"

        client.create_user(attempt.username, password, on_created=remember_id)
        _save(attempt, "configuring")
    elif attempt.state == "password":
        if not password:
            return False
        user = _raw_user(client, attempt)
        if _has_link(user):
            _save(attempt, "support")
            return False
        attempt._operation_stage = "secure_user"
        client.set_policy(
            attempt.external_user_id, {**user.get("Policy", {}), "IsDisabled": True}
        )
        attempt._operation_stage = "set_password"
        client.post(
            f"/Users/{attempt.external_user_id}/Password",
            json={"NewPw": password, "CurrentPw": "", "ResetPassword": False},
        )
        _save(attempt, "configuring")

    if attempt.state == "configuring":
        attempt._operation_stage = "configure_user"
        uid = attempt.external_user_id
        user = _raw_user(client, attempt)
        if _has_link(user):
            _save(attempt, "support")
            return False
        # The same provisioning policy used by normal Emby/Jellyfin invitations.
        client.configure_invited_user(uid, invitation)
        policy = _raw_user(client, attempt).get("Policy", {})
        policy.update(
            {
                "IsDisabled": False,
                "IsAdministrator": False,
                "EnableContentDeletion": False,
                "EnableContentDeletionFromFolders": [],
                "EnableLiveTvManagement": False,
                "EnableRemoteControlOfOtherUsers": False,
                "AllowCameraUpload": bool(
                    invitation.allow_mobile_uploads
                    or client.server_row.allow_mobile_uploads
                ),
            }
        )
        attempt._operation_stage = "enable_user"
        client.set_policy(uid, policy)
        attempt._operation_stage = "save_user"
        # A background sync may have already imported this exact external ID.
        local_user = User.query.filter_by(
            server_id=attempt.server_id, token=uid
        ).first()
        if local_user is None:
            local_user = client._create_user_with_identity_linking(
                {
                    "username": attempt.username,
                    "email": attempt.email,
                    "token": uid,
                    "code": invitation.code,
                    "server_id": attempt.server_id,
                    "expires": calculate_user_expiry(invitation, attempt.server_id),
                }
            )
        else:
            local_user.code = invitation.code
            local_user.email = attempt.email
            local_user.expires = calculate_user_expiry(invitation, attempt.server_id)
        from app.services.identity_linking import attach_invitation_user, bind_remote_id

        attach_invitation_user(local_user, invitation)
        bind_remote_id(local_user, uid, "emby")
        db.session.flush()
        attempt.user_id = local_user.id
        _save(attempt, "local_ready")
        from app.services.ombi_client import schedule_media_user_on_connections

        schedule_media_user_on_connections(uid, attempt.server_id)
    return attempt.state not in ("support", "password", "creating", "new")


def advance(invitation, attempt, *, password="", action="", connect_email=""):
    """One worker per journal. The lease outlives the production request timeout."""
    if attempt.state in ("complete", "local_complete"):
        return None
    if not is_invite_valid(invitation.code)[0]:
        return "This invitation has expired or is unavailable. Ask the administrator to extend it."
    now = datetime.now(UTC).replace(tzinfo=None)
    acquired = db.session.execute(
        db.update(EmbyConnectOnboarding)
        .where(
            EmbyConnectOnboarding.id == attempt.id,
            or_(
                EmbyConnectOnboarding.locked_at.is_(None),
                EmbyConnectOnboarding.locked_at < now - LOCK_TIMEOUT,
            ),
        )
        .values(locked_at=now)
        .returning(EmbyConnectOnboarding.id)
    ).scalar_one_or_none()
    db.session.commit()
    if not acquired:
        return "Setup is already running. If it was interrupted, wait ten minutes and try again."
    try:
        attempt._operation_stage = "preflight"
        db.session.refresh(attempt)
        if attempt.state in ("support", "complete", "local_complete"):
            return None
        # A return event is a durable one-shot, never a generic retry.
        if action == "resume" and (
            invitation.emby_account_mode != "optional"
            or attempt.state != "connect_waiting"
        ):
            return None
        if action == "prepare_signup" and (
            invitation.emby_account_mode != "optional"
            or attempt.state != "connect_details"
        ):
            return None
        server = emby_server(invitation)
        if server.id != attempt.server_id:
            _save(attempt, "support")
            return "This setup needs administrator review. Its saved server does not match the invitation."
        client = EmbyClient(media_server=server)
        client.timeout = (3, 10)
        if invitation.emby_account_mode == "optional":
            # Every decision shares the provisioning lease. A stale tab cannot
            # change a confirmed email or skip over incomplete provisioning.
            if action == "skip":
                if attempt.state not in (
                    "local_ready",
                    "connect_details",
                    "connect_waiting",
                    "signup",
                    "pending",
                    "email_unavailable",
                    "link_error",
                    "unverified",
                ):
                    return "Finish local account setup before continuing."
                _raw_user(client, attempt)  # Exact provisioned ID must still exist.
                _finish(invitation, attempt, state="local_complete")
                return None
            if attempt.state == "local_ready" and not attempt.connect_email:
                if action == "choose":
                    _save(attempt, "connect_details")
                return None
            if attempt.state == "connect_details":
                if (
                    action not in ("link", "finish", "prepare_signup")
                    or not connect_email
                    or attempt.connect_email
                ):
                    return "Confirm your Emby Connect email before linking."
                attempt.connect_email = connect_email
                if action == "prepare_signup":
                    _save(attempt, "connect_waiting")
                    return None
                _save(attempt, "local_ready")
            if attempt.state == "connect_waiting":
                if action not in ("resume", "finish", "link"):
                    return None
                # Consume before any remote request. An interrupted request needs
                # an explicit retry; tab focus/reloads cannot send another link.
                _save(attempt, "local_ready")
        if _provision(client, invitation, attempt, password):
            if invitation.emby_account_mode == "optional" and not attempt.connect_email:
                return None  # Local account saved; wait for the invitee's choice.
            pin_outcome = _link(client, invitation, attempt)
            if pin_outcome == "wrong_account":
                return "This sign-in could not access your invited server account. Accept any Emby server-access confirmation email, then try again with the linked Connect account."
            if pin_outcome in ("pin_expired", "pin_error") and not (
                invitation.emby_account_mode == "optional"
                and action in ("finish", "resume")
            ):
                return "PIN verification could not finish. Choose Verify with Emby Connect to get a new code."
            if (
                invitation.emby_account_mode == "optional"
                and action in ("finish", "resume")
                and attempt.state in ("pending", "unverified")
                and not attempt.connect_pin_secret
                and remote_link_state(_raw_user(client, attempt)) == "linked"
            ):
                from app.services.emby_connect_pin import create_pin

                attempt._operation_stage = "verify_link"
                try:
                    create_pin(attempt, client)
                except Exception:
                    _record_failure(attempt, ConnectAPIError(code="pin_verification"))
                    return "Your link is saved, but verification could not start. Try Finish setup again."
    except Exception as exc:
        _record_failure(attempt, exc)
        if attempt.diagnostic_code in ("connection", "timeout", "tls"):
            return f"Wizarr could not reach Emby. Ask your administrator to check the server connection. Your progress is saved. Setup reference: EC-{attempt.id}"
        return f"Emby could not finish this step. Your progress is saved. Try again or contact the server administrator. Setup reference: EC-{attempt.id}"
    finally:
        db.session.execute(
            db.update(EmbyConnectOnboarding)
            .where(
                EmbyConnectOnboarding.id == attempt.id,
                EmbyConnectOnboarding.locked_at == now,
            )
            .values(locked_at=None)
        )
        db.session.commit()
    return None


CHECK_INTERVAL = 15
CHECKABLE_STATES = frozenset({"pending", "unverified", "signup", "link_error"})


def _check_pin_proof(client, invitation, attempt):
    from app.services.emby_connect_pin import check_pin

    outcome = check_pin(attempt, client)
    if outcome == "verified":
        _finish(invitation, attempt)
        return "complete" if attempt.state == "complete" else "support"
    if outcome == "expired":
        return "pin_expired"
    if outcome == "wrong_account":
        _record_failure(attempt, ConnectAPIError(code="account_mismatch"))
        return "wrong_account"
    if outcome == "error":
        _record_failure(attempt, ConnectAPIError(code="pin_verification"))
        return "error" if attempt.connect_pin_secret else "pin_error"
    return outcome


def start_pin(invitation, attempt):
    """Explicit, serialized PIN initiation; never create or relink a media user."""
    from app.services.emby_connect_pin import create_pin

    if (
        attempt.state not in {"pending", "unverified", "link_error"}
        or not attempt.external_user_id
        or not attempt.user_id
        or not is_invite_valid(invitation.code)[0]
    ):
        return "unavailable"
    now = datetime.now(UTC).replace(tzinfo=None)
    acquired = db.session.execute(
        db.update(EmbyConnectOnboarding)
        .where(
            EmbyConnectOnboarding.id == attempt.id,
            or_(
                EmbyConnectOnboarding.locked_at.is_(None),
                EmbyConnectOnboarding.locked_at < now - LOCK_TIMEOUT,
            ),
        )
        .values(locked_at=now)
        .returning(EmbyConnectOnboarding.id)
    ).scalar_one_or_none()
    db.session.commit()
    if not acquired:
        return "busy"
    try:
        db.session.refresh(attempt)
        if (
            attempt.state not in {"pending", "unverified", "link_error"}
            or not is_invite_valid(invitation.code)[0]
        ):
            return "unavailable"
        attempt._operation_stage = "verify_link"
        server = emby_server(invitation)
        if server.id != attempt.server_id:
            _save(attempt, "support")
            return "unavailable"
        client = EmbyClient(media_server=server)
        create_pin(attempt, client)
        return None
    except Exception as exc:
        _record_failure(attempt, exc)
        return "unavailable"
    finally:
        db.session.execute(
            db.update(EmbyConnectOnboarding)
            .where(
                EmbyConnectOnboarding.id == attempt.id,
                EmbyConnectOnboarding.locked_at == now,
            )
            .values(locked_at=None)
        )
        db.session.commit()


def status_snapshot(attempt, outcome=None, retry_after=CHECK_INTERVAL):
    """Public status contains no email, credentials, or remote account identifiers."""
    if outcome is None:
        if attempt.state in ("complete", "local_complete"):
            outcome = "complete"
        elif attempt.state in ("support", "creating"):
            outcome = "support"
        elif attempt.state == "signup":
            outcome = "retry_required"
        else:
            outcome = "waiting"
    checked = attempt.last_checked_at
    return {
        "state": attempt.state,
        "outcome": outcome,
        "retry_after": retry_after,
        "checked_at": checked.replace(tzinfo=UTC).isoformat() if checked else None,
    }


def check_status(invitation, attempt):
    """Read Emby status only; never provision, link, resend mail, or change policy."""
    if attempt.state in ("complete", "local_complete", "support", "creating"):
        return status_snapshot(attempt)
    if not is_invite_valid(invitation.code)[0]:
        return status_snapshot(attempt, "expired")
    if attempt.state not in CHECKABLE_STATES or not attempt.external_user_id:
        return status_snapshot(attempt, "retry_required")
    now = datetime.now(UTC).replace(tzinfo=None)
    acquired = db.session.execute(
        db.update(EmbyConnectOnboarding)
        .where(
            EmbyConnectOnboarding.id == attempt.id,
            EmbyConnectOnboarding.state.in_(CHECKABLE_STATES),
            or_(
                EmbyConnectOnboarding.locked_at.is_(None),
                EmbyConnectOnboarding.locked_at < now - LOCK_TIMEOUT,
            ),
            or_(
                EmbyConnectOnboarding.last_checked_at.is_(None),
                EmbyConnectOnboarding.last_checked_at
                <= now - timedelta(seconds=CHECK_INTERVAL),
            ),
        )
        .values(locked_at=now, last_checked_at=now)
        .returning(EmbyConnectOnboarding.id)
    ).scalar_one_or_none()
    db.session.commit()
    if not acquired:
        db.session.refresh(attempt)
        if attempt.state not in CHECKABLE_STATES:
            return status_snapshot(attempt)
        return status_snapshot(attempt, "busy")
    outcome = None
    try:
        db.session.refresh(attempt)
        attempt._operation_stage = "verify_link"
        server = emby_server(invitation)
        if server.id != attempt.server_id:
            _save(attempt, "support")
            return status_snapshot(attempt)
        client = EmbyClient(media_server=server)
        client.timeout = (3, 10)
        if attempt.connect_pin_secret:
            outcome = _check_pin_proof(client, invitation, attempt)
            return status_snapshot(
                attempt, outcome, 30 if outcome == "error" else CHECK_INTERVAL
            )
        user = _raw_user(client, attempt)
        if _has_link(user):
            if attempt.connect_name:
                _verify(client, invitation, attempt)
            else:
                # Do not adopt the observed name. Explicit PIN proof can verify
                # this exact local account without replacing an existing link.
                _save(attempt, "unverified")
        elif attempt.state in ("signup", "unverified", "link_error"):
            outcome = "retry_required"
    except Exception as exc:
        _record_failure(attempt, exc)
        outcome = "error"
    finally:
        db.session.execute(
            db.update(EmbyConnectOnboarding)
            .where(
                EmbyConnectOnboarding.id == attempt.id,
                EmbyConnectOnboarding.locked_at == now,
            )
            .values(locked_at=None)
        )
        db.session.commit()
    return status_snapshot(
        attempt, outcome, 30 if outcome == "error" else CHECK_INTERVAL
    )
