"""A one-use portal login proof with a link and a browser-bound short code."""

import hmac
import json
import math
import re
import secrets
import time
from datetime import UTC, datetime, timedelta

from flask import current_app, session
from flask_babel import gettext as _

from app.extensions import db
from app.services import audit
from app.services import portal_auth as auth
from app.services.portal_auth import PortalToken

_TTL = timedelta(minutes=10)
_MAX_ATTEMPTS = 5
_COOLDOWN = 60


def _proof(challenge: dict, code: str) -> str:
    """A DB snapshot alone cannot be used to brute-force the six digits."""
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode()
    message = f"portal-login:{challenge['digest']}:{challenge['nonce']}:{code}"
    return hmac.digest(key, message.encode(), "sha256").hex()


def _discard(challenge: dict) -> None:
    PortalToken.query.filter_by(digest=challenge["digest"]).delete(
        synchronize_session=False
    )


def clear_challenge() -> None:
    challenge = session.pop("portal_challenge", None)
    if challenge:
        _discard(challenge)
        db.session.commit()


def resend_after(challenge: dict) -> int:
    return max(0, math.ceil(challenge["issued"] + _COOLDOWN - time.time()))


def begin(address: str) -> None:
    """A resend replaces both proofs. Never reveal whether mail was queued."""
    address = address.strip() if len(address) <= 320 else ""
    previous = session.get("portal_challenge")
    if previous:
        if previous["address"].lower() == address.lower() and resend_after(previous):
            audit.portal(
                "Sign-in requested", outcome="Blocked", reason="Resend cooldown"
            )
            return
        _discard(previous)

    token = secrets.token_urlsafe(32)
    challenge = {
        "address": address,
        "digest": auth._digest(token),
        "nonce": secrets.token_urlsafe(32),
        "issued": time.time(),
    }
    session["portal_challenge"] = challenge
    accounts = auth.approved_accounts(address)
    now = datetime.now(UTC)
    PortalToken.query.filter(PortalToken.expires_at <= now).delete(
        synchronize_session=False
    )
    if not accounts:
        db.session.commit()
        audit.denied(address)
        return

    email = auth.portal_email(accounts[0])
    code = f"{secrets.randbelow(1_000_000):06d}"
    payload = {
        "purpose": "login",
        "email": email,
        "binding": auth.account_binding(accounts),
        "proof": _proof(challenge, code),
        "attempts": _MAX_ATTEMPTS,
    }
    db.session.add(
        PortalToken(
            digest=challenge["digest"],
            payload=json.dumps(payload),
            expires_at=now + _TTL,
        )
    )
    db.session.commit()
    event_id = audit.record(
        "Portal", "Sign-in requested", accounts, actor="Visitor", outcome="Queued"
    )
    queued = auth.send_link(
        email,
        f"/account/confirm?token={token}",
        _("Sign in to your media account"),
        _("Open this link to manage your media account or reset a local password."),
        code=code,
        event_id=event_id,
    )
    if not queued:
        audit.mail_result(event_id, False)


def consume_code(code: str) -> dict | None:
    """The link and code compete for a single row, including on the last try."""
    challenge = session.get("portal_challenge")
    if not challenge:
        return None
    code = code.strip().replace(" ", "")
    for _attempt in range(_MAX_ATTEMPTS):
        row = db.session.get(PortalToken, challenge["digest"], populate_existing=True)
        if not row:
            return None
        payload = json.loads(row.payload)
        if payload.get("purpose") != "login" or not payload.get("proof"):
            return None
        match = re.fullmatch(r"[0-9]{6}", code) and hmac.compare_digest(
            payload["proof"], _proof(challenge, code)
        )
        # A concurrent attempt must observe the revised attempt budget. Only
        # the winner of the conditional delete may establish a session.
        live = PortalToken.query.filter(
            PortalToken.digest == row.digest,
            PortalToken.expires_at > datetime.now(UTC),
            PortalToken.payload == row.payload,
        )
        if match or payload["attempts"] <= 1:
            won = live.delete(synchronize_session=False)
        else:
            payload["attempts"] -= 1
            won = live.update(
                {"payload": json.dumps(payload)}, synchronize_session=False
            )
        db.session.commit()
        if won:
            return payload if match else None
    return None
