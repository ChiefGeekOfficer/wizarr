"""Admin provenance for invitations; never adopts or provisions a media account."""

from datetime import UTC, datetime

from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import (
    EmbyConnectOnboarding,
    Invitation,
    InvitationSourceAction,
    Library,
    MediaServer,
)


def account_ids(user):
    return (
        [account.id for account in user.identity.accounts]
        if user.identity
        else [user.id]
    )


def destinations(user):
    accounts = user.identity.accounts if user.identity else [user]
    occupied = {account.server_id for account in accounts if account.server_id}
    return (
        MediaServer.query.filter(~MediaServer.id.in_(occupied))
        .order_by(MediaServer.name)
        .all()
    )


def status(invitation):
    unfinished = EmbyConnectOnboarding.query.filter(
        EmbyConnectOnboarding.invitation_id == invitation.id,
        EmbyConnectOnboarding.state.notin_(("complete", "local_complete")),
    ).first()
    if unfinished:
        return "Setup in progress"
    if invitation.used:
        return "Accepted"
    expires = invitation.expires
    if expires and expires.replace(tzinfo=UTC) <= datetime.now(UTC):
        return "Expired"
    return "Pending"


def history(user):
    return (
        Invitation.query.filter(Invitation.source_user_id.in_(account_ids(user)))
        .order_by(Invitation.created.desc())
        .all()
    )


def destination_options(user, servers):
    """Snapshot enabled libraries and identify outstanding invites before editing."""
    libraries = {server.id: [] for server in servers}
    for library in (
        Library.query.filter(
            Library.enabled.is_(True), Library.server_id.in_(libraries)
        )
        .order_by(Library.name)
        .all()
    ):
        libraries[library.server_id].append(library)
    pending = {}
    for invite in history(user):
        for server in invite.servers:
            if server.id not in libraries or server.id in pending:
                continue
            state = status(invite)
            if state in ("Pending", "Setup in progress"):
                pending[server.id] = (invite, state)
    blocked = [
        server.id
        for server in servers
        if server.server_type in {"plex", "emby", "jellyfin"}
        and not libraries[server.id]
        and server.id not in pending
    ]
    return libraries, pending, blocked


def prepare(user, target_id):
    """Reuse an outstanding invitation, or release its unique slot atomically.

    The unique key arbitrates concurrent create requests with different form
    tokens. A pending Connect setup retains its slot even after link expiry.
    """
    key = f"{min(account_ids(user))}:{target_id}"
    for invitation in history(user):
        if target_id in {server.id for server in invitation.servers} and status(
            invitation
        ) in ("Pending", "Setup in progress"):
            return invitation, key
    previous = Invitation.query.filter_by(source_invite_key=key).first()
    if previous:
        if previous.source_user_id is not None and status(previous) in (
            "Pending",
            "Setup in progress",
        ):
            return previous, key
        # A conditional update holds the write lock until create_invite commits.
        db.session.query(Invitation).filter_by(
            id=previous.id, source_invite_key=key
        ).update({Invitation.source_invite_key: None}, synchronize_session=False)
    return None, key


def resolve_action(user, key):
    """Return the first outcome even after acceptance, expiry or revocation."""
    action = db.session.get(InvitationSourceAction, key)
    if action is None:
        return None
    if action.source_user_id != user.id:
        raise ValueError("Reopen the invitation from the selected user.")
    invitation = (
        db.session.get(Invitation, action.invitation_id)
        if action.invitation_id
        else None
    )
    if invitation is None:
        raise ValueError(
            "This action referred to a deleted invitation. Reopen the user to create a new invitation."
        )
    return invitation


def record_action(user, key, invitation):
    """Consume a new form token that reused an older pending invitation."""
    existing = resolve_action(user, key)
    if existing is not None:
        return existing
    db.session.add(
        InvitationSourceAction(
            request_key=key, invitation_id=invitation.id, source_user_id=user.id
        )
    )
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = resolve_action(user, key)
        if existing is None:
            raise
        return existing
    return invitation
