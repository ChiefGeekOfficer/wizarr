"""Password-free, account-specific Connect proof using Emby's public PIN flow.

Callers must hold the onboarding attempt's operation lease. Only PIN credentials
are persisted, encrypted and bound to this attempt for ten minutes. Connect and
local access tokens remain in memory; no administrator token is used for proof.
"""

import base64
import hashlib
import json
import secrets
from contextlib import suppress
from datetime import UTC, datetime, timedelta

from cryptography.fernet import Fernet
from flask import current_app

from app.extensions import db
from app.services.media.client_base import get_http_session

CONNECT_URL = "https://connect.emby.media/service"
PIN_TTL = timedelta(minutes=10)
APPLICATION = "Wizarr/EmbyConnect"


class PinVerificationError(Exception):
    """Never attach upstream exception text, credentials, URLs or response bodies."""

    def __init__(self):
        super().__init__("Emby Connect verification is temporarily unavailable.")


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _commit():
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise PinVerificationError() from None


def _cipher():
    secret = current_app.config["SECRET_KEY"]
    if isinstance(secret, str):
        secret = secret.encode()
    key = hashlib.sha256(b"wizarr:emby-connect-pin:v1\0" + secret).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def _string(value):
    return isinstance(value, str) and bool(value) and len(value) <= 4096


def _request(method, url, *, headers, empty=False, **kwargs):
    try:
        response = get_http_session().request(
            method,
            url,
            headers=headers,
            timeout=(3, 10),
            allow_redirects=False,
            **kwargs,
        )
        if not 200 <= response.status_code < 300:
            raise PinVerificationError()
        return None if empty else response.json()
    except Exception:
        raise PinVerificationError() from None


def _central(method, path, **kwargs):
    token = kwargs.pop("token", None)
    headers = {"X-Application": APPLICATION, "Accept": "application/json"}
    if token:
        headers["X-Connect-UserToken"] = token
    return _request(method, CONNECT_URL + path, headers=headers, **kwargs)


def _local(client, path, device_id, token=None, *, method="GET", empty=False, **kwargs):
    headers = {
        "Accept": "application/json",
        "X-Emby-Authorization": (
            'Emby Client="Wizarr", Device="Connect verification", '
            f'DeviceId="{device_id}", Version="1.0"'
        ),
    }
    if token:
        headers["X-Emby-Token"] = token
    return _request(
        method, client.url.rstrip("/") + path, headers=headers, empty=empty, **kwargs
    )


def clear_pin(attempt):
    """Erase persisted PIN material; callers can group this with other changes."""
    attempt.connect_pin_secret = None
    attempt.connect_pin_created_at = None


def _read_pin(attempt):
    try:
        created = attempt.connect_pin_created_at
        if not created or not attempt.connect_pin_secret:
            return None
        if created.tzinfo:
            created = created.astimezone(UTC).replace(tzinfo=None)
        age = _now() - created
        if age < timedelta(0) or age >= PIN_TTL:
            return None
        value = json.loads(_cipher().decrypt(attempt.connect_pin_secret.encode()))
        if (
            not isinstance(value, dict)
            or value.get("purpose", "invitation")
            != getattr(attempt, "pin_purpose", "invitation")
            or value.get("attempt_id") != attempt.id
            or value.get("server_id") != attempt.server_id
            or value.get("local_user_id") != attempt.external_user_id
            or value.get("created_at") != created.isoformat()
            or not _string(value.get("Pin"))
            or not _string(value.get("DeviceId"))
        ):
            return None
        return value
    except Exception:
        return None


def display_pin(attempt):
    value = _read_pin(attempt)
    return value["Pin"] if value else None


def create_pin(attempt, client):
    """Reuse a valid PIN; otherwise persist a new one before showing it."""
    if (
        not attempt.id
        or client.server_id != attempt.server_id
        or not attempt.external_user_id
    ):
        raise PinVerificationError()
    existing = _read_pin(attempt)
    if existing:
        return existing["Pin"]
    clear_pin(attempt)
    device_id = secrets.token_hex(32)
    result = _central("POST", "/pin", data={"deviceId": device_id})
    if (
        not isinstance(result, dict)
        or result.get("DeviceId") != device_id
        or not _string(result.get("Pin"))
        or len(result["Pin"]) > 64
        or not result["Pin"].isascii()
        or not result["Pin"].isalnum()
    ):
        raise PinVerificationError()
    created = _now()
    payload = {
        "purpose": getattr(attempt, "pin_purpose", "invitation"),
        "attempt_id": attempt.id,
        "server_id": attempt.server_id,
        "local_user_id": attempt.external_user_id,
        "created_at": created.isoformat(),
        "Pin": result["Pin"],
        "DeviceId": device_id,
    }
    attempt.connect_pin_secret = (
        _cipher().encrypt(json.dumps(payload).encode()).decode()
    )
    attempt.connect_pin_created_at = created
    _commit()
    return result["Pin"]


