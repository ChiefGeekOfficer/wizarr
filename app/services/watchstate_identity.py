"""Match exact media accounts without bulk identity provisioning or name guessing."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

from app.services.watchstate_client import WatchStateClient, WatchStateError, _name


@dataclass(frozen=True)
class BackendAccount:
    server_type: str
    server_id: str
    user_id: str
    url: str = field(repr=False)
    token: str = field(repr=False)
    options: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        if (
            self.server_type not in ("plex", "emby")
            or not self.server_id
            or not self.user_id
        ):
            raise WatchStateError(
                "invalid_account", "An exact media-server account is required."
            )

    @property
    def backend_name(self):
        key = f"{self.server_id}:{self.user_id}".encode()
        return f"w_{self.server_type}_{hashlib.sha256(key).hexdigest()[:12]}"

    def payload(self):
        return {
            "name": self.backend_name,
            "type": self.server_type,
            "uuid": self.server_id,
            "user": self.user_id,
            "url": self.url,
            "token": self.token,
            "options": self.options,
            "import": {"enabled": False},
            "export": {"enabled": False},
        }


@dataclass(frozen=True)
class IdentityMatch:
    status: str
    identity: str | None = None
    plex_backend: str | None = None
    emby_backend: str | None = None
    message: str = ""


def _same_server(config, account):
    return (
        isinstance(config, dict)
        and config.get("type") == account.server_type
        and str(config.get("uuid", "")) == account.server_id
    )


def _same_account(config, account):
    return (
        _same_server(config, account) and str(config.get("user", "")) == account.user_id
    )


def _inspect(configs, plex, emby):
    found = []
    for identity, config in configs.items():
        if not isinstance(config, dict) or any(
            not isinstance(value, dict) for value in config.values()
        ):
            raise WatchStateError(
                "invalid_response",
                "WatchState returned an invalid backend configuration.",
            )
        pm = [name for name, value in config.items() if _same_account(value, plex)]
        em = [name for name, value in config.items() if _same_account(value, emby)]
        if not pm and not em:
            continue
        if len(pm) > 1 or len(em) > 1:
            return IdentityMatch(
                "conflict",
                message="The same account appears more than once in a WatchState identity. Review its mapping first.",
            )
        # Sharing either account with another user on its counterpart server is
        # evidence of an existing different pairing, never permission to replace it.
        conflicting = any(
            _same_server(value, account) and not _same_account(value, account)
            for value in config.values()
            for account in (plex, emby)
        )
        if conflicting:
            return IdentityMatch(
                "conflict",
                identity=identity,
                message="An account is already paired with a different user on one of these servers. Review its WatchState mapping.",
            )
        found.append(
            IdentityMatch(
                "matched" if pm and em else "partial",
                identity,
                pm[0] if pm else None,
                em[0] if em else None,
            )
        )
    if len(found) > 1:
        return IdentityMatch(
            "conflict",
            message="These accounts appear in different or duplicate WatchState identities. Review their mappings before continuing.",
        )
    return found[0] if found else IdentityMatch("missing")


def inspect_pair(
    client: WatchStateClient, plex: BackendAccount, emby: BackendAccount
) -> IdentityMatch:
    return _inspect(
        {name: client.identity(name) for name in client.identities()}, plex, emby
    )


def ensure_pair(
    client: WatchStateClient,
    plex: BackendAccount,
    emby: BackendAccount,
    identity_name: str,
) -> IdentityMatch:
    """Resume additive provisioning; never overwrite a saved backend or link.

    New backends start disabled. The caller persists its operation before calling
    this function and serializes concurrent changes for this installation.
    A failed write is reconciled by reading the exact deterministic resource.
    """
    _name(identity_name)
    names = client.identities()
    configs = {name: client.identity(name) for name in names}
    match = _inspect(configs, plex, emby)
    if match.status == "conflict":
        raise WatchStateError("mapping_conflict", match.message)
    if match.status == "matched":
        return match
    identity = match.identity or identity_name
    if identity not in configs:
        try:
            client.create_identity(identity)
        except WatchStateError as exc:
            # A timeout may occur after WatchState persisted the new identity.
            if exc.code != "connection" and exc.status != 409:
                raise
            client.identity(identity)
        configs[identity] = client.identity(identity)
    elif match.status == "missing" and configs[identity]:
        raise WatchStateError(
            "mapping_conflict",
            "The reserved WatchState identity already contains unrelated accounts. Choose a different identity or review its configuration.",
        )

    for account in (plex, emby):
        current = client.identity(identity)
        if any(_same_account(value, account) for value in current.values()):
            continue
        if (
            any(_same_server(value, account) for value in current.values())
            or account.backend_name in current
        ):
            raise WatchStateError(
                "mapping_conflict",
                "The WatchState mapping changed while it was being configured. Refresh and review it.",
            )
        try:
            client.add_backend(identity, account.payload())
        except WatchStateError as exc:
            if exc.code != "connection" and exc.status != 409:
                raise
            if not _same_account(
                client.identity(identity).get(account.backend_name), account
            ):
                raise
        if not _same_account(
            client.identity(identity).get(account.backend_name), account
        ):
            raise WatchStateError(
                "verification",
                "WatchState did not confirm the saved account. Refresh its status before retrying.",
            )
    result = inspect_pair(client, plex, emby)
    if result.status != "matched" or result.identity != identity:
        raise WatchStateError(
            "mapping_conflict", "WatchState's final account mapping needs review."
        )
    return result


def _plex_members(source):
    from app.services.media.plex import _get_plex_account

    if not source.server or source.server.server_type != "plex":
        raise WatchStateError("invalid_account", "Select a Plex source account.")
    try:
        # The standardized get_user_details returns Wizarr's database ID. The
        # authoritative Plex administrator list supplies the real numeric ID.
        return _get_plex_account(source.server.api_key).users()
    except Exception:
        raise WatchStateError(
            "plex_discovery",
            "The Plex account list could not be verified. Check its server connection.",
        ) from None


def list_plex_candidates(source, client=None) -> list[dict]:  # noqa: ARG001
    """Redacted choices only; never forward WatchState's token-bearing response."""
    return [
        {
            "id": str(user.id),
            "name": str(getattr(user, "username", None) or getattr(user, "title", "")),
            "email": str(getattr(user, "email", "") or ""),
            "title": str(getattr(user, "title", "") or ""),
        }
        for user in _plex_members(source)
        if getattr(user, "id", None)
    ]


