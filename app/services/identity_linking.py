"""Local person associations, independent of authentication and media credentials."""

import re
from collections.abc import Iterable, Sequence

from app.extensions import db
from app.models import Identity, Invitation, User
from app.services.media.client_base import EMAIL_RE

EXPLICIT_LINK_SOURCES = frozenset({"manual", "invitation"})


class IdentityLinkConflict(ValueError):
    """An account cannot be attached without changing another person's match."""


def _has_valid_email(user: User) -> bool:
    return bool(EMAIL_RE.fullmatch((user.email or "").strip()))


def primary_account(users: Iterable[User]) -> User:
    return min(users, key=lambda u: (not _has_valid_email(u), u.username or "", u.id))


def _ensure_identity(user: User) -> Identity:
    if user.identity is None:
        user.identity = Identity(
            primary_email=user.email if _has_valid_email(user) else None,
            primary_username=user.username,
        )
        db.session.add(user.identity)
        db.session.flush()
    return user.identity


def _compatible_accounts(users: Iterable[User]) -> bool:
    """A person may have at most one account per configured media server."""
    servers = [u.server_id for u in users if u.server_id is not None]
    return len(servers) == len(set(servers))


def merge_reviewed(accounts: Sequence[User], primary: User) -> None:
    """Only for a complete set of accounts explicitly reviewed by an admin."""
    if primary not in accounts or not _compatible_accounts(accounts):
        raise IdentityLinkConflict("Conflicting server accounts.")
    identity = _ensure_identity(primary)
    identity.primary_username = primary.username
    identity.primary_email = primary.email if _has_valid_email(primary) else None
    for user in accounts:
        user.identity = identity
        if user.identity_link_source not in EXPLICIT_LINK_SOURCES:
            user.identity_link_source = "manual"


def link_user_accounts(user_ids: Sequence[int | str]) -> bool:
    """Explicitly merge complete person groups; never split a previous group."""
    try:
        ids = {int(value) for value in user_ids}
    except (ValueError, TypeError):
        return False
    selected = User.query.filter(User.id.in_(ids)).all()
    if not selected or len(selected) != len(ids):
        return False
    accounts = {u.id: u for u in selected}
    for user in selected:
        if user.identity:
            accounts.update((u.id, u) for u in user.identity.accounts)
    if not _compatible_accounts(accounts.values()):
        return False
    primary = primary_account(selected)
    identity = _ensure_identity(primary)
    for user in accounts.values():
        user.identity = identity
        if user.id in ids:
            user.identity_link_source = "manual"
    db.session.commit()
    return True


def invitation_identity(invitation: Invitation) -> Identity | None:
    """The admin-selected source person is authoritative, never its email."""
    if invitation.source_user_id is None:
        return None
    # A source-person invitation must not be reusable by unrelated invitees.
    if invitation.unlimited:
        raise IdentityLinkConflict("A person-specific invitation cannot be unlimited.")
    source = db.session.get(User, invitation.source_user_id)
    if source is None:
        raise IdentityLinkConflict("The source account is no longer available.")
    identity = _ensure_identity(source)
    source.identity_link_source = "invitation"
    return identity


def attach_invitation_user(user: User, invitation: Invitation) -> None:
    """Attach this exact provisioned/imported account; never search by email."""
    identity = invitation_identity(invitation)
    if identity is None:
        if invitation.unlimited:
            return
        peers = User.query.filter(
            User.code == invitation.code, User.id != user.id
        ).all()
        identities = {u.identity_id for u in peers if u.identity_id is not None}
        if len(identities) > 1:
            raise IdentityLinkConflict(
                "This invitation has conflicting person matches."
            )
        identity = (
            db.session.get(Identity, next(iter(identities))) if identities else None
        )
        if identity is None:
            identity = _ensure_identity(user)
    if user.identity_id is not None and user.identity_id != identity.id:
        raise IdentityLinkConflict("This account already belongs to another person.")
    others = [u for u in identity.accounts if u is not user and u.id != user.id]
    if any(u.server_id == user.server_id for u in others if user.server_id is not None):
        raise IdentityLinkConflict("This person already has an account on this server.")
    user.identity = identity
    user.identity_link_source = "invitation"


def canonical_remote_id(value, platform: str) -> str | None:
    """Accept an authoritative API identifier, never infer one from a credential."""
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        return None
    value = str(value).strip()
    if not value or len(value) > 255:
        return None
    if platform == "plex":
        return (
            str(int(value))
            if value.isascii() and value.isdigit() and int(value) > 0
            else None
        )
    if platform in ("emby", "jellyfin"):
        compact = value.replace("-", "")
        if re.fullmatch(r"[a-fA-F0-9]{32}", compact):
            return compact.lower()
    return value


def bind_remote_id(
    user: User,
    remote_id,
    platform: str,
    *,
    server_remote_id=None,
    check_duplicates=True,
) -> None:
    server_id = canonical_remote_id(server_remote_id, "server")
    if user.remote_server_id and server_id and user.remote_server_id != server_id:
        raise IdentityLinkConflict(
            "The media server identifier changed; review this connection."
        )
    value = canonical_remote_id(remote_id, platform)
    if value is None:
        return
    if (
        user.remote_user_id
        and canonical_remote_id(user.remote_user_id, platform) != value
    ):
        raise IdentityLinkConflict(
            "The media account identifier changed; review this account."
        )
    if check_duplicates:
        duplicate = User.query.filter(
            User.server_id == user.server_id, User.remote_user_id == value
        ).first()
        if duplicate is not None and duplicate is not user and duplicate.id != user.id:
            raise IdentityLinkConflict(
                "This media account has more than one local record."
            )
    user.remote_user_id = value
    if server_id:
        user.remote_server_id = server_id
