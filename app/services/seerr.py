"""Central Seerr integration. Never share the owner's API client with members."""

import base64
import hashlib
import json
import re
import secrets
from urllib.parse import urlsplit

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import current_app
from sqlalchemy.exc import IntegrityError

from app.extensions import db
from app.models import Settings
from app.services import audit, hub, outbound
from app.services import portal_auth as auth
from app.services.identity_linking import EXPLICIT_LINK_SOURCES

_KEY = "member_seerr_private"
# Seerr 3.x Permission flags. Use the same list for checks and admin feedback.
_MANAGEMENT = {
    2: "Admin",
    4: "Manage Settings",
    8: "Manage Users",
    16: "Manage Requests",
    1048576: "Manage Issues",
    268435456: "Manage Blocklist",
}


class SeerrLink(db.Model):
    __tablename__ = "seerr_link"
    person = db.Column(db.String(48), primary_key=True)
    binding = db.Column(db.String(64), nullable=False)
    remote_id = db.Column(db.Integer, nullable=False, unique=True)
    fingerprint = db.Column(db.String(64), nullable=False)
    email = db.Column(db.String(320), nullable=False)
    playback_platform = db.Column(db.String(16))


class SeerrError(Exception):
    """Safe to display. Do not propagate upstream response bodies or secrets."""


class ReviewPending(SeerrError):
    def __init__(self):
        super().__init__(
            "An administrator needs to link your existing Seerr account. Your request is in the admin inbox. Return here after approval to see your request history."
        )


class Unlinked(SeerrError):
    """No link exists yet. Creation still requires a deliberate POST."""


