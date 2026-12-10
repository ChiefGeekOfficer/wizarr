import logging
from concurrent.futures import ThreadPoolExecutor
from threading import BoundedSemaphore

import requests
from flask import current_app

from app.models import Connection, Settings, User
from app.services.companions import get_companion_client

__all__ = [
    "delete_user",
    "delete_user_from_connections",
    "get_connection_for_server",
    "has_plex_provisioning_connections",
    "invite_user_to_connections",
    "provision_plex_user_on_connections",
    "run_user_importer",
]


def _cfg():
    """Fetch Ombi/Overseerr URL and API key from the DB (legacy fallback)."""
    url_row = Settings.query.filter_by(key="overseerr_url").first()
    key_row = Settings.query.filter_by(key="ombi_api_key").first()
    return (
        url_row.value if url_row else None,
        key_row.value if key_row else None,
    )


def get_connection_for_server(
    server_id: int, connection_type: str = "ombi"
) -> Connection | None:
    """Get the connection configuration for a specific media server."""
    return Connection.query.filter_by(
        media_server_id=server_id, connection_type=connection_type
    ).first()


def invite_user_to_connections(
    username: str, email: str, server_id: int, password: str = ""
) -> list[dict]:
    """
    Invite a user to all connected external services for the given media server.

    Args:
        username: Username of the user to invite
        email: Email address of the user
        server_id: Media server ID to check for connections
        password: Password for the user (optional, defaults to empty string)

    Returns:
        List of results with connection details and success status
    """
    results = []

    # Get all connections for this server
    connections = Connection.query.filter_by(media_server_id=server_id).all()

    for connection in connections:
        try:
            # Get the appropriate companion client for this connection type
            client_class = get_companion_client(connection.connection_type)
            client = client_class()

            # Use the client to invite the user
            result = client.invite_user(username, email, connection, password)
            results.append(
                {
                    "connection_name": connection.name,
                    "connection_type": connection.connection_type,
                    "status": result["status"],
                    "message": result["message"],
                }
            )
        except ValueError as exc:
            # Unknown connection type
            logging.error(
                "Unknown connection type %s: %s", connection.connection_type, exc
            )
            results.append(
                {
                    "connection_name": connection.name,
                    "connection_type": connection.connection_type,
                    "status": "error",
                    "message": f"Unknown connection type: {connection.connection_type}",
                }
            )

    return results


def has_plex_provisioning_connections(server_id: int) -> bool:
    """Whether any companion for this server has opted in to provisioning."""
    return (
        Connection.query.filter_by(
            media_server_id=server_id, provision_plex_users=True
        ).count()
        > 0
    )


def provision_plex_user_on_connections(auth_token: str, server_id: int) -> list[dict]:
    """
    Create the freshly invited Plex user on every companion for this server.

    Called once the Plex share exists, since request systems check that the user
    can reach the media server before accepting them. Best effort by design: a
    companion being down must never fail the invite the user just accepted, so
    every failure is logged and returned rather than raised.

    Args:
        auth_token: The invited user's Plex auth token
        server_id: Media server ID to check for connections

    Returns:
        List of results with connection details and status
    """
    results = []

    # Opt-in only. Most instances have no request system attached, and an
    # existing connection predating the flag must not change behaviour.
    connections = Connection.query.filter_by(
        media_server_id=server_id, provision_plex_users=True
    ).all()

    for connection in connections:
        try:
            client = get_companion_client(connection.connection_type)()
            result = client.provision_plex_user(auth_token, connection)
        except ValueError as exc:
            logging.error(
                "Unknown connection type %s: %s", connection.connection_type, exc
            )
            result = {
                "status": "error",
                "message": f"Unknown connection type: {connection.connection_type}",
            }
        except Exception as exc:
            logging.error(
                "Provisioning %s failed (%s)",
                connection.connection_type,
                type(exc).__name__,
            )
            result = {
                "status": "error",
                "message": "Optional companion provisioning could not finish. Check its connection.",
            }

        results.append(
            {
                "connection_name": connection.name,
                "connection_type": connection.connection_type,
                "status": result["status"],
                "message": result["message"],
            }
        )

    return results


def run_user_importer(name: str):
    """Legacy function - now uses fallback global settings."""
    url, key = _cfg()
    if not url or not key:
        return None

    try:
        resp = requests.post(
            f"{url}/api/v1/Job/{name}UserImporter/",
            headers={"ApiKey": key},
            timeout=5,
        )
        logging.info("Ombi importer %s → %s", name, resp.status_code)
        return resp
    except Exception as exc:
        logging.error("Ombi importer error: %s", exc)


def run_all_importers():
    """Legacy function - runs importer using global settings."""
    run_user_importer("jellyfin")  # extend when plex/emby needed


