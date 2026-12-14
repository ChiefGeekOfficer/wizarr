"""Member enrollment. The invitation is a restricted setup step, never a bearer grant."""

import hashlib
import json
import secrets
from datetime import UTC

from flask import has_request_context
from sqlalchemy.exc import IntegrityError
from werkzeug.exceptions import Forbidden

from app.extensions import db
from app.models import Invitation, Library, MediaServer, Settings, User
from app.native_models import utcnow
from app.services import audit, enrollment_mail, invites, seerr
from app.services import portal_auth as auth
from app.services import user_server_invites as destinations
from app.services.identity_linking import EXPLICIT_LINK_SOURCES

PLATFORMS = ("plex", "emby", "jellyfin")


class EnrollmentError(ValueError):
    """Safe member-facing explanation."""


class Enrollment(db.Model):
    __tablename__ = "enrollment"
    id = db.Column(db.Integer, primary_key=True)
    source_user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"), index=True
    )
    server_id = db.Column(
        db.Integer, db.ForeignKey("media_server.id", ondelete="SET NULL")
    )
    invitation_id = db.Column(
        db.Integer, db.ForeignKey("invitation.id", ondelete="SET NULL"), unique=True
    )
    source = db.relationship(User)
    server = db.relationship(MediaServer)
    invitation = db.relationship(Invitation)
    server_name = db.Column(db.String, nullable=False)
    username = db.Column(db.String, nullable=False)
    email = db.Column(db.String(320), nullable=False)
    binding = db.Column(db.String(64), nullable=False)
    policy_digest = db.Column(db.String(64), nullable=False)
    pending_key = db.Column(db.String(64), unique=True)
    state = db.Column(db.String(16), nullable=False, index=True)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    decided_at = db.Column(db.DateTime)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _scope(server, ids):
    libs = (
        Library.query.filter_by(server_id=server.id, enabled=True)
        .filter(Library.id.in_(ids))
        .order_by(Library.id)
        .all()
    )
    if not ids or len(ids) != len(libs):
        raise EnrollmentError("Select at least one enabled library on this server.")
    return _digest(
        [
            server.server_type,
            server.url,
            server.created_at.replace(tzinfo=None).isoformat(),
            [(lib.id, lib.external_id, lib.name) for lib in libs],
        ]
    )


def _key(server):
    return f"enrollment_{server.id}_private"


def save_policy(
    server,
    *,
    mode,
    libraries,
    allow_downloads=False,
    allow_live_tv=False,
    duration="",
    commit=True,
):
    if server.server_type not in PLATFORMS or mode not in ("hidden", "request", "self"):
        raise EnrollmentError("Choose a supported server and enrollment mode.")
    setting = Settings.query.filter_by(key=_key(server)).first()
    if mode == "hidden":
        if setting:
            db.session.delete(setting)
    else:
        days = str(duration or "").strip()
        if days and not (
            days.isascii()
            and days.isdecimal()
            and len(days) <= 4
            and 1 <= int(days) <= 3650
        ):
            raise EnrollmentError("Enter 1 to 3650 days or leave the duration blank.")
        try:
            ids = sorted({int(i) for i in libraries})
        except (TypeError, ValueError):
            raise EnrollmentError("Choose valid libraries.") from None
        config = {
            "mode": mode,
            "libraries": ids,
            "allow_downloads": bool(allow_downloads),
            "allow_live_tv": bool(allow_live_tv),
            "duration": days,
            "scope": _scope(server, ids),
        }
        setting = setting or Settings(key=_key(server))
        setting.value = json.dumps(config)
        db.session.add(setting)
    if commit:
        db.session.commit()


def policy(server):
    hidden = {
        "mode": "hidden",
        "libraries": [],
        "allow_downloads": False,
        "allow_live_tv": False,
        "duration": "",
    }
    setting = Settings.query.filter_by(key=_key(server)).first()
    if setting and server.server_type in PLATFORMS:
        try:
            config = json.loads(setting.value)
            if config["mode"] in ("self", "request") and config["scope"] == _scope(
                server, config["libraries"]
            ):
                return config
        except (ValueError, KeyError, TypeError):
            pass
    return hidden


def _accounts(email):
    accounts = auth.approved_accounts(email)
    if not accounts:
        return []
    source = accounts[0]
    if (
        source.identity
        and len(source.identity.accounts) > 1
        and any(
            a.identity_link_source not in EXPLICIT_LINK_SOURCES
            for a in source.identity.accounts
        )
    ):
        return []
    return accounts


def _verified(accounts):
    if not accounts:
        return False
    current = _accounts(auth.portal_email(accounts[0]))
    return bool(current) and {a.id for a in accounts} == {a.id for a in current}