def matches_plex_profile(user, profile):
    """Match one imported Plex row to its authoritative Plex profile.

    Plex sync stores the title in Wizarr's username field. Both title and login
    name are therefore valid only together with the same nonempty Plex email.
    Callers must reject duplicate candidates; never compare across platforms.
    """
    name = (user.username or "").strip().casefold()
    email = (user.email or "").strip().casefold()
    names = {
        str(profile.get(key) or "").strip().casefold() for key in ("name", "title")
    }
    return bool(
        name
        and email
        and name in names
        and email == str(profile.get("email") or "").strip().casefold()
    )


def _saved_plex_account(client, server_uuid, user_id, url):
    """Reuse an exact, unique existing credential without refreshing or copying it.

    Protected Plex Home users may already have their access/PIN configured in
    WatchState. Re-discovering their token without that PIN would fail needlessly.
    All returned fields stay inside the server-side mapping service.
    """
    matches = []
    for identity in client.identities():
        matches.extend(
            value
            for value in client.identity(identity).values()
            if (
                isinstance(value, dict)
                and value.get("type") == "plex"
                and str(value.get("uuid", "")) == server_uuid
                and str(value.get("user", "")) == user_id
            )
        )
    if len(matches) > 1:
        raise WatchStateError(
            "mapping_conflict",
            "This Plex account appears in multiple WatchState mappings. Review them before continuing.",
        )
    if not matches:
        return None
    saved = matches[0]
    options = saved.get("options")
    if not isinstance(saved.get("token"), str) or not saved["token"].strip():
        return None
    return BackendAccount(
        "plex",
        server_uuid,
        user_id,
        url,
        saved["token"],
        dict(options) if isinstance(options, dict) else {},
    )


def _select_plex_access_row(users):
    """Resolve WatchState's known Home/external duplicate for one numeric ID.

    v1.11.1 GetUsersList deduplicates Home/external rows only when their names
    also agree. Different display names can therefore leave two representations
    of the same ID. Prefer Home regardless of list order or token differences,
    but never use an external token to bypass failed Home authentication.
    """
    if len(users) == 1:
        return users[0]
    if (
        len(users) == 2
        and sum(row.get("type") == "H" for row in users) == 1
        and sum(row.get("type") == "E" for row in users) == 1
        and all(
            row.get("uuid") is None or isinstance(row.get("uuid"), str) for row in users
        )
    ):
        uuids = {row["uuid"] for row in users if row.get("uuid")}
        if len(uuids) <= 1:
            return next(row for row in users if row.get("type") == "H")
    raise WatchStateError(
        "plex_user_ambiguous",
        "WatchState returned conflicting or duplicate records for the selected Plex user. Review its Plex backend users before continuing; no account was chosen.",
    )


