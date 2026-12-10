"""
Seerr companion client implementation.

Seerr is the merged successor of Overseerr and Jellyseerr. They share one
API, so this client also works with an instance that still runs either one.
"""

import logging
import re
import time
from contextlib import suppress

import requests

from app.models import Connection
from app.services import outbound

from .base import CompanionClient

# Overseerr checks the user can reach the media server before it will accept
# them, and plex.tv does not necessarily publish a brand new share the instant it
# is created. How long that takes has not been measured here, so retry over a few
# minutes rather than assuming it is immediate. This runs off the request thread,
# so a long tail costs the invited user nothing.
_PROVISION_BACKOFF_SECONDS = (10, 30, 60, 120, 240)


def _open_session(
    base_url: str,
) -> tuple[requests.Session, dict[str, str], requests.Response | None]:
    """Open a session carrying Overseerr's CSRF cookie, if it wants one.

    Overseerr can be configured to reject state-changing requests that do not
    echo its XSRF cookie back as a header, and that applies to API callers, not
    just browsers - without it every POST comes back 403 "invalid csrf token"
    no matter how valid the payload is. A GET first hands us the cookie.
    Instances with the protection off simply never set one, and we send no
    header.

    Returns:
        The session to post with, the headers it needs, and the status
        response, which the caller may want for its own reasons
    """
    session = outbound.guarded_session()
    headers: dict[str, str] = {}

    try:
        resp = session.get(f"{base_url}/api/v1/status", timeout=10)
    except Exception as exc:
        # Not fatal on its own: let the POST report the real failure.
        logging.debug("Could not prime Seerr CSRF cookie (%s)", type(exc).__name__)
        return session, headers, None

    token = session.cookies.get("XSRF-TOKEN")
    if token:
        headers["X-XSRF-TOKEN"] = token

    return session, headers, resp


def _enable_watchlist_sync(
    session: requests.Session,
    headers: dict[str, str],
    base_url: str,
    user_id: int,
) -> str | None:
    """Switch on the newly created user's own watchlist syncing.

    Overseerr stores both watchlist flags as nullable columns with no default
    and creates no settings row with the account, then skips any user whose
    flags are unset. A watchlist added straight after being invited therefore
    requests nothing and reports no error anywhere, which is the failure this
    avoids.

    Posted as the user, on the session their sign-in just returned, so it needs
    no API key and can only touch the account we created.

    Args:
        session: The session left logged in as the user by /api/v1/auth/plex
        headers: Headers that session needs, including its CSRF token
        base_url: Overseerr base URL, no trailing slash
        user_id: The provisioned user's Overseerr ID

    Returns:
        None on success, or a message describing what went wrong
    """
    url = f"{base_url}/api/v1/user/{user_id}/settings/main"

    try:
        current = session.get(url, timeout=10, allow_redirects=False)
        if not 200 <= current.status_code < 300:
            return f"HTTP {current.status_code} reading settings"
        settings = current.json()
    except Exception:
        return "Seerr could not be reached while updating watchlist settings."

    # This POST is a read-modify-write over the whole profile: it assigns
    # username and the regions straight from the body, so anything left out is
    # blanked rather than kept. Echo back what was just read and change only the
    # two flags.
    body = dict(settings)
    body["watchlistSyncMovies"] = True
    body["watchlistSyncTv"] = True

    # A user with no settings row yet has no locale to echo, and the column is
    # NOT NULL - posting the missing value back is a 500. Empty string is what
    # rows created through the UI hold.
    if body.get("locale") is None:
        body["locale"] = ""

    try:
        resp = session.post(
            url, json=body, headers=headers, timeout=10, allow_redirects=False
        )
    except Exception:
        return "Seerr could not be reached while updating watchlist settings."

    if not 200 <= resp.status_code < 300:
        return f"Seerr rejected watchlist settings (HTTP {resp.status_code})."

    return None


class SeerrError(Exception):
    """Controlled public message, never a remote error body."""