def delete_user_from_connections(internal_token: str) -> list[dict]:
    """
    Delete a user from all connected external services.

    Args:
        internal_token: User's internal token

    Returns:
        List of results with connection details and success status
    """
    results = []

    # Get the user
    wiz_user = User.query.filter_by(token=internal_token).first()
    if not wiz_user:
        return [{"status": "error", "message": "User not found"}]

    # Get server ID if available
    server_id = getattr(wiz_user, "server_id", None)
    if not server_id:
        # Try to find connections across all servers for this user
        connections = Connection.query.all()
    else:
        # Get connections for user's server
        connections = Connection.query.filter_by(media_server_id=server_id).all()

    for connection in connections:
        try:
            # Get the appropriate companion client for this connection type
            client_class = get_companion_client(connection.connection_type)
            client = client_class()

            # Use the client to delete the user
            result = client.delete_user(wiz_user.username, connection)
            results.append(
                {
                    "connection_name": connection.name,
                    "connection_type": connection.connection_type,
                    "status": result["status"],
                    "message": result["message"],
                }
            )
        except ValueError as exc:
            # Unknown connection type
            logging.error(
                "Unknown connection type %s: %s", connection.connection_type, exc
            )
            results.append(
                {
                    "connection_name": connection.name,
                    "connection_type": connection.connection_type,
                    "status": "error",
                    "message": f"Unknown connection type: {connection.connection_type}",
                }
            )

    return results


def delete_user(internal_token: str):
    """Legacy function - now uses fallback global settings."""
    url, key = _cfg()
    if not url or not key:
        return None

    # 1. Get Ombi user list
    try:
        users = requests.get(
            f"{url}/api/v1/Identity/Users",
            headers={"ApiKey": key},
            timeout=5,
        ).json()
    except Exception as exc:
        logging.error("Ombi list users failed: %s", exc)
        return None

    # 2. Map our internal token → User → Ombi ID
    wiz_user = User.query.filter_by(token=internal_token).first()
    if not wiz_user:
        return None

    ombi_id = next(
        (u["id"] for u in users if u.get("userName") == wiz_user.username), None
    )

    if ombi_id:
        try:
            resp = requests.delete(
                f"{url}/api/v1/Identity/{ombi_id}",
                headers={"ApiKey": key},
                timeout=5,
            )
            logging.info("Ombi delete user %s → %s", ombi_id, resp.status_code)
            return resp
        except Exception as exc:
            logging.error("Ombi delete user error: %s", exc)
    return None


def provision_media_user_on_connections(
    remote_user_id: str, server_id: int
) -> list[dict]:
    """Best-effort exact-ID Seerr imports after local account creation commits.

    Password-free and opt-in. Never undo a successful media-server invitation
    because its optional request app is unavailable.
    """
    results = []
    try:
        connections = Connection.query.filter_by(
            media_server_id=server_id,
            connection_type="overseerr",
            provision_media_users=True,
        ).all()
        for connection in connections:
            try:
                result = get_companion_client("overseerr")().provision_media_user(
                    remote_user_id, connection
                )
            except Exception:
                result = {
                    "status": "error",
                    "message": "Seerr import could not finish. Check the connection; the media account is ready.",
                }
            if result["status"] == "error":
                logging.warning(
                    "Optional Seerr account import failed for connection %s: %s",
                    connection.id,
                    result["message"],
                )
            results.append(
                {
                    "connection_name": connection.name,
                    "connection_type": "overseerr",
                    **result,
                }
            )
    except Exception:
        logging.warning(
            "Optional Seerr account import could not be scheduled for media server %s",
            server_id,
        )
    return results


_MEDIA_IMPORT_EXECUTOR = ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="seerr-import"
)
_MEDIA_IMPORT_SLOTS = BoundedSemaphore(8)


def schedule_media_user_on_connections(remote_user_id: str, server_id: int) -> bool:
    """Queue best-effort imports after commit; invitation responses never wait on Seerr."""
    try:
        enabled = Connection.query.filter_by(
            media_server_id=server_id,
            connection_type="overseerr",
            provision_media_users=True,
        ).first()
        if not enabled:
            return False
        app = current_app._get_current_object()
        if not _MEDIA_IMPORT_SLOTS.acquire(blocking=False):
            logging.warning(
                "Optional Seerr import queue is full; the media account is ready and can sign in normally"
            )
            return False

        def run():
            try:
                with app.app_context():
                    provision_media_user_on_connections(remote_user_id, server_id)
            except Exception:
                logging.warning(
                    "Optional Seerr background import failed; media account remains ready"
                )
            finally:
                _MEDIA_IMPORT_SLOTS.release()

        try:
            _MEDIA_IMPORT_EXECUTOR.submit(run)
        except Exception:
            _MEDIA_IMPORT_SLOTS.release()
            raise
        return True
    except Exception:
        logging.warning(
            "Optional Seerr import could not be queued; media account remains ready"
        )
        return False
