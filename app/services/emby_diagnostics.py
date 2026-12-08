"""Safe administrator diagnostics without mutating remote users or setup journals."""

from datetime import UTC, datetime

from app.services.emby_connect import ConnectAPIError, connect_request
from app.services.media.emby import EmbyClient

_STAGES = {
    "preflight": "Checking the Emby connection",
    "create_user": "Creating the local Emby user",
    "secure_user": "Securing the local Emby user",
    "set_password": "Setting the local password",
    "configure_user": "Applying library access and account settings",
    "enable_user": "Enabling the local Emby user",
    "save_user": "Saving the local user record",
    "link_account": "Linking Emby Connect",
    "verify_link": "Verifying the Emby Connect link",
}
_CODES = {
    "account_mismatch": "The PIN sign-in did not authorize the exact server account created for this invitation. Ask the recipient to sign in with the linked Connect account.",
    "pin_verification": "Connect PIN verification could not finish. The recipient can retry or request a new PIN; no account was relinked.",
    "connection": "Could not reach Emby. Check the configured address, network, and server availability.",
    "timeout": "Emby did not respond in time. The result of an earlier setup request may be unconfirmed.",
    "tls": "Could not verify the secure connection to Emby. Check the server certificate and configured address.",
    "http": "Emby rejected the request. Check the server configuration and Emby logs.",
    "invalid_response": "Emby returned an unexpected response. Check that the configured address points to the Emby API.",
    "database": "The local setup record could not be saved. Check Wizarr storage and database availability.",
    "unexpected": "Setup could not be confirmed. Review the saved setup state before retrying.",
}


def safe_http_status(value):
    return value if type(value) is int and 100 <= value <= 599 else None


def safe_description(code, http_status=None):
    """Never echo exception text, response bodies, URLs, or arbitrary stored codes."""
    if code == "http" and http_status in (401, 403):
        return "Emby denied access. Check the configured administrator API key and its permissions."
    return _CODES.get(code, _CODES["unexpected"])


def stage_description(stage):
    return _STAGES.get(stage, "Emby setup")


def probe_server(server):
    """One authenticated read against the selected configured server; no writes."""
    result = {
        "ok": False,
        "code": "unexpected",
        "http_status": None,
        "checked_at": datetime.now(UTC),
    }
    if server is None or server.server_type != "emby":
        result["message"] = (
            "Choose an invitation for one Emby server before checking its connection."
        )
        return result
    try:
        client = EmbyClient(media_server=server)
        users = connect_request(client, "GET", "/Users")
        if not isinstance(users, list) or any(
            not isinstance(user, dict)
            or not isinstance(user.get("Id"), str)
            or not user["Id"].strip()
            for user in users
        ):
            result["code"] = "invalid_response"
        else:
            result.update(ok=True, code=None)
    except ConnectAPIError as exc:
        result["code"] = getattr(exc, "code", "http" if exc.status else "connection")
        result["http_status"] = safe_http_status(exc.status)
    except Exception:
        # Client initialization can fail too. Never expose exception text.
        result["code"] = "unexpected"
    result["message"] = (
        "Emby connection confirmed. This checks API access only; it does not retry setup or verify a Connect link."
        if result["ok"]
        else safe_description(result["code"], result["http_status"])
    )
    return result