def _available(accounts, server):
    if not server or not accounts:
        return False
    source = accounts[0]
    if any(
        u.server_id == server.id
        for u in (source.identity.accounts if source.identity else accounts)
    ):
        return False
    return not User.query.filter(
        User.server_id == server.id,
        db.func.lower(User.email).in_([auth.portal_email(a).lower() for a in accounts]),
    ).first()


def _current(row, accounts):
    return (
        row.server
        and accounts
        and row.source_user_id in {a.id for a in accounts}
        # A reviewed shared login may present the same grants in another order.
        and auth.portal_email(row.source).lower() == row.email.lower()
        and row.binding == auth.account_binding(accounts)
        and row.policy_digest == _digest(policy(row.server))
        and _available(accounts, row.server)
    )


def status(row):
    if row.state in ("pending", "declined"):
        return row.state
    if not row.invitation:
        return "revoked"
    state = destinations.status(row.invitation)
    if state == "Pending":
        return "ready" if _current(row, _accounts(row.email)) else "revoked"
    return {"Accepted": "accepted", "Expired": "expired", "Setup in progress": "setup"}[
        state
    ]


def options(accounts):
    if not _verified(accounts):
        return []
    source = accounts[0]
    rows = (
        Enrollment.query.filter(Enrollment.source_user_id.in_([a.id for a in accounts]))
        .order_by(Enrollment.id.desc())
        .all()
    )
    outstanding = {
        s.id: i.id
        for i in destinations.history(source)
        if destinations.status(i) in ("Pending", "Setup in progress")
        for s in i.servers
    }
    results = []
    for server in destinations.destinations(source):
        config = policy(server)
        if config["mode"] == "hidden" or not _available(accounts, server):
            continue
        row = next((r for r in rows if r.server_id == server.id), None)
        state = status(row) if row else "new"
        if server.id in outstanding and (
            not row
            or row.invitation_id != outstanding[server.id]
            or (
                state == "ready"
                and row.email.lower() != auth.portal_email(source).lower()
            )
        ):
            state = "external"
        results.append(
            {"server": server, "policy": config, "row": row, "status": state}
        )
    return results


def _issue(row):
    config = policy(row.server)
    previous, key = destinations.prepare(row.source, row.server_id)
    if previous:
        raise EnrollmentError(
            "An invitation is already open. Please contact your administrator."
        )
    row.invitation = invites.create_invite(
        {
            "server_ids": [str(row.server_id)],
            "libraries": [str(i) for i in config["libraries"]],
            "library_picker_used": True,
            "_creation_key": secrets.token_hex(16),
            "expires": "week",
            "duration": config["duration"],
            "recipient_email": row.email,
            "allow_downloads": config["allow_downloads"],
            "allow_live_tv": config["allow_live_tv"],
            "emby_account_mode": "local",
        },
        source_user_id=row.source_user_id,
        source_invite_key=key,
        commit=False,
    )


def _save(row, event):
    db.session.flush()
    enrollment_mail.notify(row, event)
    audit.record(
        "Invitations",
        f"Service enrollment {event}",
        [row.source] if row.source else [],
        reference=f"Enrollment #{row.id}",
        actor="Member" if event in ("requested", "self") else "Administrator",
        staged=True,
    )
    db.session.commit()
    return row


def enroll(accounts, server_id, *, expected_mode=None):
    option = next((o for o in options(accounts) if o["server"].id == server_id), None)
    if not option or option["status"] in ("external", "accepted", "setup"):
        raise EnrollmentError(
            "This service is unavailable or already has an invitation."
        )
    # A stale approval form must never silently switch to immediate setup.
    if expected_mode is not None and option["policy"]["mode"] != expected_mode:
        raise EnrollmentError(
            "The enrollment options changed. Review the service and try again."
        )
    if option["status"] in ("pending", "ready"):
        return option["row"]
    source = accounts[0]
    config = option["policy"]
    pending = config["mode"] == "request"
    row = Enrollment(
        source=source,
        server=option["server"],
        server_name=option["server"].name,
        username=source.username,
        email=auth.portal_email(source),
        binding=auth.account_binding(accounts),
        policy_digest=_digest(config),
        state="pending" if pending else "self",
        pending_key=f"{min(destinations.account_ids(source))}:{server_id}"
        if pending
        else None,
    )
    try:
        # Expire only this member's obsolete enrollment in the same transaction
        # that acquires the replacement slot. Never take over an admin invite.
        previous = option["row"]
        if (
            option["status"] == "revoked"
            and previous.invitation
            and destinations.status(previous.invitation) == "Pending"
        ):
            previous.invitation.expires = utcnow()
            previous.invitation.source_invite_key = None
        db.session.add(row)
        db.session.flush()
        if not pending:
            _issue(row)
        return _save(row, "requested" if pending else "self")
    except (IntegrityError, ValueError) as exc:
        db.session.rollback()
        raise EnrollmentError(
            "Enrollment changed. Refresh your Hub and try again."
        ) from exc


