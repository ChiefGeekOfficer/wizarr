"""Resumable Emby onboarding. Remote mutations are journaled before they start.

Emby has no idempotency key for Users/New. An ambiguous create is deliberately
not retried. Only the ID returned by that operation can ever be linked.
"""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta

from flask import session
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation, User
from app.services.expiry import calculate_user_expiry
from app.services.invites import is_invite_valid, mark_server_used
from app.services.media.client_base import get_http_session
from app.services.media.emby import EmbyClient

LOCK_TIMEOUT = timedelta(minutes=10)


class ConnectAPIError(Exception):
    """A sanitized failure, with no response body, URL, or credentials."""

    def __init__(self, status=None):
        self.status = status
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
        return response.json()
    except ConnectAPIError:
        raise
    except Exception:
        raise ConnectAPIError() from None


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
        raise ConnectAPIError()
    return data


def _has_link(user):
    return bool(user.get("ConnectUserName") or user.get("ConnectLinkType"))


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
    attempt.state = state
    mark_server_used(invitation, attempt.server_id, user)


def _verify(client, invitation, attempt):
    user = _raw_user(client, attempt)
    if not attempt.connect_name or user.get("ConnectUserName") != attempt.connect_name:
        _save(attempt, "support")
        return
    if user.get("ConnectLinkType") != "LinkedUser":
        _save(attempt, "unverified")
        return
    # Emby's public schema does not specify the shape of pending entries.
    # Only the unambiguous empty list is accepted; never guess entry IDs.
    pending = connect_request(client, "GET", "/Connect/Pending")
    if pending == []:
        _finish(invitation, attempt)
    else:
        _save(attempt, "pending")


def _link(client, invitation, attempt):
    user = _raw_user(client, attempt)
    if _has_link(user):
        # Never POST over any established link, even if its name looks familiar.
        # A lost response has no trustworthy email->Connect-name mapping.
        if attempt.connect_name:
            _verify(client, invitation, attempt)
        else:
            _save(attempt, "support")
        return
    if attempt.state == "pending":
        # Don't resend confirmation emails while acceptance is still pending.
        return
    _save(attempt, "linking")
    try:
        result = connect_request(
            client,
            "POST",
            f"/Users/{attempt.external_user_id}/Connect/Link",
            params={"ConnectUsername": attempt.connect_email},
        )
    except ConnectAPIError as exc:
        _save(
            attempt,
            "email_unavailable" if exc.status in (400, 404, 409) else "link_error",
        )
        return
    if not isinstance(result, dict) or any(
        type(result.get(key)) is not bool
        for key in ("IsPending", "IsNewUserInvitation")
    ):
        _save(attempt, "unverified")
        return
    if result["IsNewUserInvitation"]:
        _save(attempt, "signup")
        return
    # Store only the account name needed for later read-only reconciliation.
    name = result.get("GuestDisplayName")
    attempt.connect_name = name if isinstance(name, str) and name else None
    _save(attempt, "pending" if result["IsPending"] else "unverified")
    user = _raw_user(client, attempt)
    linked_name = user.get("ConnectUserName")
    if linked_name:
        attempt.connect_name = linked_name
        db.session.commit()
    if result["IsPending"]:
        return
    # Even a non-pending link response needs a read-back of the exact local ID.
    _verify(client, invitation, attempt)


def _provision(client, invitation, attempt, password):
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
            raise ConnectAPIError()
        existing_ids = {user["Id"] for user in remote_users}
        if any(
            str(user.get("Name", "")).casefold() == attempt.username.casefold()
            for user in remote_users
        ):
            _save(attempt, "support")
            return False
        _save(attempt, "creating")

        def remember_id(user_id):
            if not isinstance(user_id, str) or user_id in existing_ids:
                _save(attempt, "support")
                raise ConnectAPIError()
            attempt.external_user_id = user_id
            _save(attempt, "password")
            client.set_policy(
                user_id,
                {
                    "IsDisabled": True,
                    "IsAdministrator": False,
                    "EnableAllFolders": False,
                    "EnabledFolders": [],
                },
            )

        client.create_user(attempt.username, password, on_created=remember_id)
        _save(attempt, "configuring")
    elif attempt.state == "password":
        if not password:
            return False
        user = _raw_user(client, attempt)
        if _has_link(user):
            _save(attempt, "support")
            return False
        client.set_policy(
            attempt.external_user_id, {**user.get("Policy", {}), "IsDisabled": True}
        )
        client.post(
            f"/Users/{attempt.external_user_id}/Password",
            json={"NewPw": password, "CurrentPw": "", "ResetPassword": False},
        )
        _save(attempt, "configuring")

    if attempt.state == "configuring":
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
        client.set_policy(uid, policy)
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
        db.session.flush()
        attempt.user_id = local_user.id
        _save(attempt, "local_ready")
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
        db.session.refresh(attempt)
        if attempt.state in ("support", "complete", "local_complete"):
            return None
        client = EmbyClient(media_server=emby_server(invitation))
        client.timeout = (3, 10)
        if invitation.emby_account_mode == "optional":
            # Every decision shares the provisioning lease. A stale tab cannot
            # change a confirmed email or skip over incomplete provisioning.
            if action == "skip":
                if attempt.state not in (
                    "local_ready",
                    "connect_details",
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
                if action != "link" or not connect_email or attempt.connect_email:
                    return "Confirm your Emby Connect email before linking."
                attempt.connect_email = connect_email
                _save(attempt, "local_ready")
        if _provision(client, invitation, attempt, password):
            if invitation.emby_account_mode == "optional" and not attempt.connect_email:
                return None  # Local account saved; wait for the invitee's choice.
            _link(client, invitation, attempt)
    except Exception:
        # No repr/traceback: remote exceptions may carry credentials or bodies.
        db.session.rollback()
        return "Emby could not finish this step. Your progress is saved. Try again or contact the server administrator."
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
