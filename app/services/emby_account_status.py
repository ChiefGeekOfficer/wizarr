"""Live, read-only Connect preflight for an exact existing Emby account.

Link metadata is not proof that the recipient has confirmed email or can sign in.
Previously verified labels require matching saved account-specific evidence too.
No cached UI result authorizes issuance or email; callers recheck before actions.
"""

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from app.extensions import db
from app.models import EmbyConnectOnboarding, EmbyConnectSetup, MediaServer, User
from app.services.emby_connect import ConnectAPIError, connect_request
from app.services.media.emby import EmbyClient


def _result(state, label, detail, **extra):
    return {
        "state": state,
        "label": label,
        "detail": detail,
        "can_setup": state == "unlinked",
        "can_verify": state in {"linked", "pending"},
        "connect_name": None,
        "checked_at": datetime.now(UTC),
        "verified_at": None,
        "diagnostic_code": None,
        "http_status": None,
        **extra,
    }


def _unavailable(code="invalid_response", status=None):
    return _result(
        "unavailable",
        "Unable to check Connect",
        "Refresh status after checking the Emby connection. Setup and email are unavailable until this account can be checked.",
        diagnostic_code=code,
        http_status=status if type(status) is int and 100 <= status <= 599 else None,
    )


def _binding(user):
    """Read current local identity/connection; never find a remote account by name."""
    current = db.session.get(User, user.id, populate_existing=True) if user.id else None
    server = (
        db.session.get(MediaServer, current.server_id, populate_existing=True)
        if current and current.server_id
        else None
    )
    if (
        current is None
        or server is None
        or server.server_type != "emby"
        or not isinstance(current.token, str)
        or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", current.token) is None
    ):
        raise ValueError("Account unavailable")
    return (
        current,
        server,
        (current.id, server.id, current.token, server.url, server.api_key),
    )


def _naive(value):
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def check_user(user):
    """Fetch exact remote ID every time; return only allowlisted admin information."""
    try:
        current, server, before = _binding(user)
        remote_id = current.token
        raw = connect_request(
            EmbyClient(media_server=server),
            "GET",
            "/Users/" + quote(remote_id, safe=""),
        )
        current, server, after = _binding(user)
        if before != after:
            return _unavailable("account_changed")
        if not isinstance(raw, dict) or raw.get("Id") != remote_id:
            return _unavailable()
        name, kind, connect_id = (
            raw.get("ConnectUserName"),
            raw.get("ConnectLinkType"),
            raw.get("ConnectUserId"),
        )
        if any(
            value is not None and not isinstance(value, str)
            for value in (name, kind, connect_id)
        ):
            return _unavailable()
        if name and (
            not name.strip() or len(name) > 255 or any(ord(c) < 32 for c in name)
        ):
            return _unavailable()
        policy = raw.get("Policy")
        if isinstance(policy, dict) and policy.get("IsDisabled") is True:
            return _result(
                "review",
                "Emby account disabled",
                "Review this account in Emby before starting Connect setup.",
            )

        journals = []
        for model in (EmbyConnectSetup, EmbyConnectOnboarding):
            journals.extend(
                model.query.filter_by(server_id=server.id, external_user_id=remote_id)
                .populate_existing()
                .all()
            )
        now = datetime.now(UTC).replace(tzinfo=None)
        if any(
            row.locked_at
            and timedelta(0) <= now - _naive(row.locked_at) < timedelta(minutes=10)
            for row in journals
        ):
            return _result(
                "review",
                "Connect setup in progress",
                "Wait for the current setup operation to finish, then refresh status.",
            )
        if any(
            isinstance(row, EmbyConnectOnboarding)
            and row.state not in {"complete", "local_complete", "support"}
            for row in journals
        ):
            return _result(
                "review",
                "Original invitation still in progress",
                "Finish the original invitation or review its unfinished setup before creating another link. Separate setup paths must not compete for this account.",
            )
        if not (name or kind or connect_id):
            return _result(
                "unlinked",
                "Connect not linked",
                "Emby reports no Connect link for this account. You can send its owner a setup link.",
            )
        if not name or kind != "LinkedUser":
            return _result(
                "review",
                "Connect link needs review",
                "Emby reports existing Connect information that cannot be verified here. Review it in Emby; a new setup link will not be issued.",
            )
        matching = [row for row in journals if row.connect_name == name]
        proven = [
            row
            for row in matching
            if row.state == "complete"
            and (
                row.connect_verified_at is not None
                or (
                    row.link_is_pending is False
                    and row.link_is_new_user_invitation is False
                )
            )
        ]
        pending = [row for row in matching if row.link_is_pending is True]

        def evidence_time(row):
            return max(
                (
                    _naive(value)
                    for value in (
                        row.created_at,
                        row.connect_verified_at,
                        getattr(row, "finished_at", None),
                        row.last_checked_at,
                    )
                    if value
                ),
                default=_naive(datetime.min.replace(tzinfo=UTC)),
            )

        # A later pending attempt supersedes old proof even for the same name.
        if proven and (
            not pending
            or max(map(evidence_time, proven)) > max(map(evidence_time, pending))
        ):
            times = [
                row.connect_verified_at or getattr(row, "finished_at", None)
                for row in proven
            ]
            return _result(
                "verified",
                "Connect verified",
                "Emby still reports the same link previously verified by Wizarr. No setup email is needed.",
                connect_name=name,
                verified_at=max((_naive(t) for t in times if t), default=None),
            )
        if pending:
            return _result(
                "pending",
                "Connect linked — verification pending",
                "The saved link response was pending. The recipient may still need email confirmation or PIN verification; do not start setup again.",
                connect_name=name,
            )
        return _result(
            "linked",
            "Connect linked",
            "An existing Connect link was found. Setup is not needed. Optional access verification can confirm this recipient's access; link metadata alone does not prove email confirmation.",
            connect_name=name,
        )
    except ConnectAPIError as exc:
        return _unavailable(exc.code, exc.status)
    except Exception:
        # No exception text, URLs, keys, account data, or upstream bodies in output/logs.
        return _unavailable("unavailable")
