"""Self-service mutations on the authorized accounts supplied by the portal."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from flask import current_app
from flask_babel import gettext as _
from itsdangerous import BadData, URLSafeTimedSerializer

from app.models import User
from app.services.identity_linking import EXPLICIT_LINK_SOURCES, canonical_remote_id
from app.services.media.service import get_media_client, invalidate_server_caches


class PortalSyncError(ValueError):
    """Safe to show to the signed-in user."""


@dataclass(frozen=True)
class PasswordResult:
    user: User
    success: bool


@dataclass(frozen=True)
class SyncPlan:
    source: User
    target: User
    changes: list[str]
    token: str


def _active(user: User) -> bool:
    expires = user.expires
    if expires and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return (
        user.is_admin is False
        and user.is_disabled is False
        and user.is_ldap_user is False
        and (not expires or expires > datetime.now(UTC))
    )


def password_accounts(accounts: list[User]) -> list[User]:
    """Restrict choices to local accounts bound to a stable media identifier."""
    return [
        u
        for u in accounts
        if u.server
        and u.server.server_type in {"emby", "jellyfin"}
        and _active(u)
        and u.remote_user_id
        and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", u.token or "")
        and canonical_remote_id(u.remote_user_id, u.server.server_type)
        == canonical_remote_id(u.token, u.server.server_type)
    ]


def _linked(users: list[User]) -> bool:
    return (
        bool(users[0].identity_id)
        and all(
            u.identity_id == users[0].identity_id
            and u.identity_link_source in EXPLICIT_LINK_SOURCES
            for u in users
        )
        and len({u.server_id for u in users}) == len(users)
    )


def password_options(accounts: list[User]) -> dict[int, list[User]]:
    """Only offer additional accounts that pass the same binding check as a write."""
    eligible = password_accounts(accounts)
    return {
        user.id: [
            other
            for other in eligible
            if other.id != user.id and _linked([user, other])
        ]
        for user in eligible
    }


def _profile(user: User):
    """Recheck live policy. The media clients' get_user reads cached data."""
    platform = user.server.server_type
    client = get_media_client(platform, user.server)
    client.timeout = (3, 5)
    client.redact_request_logs = True
    response = client.get(f"/Users/{user.token}", allow_redirects=False)
    if response.status_code != 200:
        raise ValueError
    data = response.json()
    policy = data["Policy"]
    if (
        canonical_remote_id(data["Id"], platform)
        != canonical_remote_id(user.remote_user_id, platform)
        or data["Name"] != user.username
        or policy.get("IsAdministrator") is not False
        or policy.get("IsDisabled") is not False
        or data.get("ConnectLinkType") not in (None, "", "LinkedUser")
        or "ldap" in str(policy.get("AuthenticationProviderId")).lower()
        or (user.remote_server_id and data.get("ServerId") != user.remote_server_id)
    ):
        raise ValueError
    return client, policy


def change_password(
    accounts: list[User], selected_ids: list[int], password: str
) -> list[PasswordResult]:
    if not 12 <= len(password) <= 128 or not password.strip() or "\x00" in password:
        raise PortalSyncError(_("Use a password of 12 to 128 characters."))
    users = [u for u in password_accounts(accounts) if u.id in selected_ids]
    if (
        not users
        or len(users) != len(selected_ids)
        or (len(users) > 1 and not _linked(users))
    ):
        raise PortalSyncError(_("Select eligible accounts linked to your profile."))

    results = []
    for user in users:
        try:
            client, policy = _profile(user)
            if policy.get("EnableUserPreferenceAccess") is False:
                raise ValueError
            # Never follow a redirect carrying the password to another origin.
            response = client.post(
                f"/Users/{user.token}/Password",
                json={
                    "NewPw": password,
                    "CurrentPw": "",
                    "CurrentPassword": "",
                    "ResetPassword": False,
                },
                allow_redirects=False,
            )
            success = response.status_code in {200, 204}
        except Exception:
            # Never include the remote error, request or password in a message.
            success = False
        results.append(PasswordResult(user, success))
    return results


def _pair(accounts: list[User]) -> tuple[User, User] | None:
    configured = current_app.config.get("PORTAL_SYNC_PAIRS", "")
    allowed = {pair.strip() for pair in configured.split(",")}
    users = password_accounts(accounts)
    pairs = [
        (source, target)
        for source in users
        if source.server.server_type == "emby"
        for target in users
        if target.server.server_type == "jellyfin"
        and f"{source.server_id}:{target.server_id}" in allowed
        and _linked([source, target])
    ]
    return pairs[0] if len(pairs) == 1 else None