def _close(session):
    close = getattr(session, "close", None)
    if callable(close):
        with suppress(Exception):
            close()


def _guid(value):
    if not isinstance(value, str):
        return None
    value = value.replace("-", "").lower()
    return value if re.fullmatch(r"[a-f0-9]{32}", value) else None


def _platform(connection):
    server = getattr(connection, "media_server", None)
    platform = getattr(server, "server_type", "plex")
    if platform not in ("plex", "jellyfin", "emby"):
        raise SeerrError(
            "Choose a Plex, Jellyfin or Emby server for this Seerr connection."
        )
    return platform


def _check_response(response, operation):
    if response.status_code in (401, 403):
        raise SeerrError(
            f"{operation} was denied. Check the Seerr API key and permissions."
        )
    if not 200 <= response.status_code < 300:
        raise SeerrError(
            f"{operation} failed (HTTP {response.status_code}). Check the service connection."
        )


def _get_json(session, base_url, path, headers):
    response = session.get(
        f"{base_url}/api/v1{path}", headers=headers, timeout=15, allow_redirects=False
    )
    _check_response(response, "Seerr API check")
    return response.json()


def _check_platform(settings, platform):
    if not isinstance(settings, dict):
        raise SeerrError("Seerr returned invalid settings. Check its URL and version.")
    configured = settings.get("mediaServerType")
    # Historical Overseerr is Plex-only and has no mediaServerType field.
    if configured is None and platform == "plex":
        return
    if (
        type(configured) is not int
        or configured != {"plex": 1, "jellyfin": 2, "emby": 3}[platform]
    ):
        raise SeerrError(
            "Seerr's configured media platform does not match the selected Wizarr server."
        )


def _verify_native_server(session, base_url, connection):
    platform = _platform(connection)
    if platform not in ("jellyfin", "emby"):
        raise SeerrError(
            "Media-account import is available only for Jellyfin and Emby connections."
        )
    if not connection.api_key:
        raise SeerrError("Add the Seerr API key to verify and import media accounts.")
    headers = {"X-API-Key": connection.api_key}
    main = _get_json(session, base_url, "/settings/main", headers)
    _check_platform(main, platform)
    if main.get("mediaServerLogin") is False:
        raise SeerrError(
            "Enable media-server sign-in in Seerr Settings → Users before importing accounts."
        )
    config = _get_json(session, base_url, "/settings/jellyfin", headers)
    expected = config.get("serverId") if isinstance(config, dict) else None
    if not isinstance(expected, str) or not expected:
        raise SeerrError(
            "Seerr has no verified media-server identity. Check its media-server settings."
        )
    server = connection.media_server
    from app.services.media.auth_headers import media_browser_auth_headers

    media_session = outbound.guarded_session()
    try:
        response = media_session.get(
            f"{server.url.rstrip('/')}/System/Info",
            headers=media_browser_auth_headers(server.api_key),
            timeout=15,
            allow_redirects=False,
        )
        if not 200 <= response.status_code < 300:
            raise SeerrError(
                "Could not verify the selected media server. Check its address and API key in Wizarr."
            )
        data = response.json()
        actual = data.get("Id") if isinstance(data, dict) else None
    finally:
        _close(media_session)
    if (
        not isinstance(actual, str)
        or not actual
        or (_guid(actual) or actual) != (_guid(expected) or expected)
    ):
        raise SeerrError(
            "Seerr points to a different media-server installation. Select the same server in both apps."
        )
    return headers


def _exact_user(session, base_url, uid, headers, platform):
    response = session.get(
        f"{base_url}/api/v1/user/jellyfin/{uid}",
        headers=headers,
        timeout=15,
        allow_redirects=False,
    )
    if response.status_code == 404:
        return False
    _check_response(response, "Seerr account verification")
    data = response.json()
    if (
        not isinstance(data, dict)
        or _guid(data.get("jellyfinUserId")) != uid
        or type(data.get("id")) is not int
        or data["id"] <= 0
        or data.get("userType") != {"jellyfin": 3, "emby": 4}[platform]
    ):
        raise SeerrError(
            "Seerr returned a different account identity. No further import was attempted."
        )
    return True