def decide(row, approve):
    try:
        if not Enrollment.query.filter_by(id=row.id, state="pending").update(
            {
                "state": "approved" if approve else "declined",
                "decided_at": utcnow(),
                "pending_key": None,
            }
        ):
            raise EnrollmentError("This request has already been handled.")
        db.session.refresh(row)
        if approve:
            if not _current(row, _accounts(row.email)):
                raise EnrollmentError(
                    "The member, destination or policy changed. Decline this request and ask the member to try again."
                )
            _issue(row)
        return _save(row, row.state)
    except EnrollmentError:
        db.session.rollback()
        raise
    except (IntegrityError, ValueError) as exc:
        db.session.rollback()
        raise EnrollmentError(
            "Unable to issue an invitation. Check the member and server settings."
        ) from exc


def ready_invite(accounts, row_id):
    row = db.session.get(Enrollment, row_id)
    if (
        not row
        or not _verified(accounts)
        or not _current(row, accounts)
        or status(row) != "ready"
    ):
        raise EnrollmentError(
            "This invitation is unavailable. Return to the Hub to review your services."
        )
    return row.invitation


def for_invite(invitation):
    if not invitation or not getattr(invitation, "id", None):
        return None
    return Enrollment.query.filter_by(invitation_id=invitation.id).first()


def authorize(invitation, email=None, server_id=None):
    """Require the current approved browser on both the GET and the actual join."""
    row = for_invite(invitation)
    if not row:
        return None
    from app.blueprints.portal import portal_accounts

    message = "Sign in to your Hub again and open this invitation from your account."
    try:
        accounts = portal_accounts(fresh=True) if has_request_context() else []
    except Forbidden:
        raise EnrollmentError(message) from None
    if (
        not accounts
        or row.state not in ("self", "approved")
        or not _current(row, accounts)
        or destinations.status(invitation) != "Pending"
        or invitation.emby_account_mode not in ("local", None)
        or invitation.unlimited
        or invitation.create_ldap_user
        or invitation.plex_home
        or invitation.source_user_id != row.source_user_id
        or [s.id for s in invitation.servers] != [row.server_id]
        or (server_id is not None and server_id != row.server_id)
    ):
        raise EnrollmentError(message)
    config = policy(row.server)
    if (
        sorted(lib.id for lib in invitation.libraries) != config["libraries"]
        or invitation.allow_downloads != config["allow_downloads"]
        or invitation.allow_live_tv != config["allow_live_tv"]
        or invitation.allow_mobile_uploads
        or (invitation.duration or "") != config["duration"]
    ):
        raise EnrollmentError(message)
    if email is not None and email.strip().lower() != row.email.lower():
        raise EnrollmentError("Use the email address you requested this service with.")
    try:
        link = db.session.get(seerr.SeerrLink, seerr.person(accounts))
    except seerr.SeerrError:
        link = None
    if link and link.binding != row.binding:
        link = None
    return row, accounts, auth.shared_accounts(row.source), link


def activate(context, user):
    """Only called for a newly provisioned user inside its creation transaction."""
    if context is None:
        return
    row, accounts, shared, link = context
    db.session.flush()
    if (
        user.server_id != row.server_id
        or user.code != row.invitation.code
        or user.email.lower() != row.email.lower()
        or not user.identity_id
        or user.identity_id != row.source.identity_id
        or auth.approval_blockers(user)
    ):
        raise EnrollmentError("Ask your administrator to review the new account.")
    if row.source.expires and (
        not user.expires
        or user.expires.replace(tzinfo=UTC) > row.source.expires.replace(tzinfo=UTC)
    ):
        user.expires = row.source.expires
    # Creating the source's first identity changes its portal binding.
    grant = db.session.get(auth.PortalGrant, row.source_user_id)
    grant.binding = auth.user_binding(row.source)
    auth.grant_portal([user], True)
    db.session.flush()
    if shared:
        auth.share_sign_in([*shared, user], shared[0])
    if link:
        expanded = [*accounts, user]
        key = seerr.person(expanded)
        if key == link.person or not db.session.get(seerr.SeerrLink, key):
            link.person = key
            link.binding = auth.account_binding(expanded)
    audit.record(
        "Portal", "Service added", [row.source, user], actor="Member", staged=True
    )


def can_approve(row):
    return bool(row.state == "pending" and _current(row, _accounts(row.email)))