def check_pin(attempt, client):
    """Prove Connect access to this exact server/user, without changing any link."""
    value = _read_pin(attempt)
    if not value:
        clear_pin(attempt)
        _commit()
        return "expired"
    if client.server_id != attempt.server_id:
        clear_pin(attempt)
        _commit()
        return "error"
    pin_params = {"deviceId": value["DeviceId"], "pin": value["Pin"]}
    local_token = None
    try:
        status = _central("GET", "/pin", params=pin_params)
        if (
            not isinstance(status, dict)
            or type(status.get("IsConfirmed")) is not bool
            or type(status.get("IsExpired")) is not bool
        ):
            raise PinVerificationError()
        if status["IsExpired"]:
            clear_pin(attempt)
            _commit()
            return "expired"
        if not status["IsConfirmed"]:
            return "waiting"

        # Consume the persisted challenge BEFORE potentially one-time exchange.
        # A lost response requires a fresh PIN, never a replay or another user.
        clear_pin(attempt)
        _commit()
        auth = _central("POST", "/pin/authenticate", data=pin_params)
        if not isinstance(auth, dict) or not all(
            _string(auth.get(key)) for key in ("AccessToken", "UserId")
        ):
            raise PinVerificationError()
        servers = _central(
            "GET",
            "/servers",
            token=auth["AccessToken"],
            params={"userId": auth["UserId"]},
        )
        system = _local(client, "/System/Info/Public", value["DeviceId"])
        if (
            not isinstance(servers, list)
            or not isinstance(system, dict)
            or not _string(system.get("Id"))
        ):
            raise PinVerificationError()
        matches = [
            server
            for server in servers
            if isinstance(server, dict) and server.get("SystemId") == system["Id"]
        ]
        if not matches:
            return "wrong_account"
        if len(matches) != 1 or not _string(matches[0].get("AccessKey")):
            raise PinVerificationError()
        exchange = _local(
            client,
            "/Connect/Exchange",
            value["DeviceId"],
            matches[0]["AccessKey"],
            params={"format": "json", "ConnectUserId": auth["UserId"]},
        )
        if not isinstance(exchange, dict) or not _string(exchange.get("AccessToken")):
            raise PinVerificationError()
        local_token = exchange["AccessToken"]
        if exchange.get("LocalUserId") != attempt.external_user_id:
            return "wrong_account"
        user = _local(client, "/Users/Me", value["DeviceId"], local_token)
        if not isinstance(user, dict) or not _string(user.get("Id")):
            raise PinVerificationError()
        if user["Id"] != attempt.external_user_id:
            return "wrong_account"
        if user.get("ConnectLinkType") != "LinkedUser" or not _string(
            user.get("ConnectUserName")
        ):
            raise PinVerificationError()
        if attempt.connect_name:
            if user["ConnectUserName"] != attempt.connect_name:
                return "wrong_account"
        else:
            profile = _central(
                "GET", "/user", token=auth["AccessToken"], params={"id": auth["UserId"]}
            )
            if (
                not isinstance(profile, dict)
                or profile.get("Id") != auth["UserId"]
                or profile.get("Name") != user["ConnectUserName"]
            ):
                return "wrong_account"
            attempt.connect_name = user["ConnectUserName"]
        attempt.connect_verified_at = _now()
        _commit()
        return "verified"
    except Exception:
        # Polling is read-only: transient errors before PIN consumption can retry
        # the same challenge. Once exchange starts the persisted PIN is gone.
        return "error"
    finally:
        if local_token:
            with suppress(PinVerificationError):
                _local(
                    client,
                    "/Sessions/Logout",
                    value["DeviceId"],
                    local_token,
                    method="POST",
                    empty=True,
                )