def resolve_accounts(
    source, destination, client: WatchStateClient, plex_user_id=None
) -> tuple[BackendAccount, BackendAccount]:
    """Verify the selected local pair and obtain correctly scoped Plex access.

    An admin may supply an exact Plex ID. Automatic linking requires both original
    Plex username or title plus email to agree uniquely with the Wizarr source row.
    """
    if (
        not destination.server
        or destination.server.server_type != "emby"
        or not destination.token
        or destination.token == "None"  # noqa: S105 - legacy missing remote-ID sentinel
    ):
        raise WatchStateError(
            "invalid_account",
            "Select an existing Emby account with its saved server user ID.",
        )
    candidates = list_plex_candidates(source, client)
    if plex_user_id is not None:
        matches = [row for row in candidates if row["id"] == str(plex_user_id)]
    else:
        matches = [row for row in candidates if matches_plex_profile(source, row)]
    if (
        len(matches) != 1
        or not str(matches[0]["id"]).isascii()
        or not str(matches[0]["id"]).isdigit()
        or int(matches[0]["id"]) <= 0
    ):
        raise WatchStateError(
            "choose_plex_user",
            "Select and confirm the exact Plex account; Wizarr could not verify it automatically.",
        )
    remote_id = matches[0]["id"]
    ps = source.server
    es = destination.server
    plex_uuid = client.server_uuid("plex", ps.url, ps.api_key)
    emby_uuid = client.server_uuid("emby", es.url, es.api_key)
    emby_users = client.server_users(
        "emby", es.url, es.api_key, emby_uuid, target_user=destination.token
    )
    if (
        len(
            [
                row
                for row in emby_users
                if str(row.get("id", "")) == str(destination.token)
            ]
        )
        != 1
    ):
        raise WatchStateError(
            "missing_emby_user",
            "The exact Emby account no longer exists on the selected server. Refresh your Users list.",
        )
    existing = _saved_plex_account(client, plex_uuid, remote_id, ps.url)
    if existing:
        return existing, BackendAccount(
            "emby", emby_uuid, str(destination.token), es.url, es.api_key
        )
    plex_users = client.server_users(
        "plex", ps.url, ps.api_key, plex_uuid, target_user=remote_id, tokens=True
    )
    users = [row for row in plex_users if str(row.get("id", "")) == remote_id]
    if not users:
        raise WatchStateError(
            "plex_user_missing",
            "WatchState did not return the selected Plex user. Refresh its Plex backend users and check that this account still has access to the server.",
        )
    row = _select_plex_access_row(users)
    if not isinstance(row.get("token"), str) or not row["token"].strip():
        if row.get("type") == "H" and (
            row.get("protected") is True or row.get("pinRequired") is True
        ):
            raise WatchStateError(
                "plex_home_pin_required",
                "WatchState could not obtain access for this protected Plex Home user. Configure this exact user's access and PIN in WatchState, then retry here. Wizarr does not collect the PIN.",
            )
        raise WatchStateError(
            "plex_token_unavailable",
            "WatchState found the selected Plex user but returned no usable access token. Check this user's server sharing and configure their access in WatchState, then retry here.",
        )
    # Mirror v1.11.1 useBackendSetup: UUID is optional; numeric user ID remains
    # authoritative. Guest controls the external-user flag for both H/E rows.
    options = {
        "ADMIN_TOKEN": ps.api_key,
        "plex_user_uuid": row.get("uuid") if isinstance(row.get("uuid"), str) else "",
    }
    if isinstance(row.get("name"), str):
        options["plex_user_name"] = row["name"]
    if row.get("guest") is True:
        options["plex_external_user"] = True
    return (
        BackendAccount(
            "plex",
            plex_uuid,
            remote_id,
            ps.url,
            row["token"],
            options,
        ),
        BackendAccount("emby", emby_uuid, str(destination.token), es.url, es.api_key),
    )
