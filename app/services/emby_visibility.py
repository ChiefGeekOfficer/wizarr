"""Read and change one existing Emby user's LAN login-screen visibility."""

from urllib.parse import quote

from app.services.media.service import get_client_for_media_server


class EmbyVisibilityError(Exception):
    """Safe error text; never propagate an API response or credentials to UI."""


def _policy(client, remote_id):
    payload = client.get(f"/Users/{quote(remote_id, safe='')}").json()
    if not isinstance(payload, dict) or str(payload.get("Id", "")) != remote_id:
        raise EmbyVisibilityError(
            "Emby did not return the selected user. Refresh users and try again."
        )
    policy = payload.get("Policy")
    if not isinstance(policy, dict) or type(policy.get("IsHidden")) is not bool:
        raise EmbyVisibilityError(
            "Emby did not return a usable LAN visibility setting. Check this user in Emby and retry."
        )
    return policy


def visibility(user, desired=None):
    """Return verified IsHidden; update only that field in a fresh full policy.

    The user token is Emby's exact user ID, not an authentication token. The
    server's administrator API credential stays inside its media client. No
    local cached visibility value is ever presented as live Emby state.
    """
    if not user.server or user.server.server_type != "emby" or not user.token:
        raise EmbyVisibilityError(
            "LAN visibility is only available for an Emby account."
        )
    if desired is not None and type(desired) is not bool:
        raise EmbyVisibilityError("Choose Hidden or Visible before saving.")
    submitted = False
    try:
        client = get_client_for_media_server(user.server)
        remote_id = str(user.token)
        policy = _policy(client, remote_id)
        if desired is None or policy["IsHidden"] is desired:
            return policy["IsHidden"]
        updated = {**policy, "IsHidden": desired}
        submitted = True
        client.set_policy(remote_id, updated)
        confirmed = _policy(client, remote_id)["IsHidden"]
        if confirmed is not desired:
            raise EmbyVisibilityError(
                "Emby did not confirm the requested visibility. Reload the current setting before trying again."
            )
        return confirmed
    except EmbyVisibilityError:
        raise
    except Exception:
        if submitted:
            raise EmbyVisibilityError(
                "The visibility change could not be confirmed. It may have been applied. Reload the current setting before trying again."
            ) from None
        raise EmbyVisibilityError(
            "Could not read this user's visibility from Emby. Check the connection and retry."
        ) from None