def _cipher():
    secret = current_app.config["SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode()
    key = hashlib.sha256(b"wizarr-member-seerr-v1\0" + secret).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def config():
    row = Settings.query.filter_by(key=_KEY).first()
    try:
        data = json.loads(row.value) if row else {}
    except (ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def enabled():
    return config().get("enabled") is True


def auto_provision():
    return enabled() and config().get("auto") is True


def _call(cfg, path, *, uid=None, params=None, data=None, expect_empty=False):
    if not cfg.get("url") or not cfg.get("secret"):
        raise SeerrError("Connect Seerr first.")
    try:
        key = _cipher().decrypt(cfg["secret"].encode()).decode()
    except InvalidToken:
        raise SeerrError("Save a new Seerr API key.") from None
    headers = {"X-Api-Key": key, "Accept": "application/json"}
    if uid is not None:
        if type(uid) is not int or uid <= 1:
            raise SeerrError("Choose a regular Seerr member.")
        headers["X-API-User"] = str(uid)
    try:
        response = outbound.request(
            "GET" if data is None else "POST",
            cfg["url"] + "/api/v1" + path,
            params=params,
            json=data,
            headers=headers,
            timeout=(4, 12),
            allow_redirects=False,
        )
        if response.status_code in {401, 403}:
            raise SeerrError(
                "Seerr denied access. Check the connection and account permissions."
            )
        if response.status_code == 409:
            raise SeerrError("Already exists in Seerr. Refresh before trying again.")
        if response.status_code == 429:
            raise SeerrError("Seerr reached a limit. Please try again later.")
        if not 200 <= response.status_code < 300:
            raise SeerrError(
                f"Seerr returned HTTP {response.status_code}. Check the status before retrying."
            )
        if expect_empty:
            if response.status_code != 204:
                raise SeerrError("Seerr did not confirm the password update.")
            return {}
        result = response.json()
    except (requests.RequestException, ValueError):
        raise SeerrError(
            "Could not confirm the Seerr response. Check the status before retrying."
        ) from None
    if not isinstance(result, dict):
        raise SeerrError("Unexpected response from Seerr.")
    return result


def management_permissions(value):
    if type(value) is not int or value < 0:
        return None
    return [name for flag, name in _MANAGEMENT.items() if value & flag]


def safe_permissions(value):
    return management_permissions(value) == []


class UnsafeDefaults(SeerrError):
    def __init__(self, value):
        super().__init__(
            "New account creation is unavailable. Ask your administrator to review Seerr’s default permissions."
        )
        self.value = value


def check(cfg):
    if _call(cfg, "/auth/me").get("id") != 1:
        raise SeerrError("Use the main Seerr instance API key.")
    main = _call(cfg, "/settings/main")
    if cfg.get("auto") and not safe_permissions(main.get("defaultPermissions")):
        raise UnsafeDefaults(main.get("defaultPermissions"))
    return main


def save(url, key, *, active, auto, public_url="", passwords=False):
    old = config()
    url = url.strip().rstrip("/")
    public_url = public_url.strip()
    if public_url and (
        not hub.public_url(public_url)
        or urlsplit(public_url).path.rstrip("/").endswith("/api/v1")
    ):
        raise SeerrError(
            "Use a public HTTPS browser URL without credentials, query strings or fragments."
        )
    if not active and not key and (not url or url == old.get("url")):
        values = {**old, "enabled": False, "auto": False}
    else:
        if (
            outbound.url_error(url)
            or any(c in url for c in "?#@")
            or len(url) > 2048
            or urlsplit(url).path.endswith("/api/v1")
            or any(c.isspace() for c in url)
        ):
            raise SeerrError(
                "Enter the Seerr base URL without credentials, API endpoint or query strings."
            )
        if old.get("url") != url:
            if not key:
                raise SeerrError(
                    "Enter a new API key when changing the server address."
                )
            if SeerrLink.query.first():
                raise SeerrError(
                    "Disconnect existing member links before changing Seerr servers."
                )
        if key and (not key.isascii() or not key.isprintable() or len(key) > 1024):
            raise SeerrError("Invalid API key.")
        values = {
            "url": url,
            "secret": _cipher().encrypt(key.encode()).decode()
            if key
            else old.get("secret"),
            "enabled": active,
            "auto": auto,
        }
        check(values)
    values.update(public_url=public_url, passwords=passwords)
    row = Settings.query.filter_by(key=_KEY).first() or Settings(key=_KEY)
    row.value = json.dumps(values)
    db.session.add(row)
    audit.record("Administration", "Seerr settings updated", staged=True)
    db.session.commit()


def person(accounts):
    """Do not join separate sign-ins based on a legacy match or username."""
    if not accounts:
        raise SeerrError("Sign in again to view your requests.")
    user = accounts[0]
    approved = auth.approved_accounts(auth.portal_email(user))
    ids = {a.id for a in accounts}
    if not ids or ids != {a.id for a in approved}:
        raise SeerrError("Your account changed. Sign in again.")
    if user.identity_id and user.identity_link_source in EXPLICIT_LINK_SOURCES:
        if any(
            a.id not in ids and auth.portal_granted(a) and auth.portal_eligible(a)
            for a in user.identity.accounts
        ):
            raise SeerrError(
                "Ask your administrator to review shared sign-in before linking requests."
            )
        return f"person-{user.identity_id}"
    return f"user-{user.id}"


def _fingerprint(profile, cfg):
    uid = profile.get("id")
    if (
        type(uid) is not int
        or uid <= 1
        or not safe_permissions(profile.get("permissions"))
        or not isinstance(profile.get("email"), str)
        or not profile["email"].strip()
        or not isinstance(profile.get("createdAt"), str)
        or not profile["createdAt"]
    ):
        raise SeerrError(
            "Choose a regular Seerr member without management permissions."
        )
    return hashlib.sha256(
        json.dumps(
            [cfg["url"], uid, profile["email"].lower(), profile["createdAt"]]
        ).encode()
    ).hexdigest()


def _verify(cfg, uid, fingerprint):
    profile = _call(cfg, "/auth/me", uid=uid)
    if profile.get("id") != uid or _fingerprint(profile, cfg) != fingerprint:
        raise SeerrError(
            "Seerr account changed. Ask your administrator to review the link."
        )
    return profile


def candidates(query):
    response = _call(config(), "/user", params={"q": query, "take": 25, "skip": 0})
    rows = response.get("results")
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise SeerrError("Could not read the Seerr user list.")
    return rows


def review(accounts, query):
    cfg = config()
    key = person(accounts)
    binding = auth.account_binding(accounts)
    results = []
    for row in candidates(query):
        try:
            stamp = _fingerprint(row, cfg)
        except SeerrError:
            continue
        if SeerrLink.query.filter_by(remote_id=row["id"]).first():
            continue
        results.append(
            {
                "email": row["email"],
                "username": row.get("displayName") or row.get("username"),
                "uid": row["id"],
                "token": _cipher()
                .encrypt(json.dumps([key, binding, row["id"], stamp]).encode())
                .decode(),
            }
        )
    return results


def _persist(accounts, uid, stamp, profile, *, created):
    link = SeerrLink(
        person=person(accounts),
        binding=auth.account_binding(accounts),
        remote_id=uid,
        fingerprint=stamp,
        email=profile["email"],
    )
    from app.services import seerr_reviews

    db.session.add(link)
    try:
        seerr_reviews.resolve(link.binding)
        db.session.flush()
        audit.record(
            "Portal" if created else "Administration",
            "Seerr member created" if created else "Seerr member linked",
            accounts,
            staged=True,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise SeerrError(
            "This member already has a link. Refresh to review it."
        ) from None


def link_member(accounts, token):
    try:
        key, binding, uid, stamp = json.loads(
            _cipher().decrypt(token.encode(), ttl=600)
        )
    except (InvalidToken, ValueError, TypeError):
        raise SeerrError("Review the Seerr match again.") from None
    if key != person(accounts) or binding != auth.account_binding(accounts):
        raise SeerrError("Your selection changed. Review the link again.")
    profile = _verify(config(), uid, stamp)
    _persist(accounts, uid, stamp, profile, created=False)


def _create(accounts, cfg):
    check(cfg)
    email = auth.communication_email(accounts[0]).lower()
    addresses = {auth.portal_email(a).lower() for a in accounts} | {email}
    for address in sorted(addresses):
        if candidates(address):
            from app.services import seerr_reviews

            seerr_reviews.enqueue(accounts, address, cfg["url"])
            raise ReviewPending()
    # Use a random, discarded password so Seerr does not email separate credentials.
    created = _call(
        cfg,
        "/user",
        data={
            "email": email,
            "username": accounts[0].username,
            "password": secrets.token_urlsafe(32),
        },
    )
    uid = created.get("id")
    if type(uid) is not int or uid <= 1:
        raise SeerrError("Could not confirm the new Seerr account.")
    profile = _call(cfg, "/auth/me", uid=uid)
    stamp = _fingerprint(profile, cfg)
    if profile["id"] != uid or profile["email"].lower() != email:
        raise SeerrError("Could not confirm the new Seerr account.")
    _persist(accounts, uid, stamp, profile, created=True)
    return profile


class _Member:
    def __init__(self, cfg, profile):
        self._cfg = cfg
        self.user_id = profile["id"]
        self.email = profile["email"].strip()
        self.user_type = profile.get("userType")
        self.fingerprint = _fingerprint(profile, cfg)
        self.profile = {k: profile[k] for k in ("id", "permissions")}

    def get(self, path, params=None):
        if path == "/request":
            params = {**(params or {}), "requestedBy": self.user_id}
        elif path != f"/user/{self.user_id}/quota" and not re.fullmatch(
            r"/(?:discover/(?:trending|movies|tv)|search|(?:movie|tv)/[1-9][0-9]*)",
            path,
        ):
            raise SeerrError("Unsupported request.")
        return _call(self._cfg, path, uid=self.user_id, params=params)

    def post(self, path, data):
        if (
            path != "/request"
            or not isinstance(data, dict)
            or set(data) - {"mediaId", "mediaType", "seasons", "is4k"}
        ):
            raise SeerrError("Unsupported request.")
        return _call(self._cfg, path, uid=self.user_id, data=data)


def member(accounts, *, provision=False):
    cfg = config()
    if cfg.get("enabled") is not True:
        raise SeerrError("Media requests are turned off.")
    key = person(accounts)
    link = db.session.get(SeerrLink, key)
    if link:
        if link.binding != auth.account_binding(accounts):
            raise SeerrError(
                "Your account changed. Ask your administrator to review the Seerr link."
            )
        profile = _verify(cfg, link.remote_id, link.fingerprint)
    else:
        from app.services import seerr_reviews

        if seerr_reviews.pending(accounts):
            raise ReviewPending()
        if not provision or cfg.get("auto") is not True:
            raise Unlinked("Ask your administrator to link your Seerr account.")
        profile = _create(accounts, cfg)
    return _Member(cfg, profile)


def sign_in_options(accounts, client):
    settings = _call(client._cfg, "/settings/public", uid=client.user_id)
    local = settings.get("localLogin") is True
    matches = client.email.lower() in {auth.portal_email(u).lower() for u in accounts}
    return {
        "email": client.email,
        "plex": client.user_type == 1
        and settings.get("mediaServerType") == 1
        and settings.get("mediaServerLogin") is True,
        "local": local,
        "can_reset": local
        and matches
        and client.user_type in (1, 2)
        and client._cfg.get("passwords") is True,
        "stamp": client.fingerprint,
    }


def reset_password(accounts, stamp, password):
    if (
        len(password) < 12
        or len(password.encode()) > 72
        or not password.strip()
        or "\x00" in password
    ):
        raise SeerrError("Use at least 12 characters and at most 72 UTF-8 bytes.")
    client = member(accounts)
    options = sign_in_options(accounts, client)
    if not options["can_reset"] or stamp != options["stamp"]:
        raise SeerrError(
            "Seerr sign-in changed or password resets are unavailable. Review your account again."
        )
    # New local members have a discarded random password. Seerr requires its
    # admin reset endpoint here, scoped to the freshly verified non-admin ID.
    _call(
        client._cfg,
        f"/user/{client.user_id}/settings/password",
        data={"newPassword": password},
        expect_empty=True,
    )