def sync_available(accounts: list[User]) -> bool:
    return _pair(accounts) is not None


def _folder_map(client) -> dict[str, str]:
    folders = client.libraries()
    names = Counter(folders.values())
    # Duplicate names on either side are ambiguous even if only one is shared.
    result = {
        canonical_remote_id(key, "jellyfin"): name
        for key, name in folders.items()
        if isinstance(key, str)
        and key.strip()
        and isinstance(name, str)
        and name.strip()
    }
    if not folders or len(result) != len(folders):
        raise ValueError
    return {key: name for key, name in result.items() if names[name] == 1}


def _library_additions(source_client, target_client, target, source_policy, policy):
    if policy["EnableAllFolders"] is True:
        return {}
    if (
        policy["EnableAllFolders"] is not False
        or type(source_policy["EnableAllFolders"]) is not bool
    ):
        raise ValueError
    source = _folder_map(source_client)
    destination = _folder_map(target_client)
    enabled = {
        canonical_remote_id(lib.external_id, "jellyfin"): lib.name
        for lib in target.server.libraries
        if lib.enabled
    }
    if source_policy["EnableAllFolders"]:
        permitted = set(source.values())
    else:
        permitted = {source.get(key) for key in _folder_ids(source_policy)}
    existing = _folder_ids(policy)
    return {
        key: name
        for key, name in destination.items()
        if key not in existing and enabled.get(key) == name and name in permitted
    }


def _folder_ids(policy):
    ids = policy["EnabledFolders"]
    if not isinstance(ids, list) or not all(
        isinstance(i, str) and i.strip() for i in ids
    ):
        raise ValueError
    return {canonical_remote_id(i, "jellyfin") for i in ids}


def _signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="portal-access-preview")


def _build(accounts: list[User], *, applying: bool = False):
    pair = _pair(accounts)
    if not pair:
        raise PortalSyncError(_("No eligible Emby and Jellyfin pair is available."))
    source, target = pair
    try:
        source_client, source_policy = _profile(source)
        client, policy = _profile(target)
        additions = _library_additions(
            source_client, client, target, source_policy, policy
        )
        updated = policy.copy()
        changes = []
        if additions:
            updated["EnabledFolders"] = [*policy["EnabledFolders"], *sorted(additions)]
            changes.extend(
                _("Add library %(name)s", name=name)
                for name in sorted(additions.values())
            )
        for key, allowed, label in (
            (
                "EnableContentDownloading",
                target.server.allow_downloads,
                _("Allow downloads"),
            ),
            ("EnableLiveTvAccess", target.server.allow_live_tv, _("Allow live TV")),
        ):
            if allowed and source_policy.get(key) is True and policy.get(key) is False:
                updated[key] = True
                changes.append(label)

        # Folder lookups can take seconds. Recheck both policies before a
        # whole-policy write to avoid undoing an intervening admin edit.
        if (
            applying
            and changes
            and (_profile(source)[1] != source_policy or _profile(target)[1] != policy)
        ):
            raise ValueError

        # Only a digest goes to the browser. Include both snapshots and the
        # approved delta so changed grants cannot slip through a previous review.
        bindings = [
            (u.id, u.identity_id, u.server_id, u.server.url, u.token) for u in pair
        ]
        state = [bindings, source_policy, policy, updated, additions]
        digest = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
        plan = SyncPlan(source, target, changes, _signer().dumps(digest))
        return plan, digest, client, updated
    except Exception:
        raise PortalSyncError(
            _("Could not verify access on both servers. Try again later.")
        ) from None


def preview_sync(accounts: list[User]) -> SyncPlan:
    return _build(accounts)[0]


def apply_sync(accounts: list[User], token: str) -> SyncPlan:
    try:
        expected = _signer().loads(token, max_age=300)
    except (BadData, TypeError):
        raise PortalSyncError(
            _("Preview these changes again before applying.")
        ) from None
    plan, actual, client, updated = _build(accounts, applying=True)
    if expected != actual:
        raise PortalSyncError(_("Access changed. Preview the changes again."))
    if plan.changes:
        try:
            response = client.post(
                f"/Users/{plan.target.token}/Policy",
                json=updated,
                allow_redirects=False,
            )
            if response.status_code not in {200, 204}:
                raise ValueError
            invalidate_server_caches(plan.target.server_id)
        except Exception:
            raise PortalSyncError(
                _("Could not confirm the update. Preview access again.")
            ) from None
    return plan