class OverseerrClient(CompanionClient):
    """Client for integrating with Seerr (formerly Overseerr and Jellyseerr).

    Informational by default: they import nobody in the background and
    creates an account on first sign-in. With account creation turned on, an
    invite provisions that account up front instead.
    """

    @property
    def requires_api_call(self) -> bool:
        return False

    @property
    def display_name(self) -> str:
        return "Seerr"

    def invite_user(
        self,
        username: str,  # noqa: ARG002
        email: str,  # noqa: ARG002
        connection: Connection,  # noqa: ARG002
        password: str = "",  # noqa: ARG002
    ) -> dict[str, str]:
        """
        Overseerr connections are info-only, no actual API calls needed.

        Args:
            username: Username to invite (unused - info-only)
            email: Email address (unused - info-only)
            connection: Connection object with URL and API key (unused - info-only)
            password: Password for the user (unused - info-only)

        Returns:
            Dict with 'status' and 'message' keys
        """
        return {
            "status": "info_only",
            "message": "Seerr uses media-server sign-in. Optional import runs after the exact media account is created.",
        }

    def delete_user(self, username: str, connection: Connection) -> dict[str, str]:  # noqa: ARG002
        """
        Overseerr connections are info-only, no deletion needed.

        Args:
            username: Username to delete (unused - info-only)
            connection: Connection object with URL and API key (unused - info-only)

        Returns:
            Dict with 'status' and 'message' keys
        """
        return {
            "status": "info_only",
            "message": "Seerr users managed automatically",
        }

    def test_connection(self, connection: Connection) -> dict[str, str]:
        """Read-only reachability, platform and optional API-key/server checks."""
        if not connection.url:
            return {
                "status": "error",
                "message": "Set the Seerr Service URL to test this connection.",
            }
        base_url = connection.url.rstrip("/")
        session = None
        try:
            session, _headers, status = _open_session(base_url)
            if status is None:
                raise SeerrError(
                    "Could not reach Seerr. Check its URL and network connection."
                )
            _check_response(status, "Seerr status")
            data = status.json()
            version = data.get("version") if isinstance(data, dict) else None
            if not isinstance(version, str) or not re.fullmatch(
                r"[\w.+-]{1,32}", version
            ):
                raise SeerrError(
                    "The service answered, but not with Seerr's API. Check the Service URL."
                )
            public = _get_json(session, base_url, "/settings/public", {})
            platform = _platform(connection)
            _check_platform(public, platform)
            native = platform in ("jellyfin", "emby")
            opted_in = (
                bool(getattr(connection, "provision_media_users", False))
                if native
                else bool(connection.provision_plex_users)
            )
            if opted_in and public.get("mediaServerLogin") is False:
                raise SeerrError(
                    "Enable media-server sign-in in Seerr Settings → Users before provisioning accounts."
                )
            if native and (connection.api_key or opted_in):
                _verify_native_server(session, base_url, connection)
                suffix = "API key and selected media-server identity verified."
            elif native:
                suffix = "Account import is off. Add a Seerr API key to verify the exact media server and enable import."
            elif opted_in and public.get("newPlexLogin") is False:
                raise SeerrError(
                    "Reached Seerr, but Enable New Plex Sign-In is off in Settings → Users. Enable it before provisioning Plex users."
                )
            elif opted_in:
                suffix = (
                    "Plex sign-in is enabled."
                    if public.get("newPlexLogin") is True
                    else "Could not confirm whether new Plex sign-in is enabled."
                )
            else:
                suffix = "Account creation is off."
            if not opted_in and public.get("mediaServerLogin") is False:
                suffix += " Media-server sign-in is currently disabled in Seerr."
            return {
                "status": "success",
                "message": f"Reached Seerr {version}. {suffix} No accounts were changed.",
            }
        except SeerrError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception:
            return {
                "status": "error",
                "message": "Could not read Seerr's API. Check the URL, network connection and API key.",
            }
        finally:
            _close(session)

    def provision_media_user(
        self, remote_user_id: str, connection: Connection
    ) -> dict[str, str]:
        """Import one exact Jellyfin/Emby account without its password or token."""
        session = None
        try:
            if not getattr(connection, "provision_media_users", False):
                return {
                    "status": "skipped",
                    "message": "Seerr media-user import is off.",
                }
            uid = _guid(remote_user_id)
            if not uid:
                raise SeerrError(
                    "The exact media user ID is unavailable; no Seerr account was imported."
                )
            if not connection.url:
                raise SeerrError("Set the Seerr Service URL before importing accounts.")
            base_url = connection.url.rstrip("/")
            session, csrf_headers, status = _open_session(base_url)
            if status is None:
                raise SeerrError(
                    "Could not reach Seerr. The media-server account is still ready."
                )
            _check_response(status, "Seerr status")
            headers = _verify_native_server(session, base_url, connection)
            headers.update(csrf_headers)
            available = _get_json(
                session, base_url, "/settings/jellyfin/users", headers
            )
            if (
                not isinstance(available, list)
                or sum(
                    isinstance(row, dict) and _guid(row.get("id")) == uid
                    for row in available
                )
                != 1
            ):
                raise SeerrError(
                    "Seerr cannot see this exact media account. Check its media-server connection, then sign in to Seerr normally."
                )
            existing = _exact_user(
                session, base_url, uid, headers, _platform(connection)
            )
            if existing:
                return {
                    "status": "success",
                    "message": "The exact media account already exists in Seerr.",
                }
            try:
                response = session.post(
                    f"{base_url}/api/v1/user/import-from-jellyfin",
                    json={"jellyfinUserIds": [uid]},
                    headers=headers,
                    timeout=15,
                    allow_redirects=False,
                )
                status_code = response.status_code
            except requests.RequestException:
                status_code = None
            # An interrupted POST may have succeeded. Only exact-ID readback may
            # report success; never retry the mutation or search by email/name.
            if _exact_user(session, base_url, uid, headers, _platform(connection)):
                return {
                    "status": "success",
                    "message": "Media account imported and verified in Seerr. Sign in with the media-server account.",
                }
            if status_code in (401, 403):
                raise SeerrError(
                    "Seerr rejected the import. Check its API key permissions and CSRF configuration."
                )
            raise SeerrError(
                "Seerr import could not be verified. The media-server account is ready; sign in to Seerr normally or review its connection."
            )
        except SeerrError as exc:
            return {"status": "error", "message": str(exc)}
        except Exception:
            return {
                "status": "error",
                "message": "Seerr import could not finish. The media-server account is ready; check the Seerr connection.",
            }
        finally:
            _close(session)

    def provision_plex_user(
        self, auth_token: str, connection: Connection
    ) -> dict[str, str]:
        """
        Create the Overseerr account for a freshly invited Plex user.

        Overseerr does not import Plex users in the background; it creates them
        the first time they sign in. That leaves an invited user having to go and
        log in by hand before anything knows who they are, and before watchlist
        syncing has a token to work with. Posting their Plex token to the same
        endpoint the login page uses does exactly what that visit would have.

        Needs no API key: /api/v1/auth/plex is the public login route. It creates
        the user only when they can already reach the media server and
        newPlexLogin is enabled, so this cannot grant access Overseerr would have
        refused. The session cookie it returns is discarded, unless the
        connection also asked for watchlist syncing, which is set as that user.

        Args:
            auth_token: The invited user's Plex auth token
            connection: Connection object with URL and API key

        Returns:
            Dict with 'status' and 'message' keys
        """
        if not connection.url:
            return {
                "status": "skipped",
                "message": "No Seerr URL configured",
            }

        base_url = connection.url.rstrip("/")
        url = f"{base_url}/api/v1/auth/plex"
        total = len(_PROVISION_BACKOFF_SECONDS) + 1
        last_message = "Unknown error"

        session, headers, _ = _open_session(base_url)

        for attempt in range(1, total + 1):
            try:
                resp = session.post(
                    url,
                    json={"authToken": auth_token},
                    headers=headers,
                    timeout=10,
                    allow_redirects=False,
                )
            except Exception as exc:
                last_message = "Seerr could not be reached."
                logging.warning(
                    "Seerr provisioning attempt %s/%s failed (%s)",
                    attempt,
                    total,
                    type(exc).__name__,
                )
            else:
                if 200 <= resp.status_code < 300:
                    logging.info(
                        "Seerr provisioned Plex user on attempt %s",
                        attempt,
                    )
                    if not connection.enable_watchlist_sync:
                        return {
                            "status": "success",
                            "message": "User created in Seerr",
                        }

                    # Signing in rotates the CSRF token, so the one primed
                    # before the POST no longer validates.
                    rotated = session.cookies.get("XSRF-TOKEN")
                    if rotated:
                        headers["X-XSRF-TOKEN"] = rotated

                    try:
                        user_id = (resp.json() or {}).get("id")
                    except ValueError:
                        user_id = None

                    if not user_id:
                        # The account exists either way; only the follow-up
                        # setting is lost, and saying so beats a bare success.
                        logging.warning(
                            "Seerr did not return a user id, so watchlist "
                            "syncing was left unset"
                        )
                        return {
                            "status": "success",
                            "message": (
                                "User created in Seerr, but watchlist "
                                "syncing could not be turned on: no user id in "
                                "the response"
                            ),
                        }

                    problem = _enable_watchlist_sync(
                        session, headers, base_url, user_id
                    )
                    if problem:
                        logging.warning(
                            "Seerr user %s created, but watchlist syncing "
                            "could not be turned on: %s",
                            user_id,
                            problem,
                        )
                        return {
                            "status": "success",
                            "message": (
                                "User created in Seerr, but watchlist "
                                f"syncing could not be turned on: {problem}"
                            ),
                        }

                    return {
                        "status": "success",
                        "message": "User created in Seerr, watchlist syncing on",
                    }

                # Carry the body, not just the status: a bare "HTTP 403" reads
                # like a rejected user when it can just as easily be a rejected
                # request, and the two need completely different fixes.
                body = (resp.text or "").strip()[:200]
                last_message = f"Seerr rejected provisioning (HTTP {resp.status_code})."

                if resp.status_code == 403 and "csrf" in body.lower():
                    last_message = "Seerr rejected the CSRF check. Use HTTPS or review Seerr's CSRF configuration."
                    # Overseerr's CSRF cookies are Secure, so they are never sent
                    # back over plain HTTP and the token can never validate. No
                    # amount of retrying fixes a configuration problem.
                    logging.warning(
                        "Seerr rejected the request as CSRF-invalid. Its CSRF "
                        "cookies are Secure, so an http:// connection URL can "
                        "never satisfy them - configure HTTPS, or review "
                        "CSRF protection in Seerr."
                    )
                    break

                # A plain 403 is Overseerr saying the user cannot reach the media
                # server, which right after an invite may just mean plex.tv has
                # not published the share yet. Anything else will not fix itself.
                if resp.status_code != 403:
                    break
                logging.info(
                    "Seerr does not see the share yet (attempt %s/%s)",
                    attempt,
                    total,
                )

            if attempt <= len(_PROVISION_BACKOFF_SECONDS):
                time.sleep(_PROVISION_BACKOFF_SECONDS[attempt - 1])

        logging.warning("Seerr provisioning gave up: %s", last_message)
        return {"status": "error", "message": last_message}
