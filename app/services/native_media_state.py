"""Exact-account media state adapters for a one-time, additive migration.

No provider lookups, name matching, credential persistence, or unplayed writes.
Plex is a read-only source. Destination writes use the exact user/item path and
must be surrounded by the migration worker's checkpoint and readback protocol.
"""

from __future__ import annotations

import json
import re
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

import plexapi
import requests
from urllib3 import exceptions as urllib3_errors

from app.services.media.auth_headers import media_browser_auth_headers
from app.services.outbound import guarded_session, url_error

PAGE_SIZE = 200
MAX_ITEMS = 100_000
MAX_RESPONSE_BYTES = 16 * 1_048_576
TIMEOUT = (2, 8)
ITEM_FIELDS = {
    "emby": "ProviderIds,MediaSources,AlternateMediaSources,SeriesId",
    "jellyfin": "ProviderIds,MediaSources,MediaSourceCount",
}


class NativeStateError(Exception):
    """Only controlled messages escape an adapter; never raw HTTP responses."""


_TRANSPORT_CONTEXTS = frozenset(
    {
        "Configured Plex server",
        "Configured Emby server",
        "Configured Jellyfin server",
        "Configured media server",
        "Plex cloud account lookup",
        "Plex cloud user list",
        "Plex cloud sharing lookup",
        "Plex cloud Home sign-in",
        "Plex cloud server access",
    }
)
_TRANSPORT_REASONS = {
    "connect_timeout": "connection timed out.",
    "read_timeout": "response timed out.",
    "timeout": "request timed out.",
    "dns": "DNS resolution failed.",
    "tls": "a secure TLS connection could not be established.",
    "proxy": "the configured proxy connection failed.",
    "connection": "connection failed or was interrupted.",
    "incomplete": "the response transfer was interrupted.",
    "request": "the request could not be completed.",
}
_SAFE_TRANSPORT_MESSAGES = frozenset(
    f"{context}: {reason}"
    for context in _TRANSPORT_CONTEXTS
    for reason in _TRANSPORT_REASONS.values()
)


def _transport_reason(exc):
    """Classify exception types only; never inspect text containing URLs/tokens."""
    # A streamed requests response wraps urllib3 ReadTimeoutError inside a
    # ConnectionError. DNS failures are similarly nested in MaxRetryError.
    pending, visited, types = [exc], set(), []
    while pending and len(visited) < 16:
        error = pending.pop()
        if not isinstance(error, BaseException) or id(error) in visited:
            continue
        visited.add(id(error))
        types.append(error)
        pending.extend(
            (error.__cause__, error.__context__, getattr(error, "reason", None))
        )
        pending.extend(
            value for value in error.args if isinstance(value, BaseException)
        )

    def has(*classes):
        return any(isinstance(error, classes) for error in types)

    if has(requests.exceptions.SSLError, urllib3_errors.SSLError):
        reason = "tls"
    elif has(requests.exceptions.ProxyError, urllib3_errors.ProxyError):
        reason = "proxy"
    elif has(urllib3_errors.NameResolutionError):
        reason = "dns"
    elif has(requests.exceptions.ConnectTimeout):
        reason = "connect_timeout"
    elif has(urllib3_errors.NewConnectionError):
        # urllib3's refused-connection error inherits ConnectTimeoutError too.
        reason = "connection"
    elif has(urllib3_errors.ConnectTimeoutError):
        reason = "connect_timeout"
    elif has(requests.exceptions.ReadTimeout, urllib3_errors.ReadTimeoutError):
        reason = "read_timeout"
    elif has(requests.exceptions.Timeout, TimeoutError):
        reason = "timeout"
    elif has(requests.exceptions.ChunkedEncodingError):
        reason = "incomplete"
    elif has(requests.exceptions.ConnectionError, ConnectionError):
        reason = "connection"
    else:
        reason = "request"
    return reason


def _transport_error(exc, context):
    if context not in _TRANSPORT_CONTEXTS:
        context = "Configured media server"
    return NativeStateError(f"{context}: {_TRANSPORT_REASONS[_transport_reason(exc)]}")


def _id(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise NativeStateError(
            "The media server returned an invalid account or item ID."
        )
    value = str(value)
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) or value == "None":
        raise NativeStateError(
            "The media server returned an invalid account or item ID."
        )
    return value


def _account_id(value):
    value = _id(value)
    compact = value.replace("-", "")
    return compact.lower() if re.fullmatch(r"[a-fA-F0-9]{32}", compact) else value


def _number(value, *, default=None):
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise NativeStateError(
            "The media server returned incomplete playback metadata."
        )
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+", value):
        raise NativeStateError(
            "The media server returned incomplete playback metadata."
        )
    value = int(value)
    if value < 0:
        raise NativeStateError(
            "The media server returned incomplete playback metadata."
        )
    return value


def _index(value):
    return None if value is None else _number(value)


def _provider(name, value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        return None
    text = str(value).strip().lower()
    if name == "imdb" and re.fullmatch(r"tt[0-9]+", text):
        return text
    if name in ("tmdb", "tvdb") and re.fullmatch(r"[0-9]+", text) and int(text) > 0:
        return str(int(text))
    return None


def _conflicting(observations):
    return any(len(values) > 1 for values in observations.values())


def _provider_values(observations):
    # No partial or arbitrary first-ID selection after a metadata conflict.
    return (
        {}
        if _conflicting(observations)
        else {name: next(iter(values)) for name, values in observations.items()}
    )


def _candidate_ids(observations):
    return {name: sorted(values) for name, values in sorted(observations.items())}


def _providers(values, *, observations=None):
    observations = {} if observations is None else observations
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise NativeStateError("The media server returned invalid provider metadata.")
    for key, value in values.items():
        name = str(key).lower()
        normalized = _provider(name, value)
        if normalized:
            observations.setdefault(name, set()).add(normalized)
    return _provider_values(observations)


def _plex_guids(row, kind, *, observations=None, series_observations=None):
    observations = {} if observations is None else observations
    series_observations = {} if series_observations is None else series_observations
    guids = row.get("Guid", [])
    if not isinstance(guids, list):
        raise NativeStateError("Plex returned invalid provider metadata.")
    values = [guid.get("id") for guid in guids if isinstance(guid, dict)]
    values.append(row.get("guid"))
    for value in values:
        if not isinstance(value, str):
            continue
        match = re.fullmatch(
            r"(?:com\.plexapp\.agents\.)?(imdb|tmdb|tvdb|themoviedb|thetvdb)://([^?#]+)(?:\?[^#]*)?",
            value,
        )
        if not match:
            continue
        name = {"themoviedb": "tmdb", "thetvdb": "tvdb"}.get(match[1], match[1])
        parts = match[2].split("/")
        target = (
            series_observations
            if kind == "episode" and len(parts) == 3
            else observations
        )
        if len(parts) not in (1, 3) or (len(parts) == 3 and kind != "episode"):
            continue
        normalized = _provider(name, parts[0])
        if normalized:
            target.setdefault(name, set()).add(normalized)
    return _provider_values(observations), _provider_values(series_observations)


def _multiple_versions(row, *, plex=False, parent=False):
    if (
        not plex
        and not parent
        and "MediaSources" not in row
        and "MediaSourceCount" not in row
    ):
        return True  # Version groups must be known before a destination write.
    media = row.get("Media" if plex else "MediaSources", [])
    if not isinstance(media, list) or len(media) > 1:
        return True
    if not plex and not parent and "MediaSources" in row and len(media) != 1:
        return True
    if not plex:
        count = row.get("MediaSourceCount")
        if count is not None and (
            _number(count) > 1 or (not parent and _number(count) != 1)
        ):
            return True
        if row.get("PrimaryVersionId") and str(row["PrimaryVersionId"]) != str(
            row.get("Id")
        ):
            return True
        if row.get("LocalAlternateVersions") or row.get("AlternateMediaSources"):
            return True
    return False


class _HTTP:
    def __init__(self, server):
        self.server = server
        self.base = (server.url or "").rstrip("/")
        try:
            parts = urlsplit(self.base)
        except ValueError:
            raise NativeStateError("Configure a valid media-server address.") from None
        if (
            url_error(self.base)
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise NativeStateError(
                "Configure a valid media-server address without embedded credentials."
            )
        self._session = guarded_session()

    def close(self):
        self._session.close()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def _request(self, method, path, *, params=None, headers=None, absolute=False):
        url = path if absolute else self.base + path
        context = (
            "Plex cloud sharing lookup"
            if absolute
            else {
                "plex": "Configured Plex server",
                "emby": "Configured Emby server",
                "jellyfin": "Configured Jellyfin server",
            }.get(self.server.server_type, "Configured media server")
        )
        # Retry only a failed idempotent read, once. A write is never replayed.
        for attempt in range(2 if method.upper() == "GET" else 1):
            try:
                with self._session.request(
                    method,
                    url,
                    params=params,
                    headers=headers or self.headers,
                    timeout=TIMEOUT,
                    allow_redirects=False,
                    stream=True,
                ) as response:
                    if not 200 <= response.status_code < 300:
                        raise NativeStateError(
                            f"{context}: HTTP {response.status_code}. Check this account's access before continuing."
                        )
                    body = bytearray()
                    for chunk in response.iter_content(65_536):
                        body.extend(chunk)
                        if len(body) > MAX_RESPONSE_BYTES:
                            raise NativeStateError(
                                "The media server response exceeded the migration safety limit."
                            )
                    return bytes(body)
            except NativeStateError:
                raise
            except requests.RequestException as exc:
                if (
                    attempt == 0
                    and method.upper() == "GET"
                    and _transport_reason(exc)
                    in {
                        "connect_timeout",
                        "read_timeout",
                        "connection",
                        "incomplete",
                    }
                ):
                    continue
                raise _transport_error(exc, context) from None
        raise NativeStateError("The media server returned an unreadable response.")

    def _json(self, method, path, **kwargs):
        body = self._request(method, path, **kwargs)
        if not body:
            return None
        try:
            return json.loads(body)
        except (ValueError, UnicodeError):
            raise NativeStateError(
                "The media server returned an unreadable response."
            ) from None


class PlexAccount(_HTTP):
    def __init__(self, user):
        super().__init__(user.server)
        try:
            remote_id = getattr(user, "remote_user_id", None)
            if (
                not isinstance(remote_id, (str, int))
                or isinstance(remote_id, bool)
                or not re.fullmatch(r"[1-9][0-9]*", str(remote_id))
            ):
                raise NativeStateError(
                    "Refresh Plex users in Wizarr to save this account's exact Plex ID before migrating."
                )
            self.headers = self._headers(self.server.api_key)
            machine = self._container(self._json("GET", "/")).get("machineIdentifier")
            self.ref = {"server_id": _id(machine), "user_id": str(remote_id)}
            token = self._user_token(str(remote_id), self.ref["server_id"])
            if not isinstance(token, str) or not token.strip():
                raise NativeStateError(
                    "Plex did not provide access for this exact account. Check its server sharing; no owner-account fallback was used."
                )
            self.headers = self._headers(token)
            verified = self._container(self._json("GET", "/")).get("machineIdentifier")
            if verified != self.ref["server_id"]:
                raise NativeStateError(
                    "The Plex server identity changed while checking user access."
                )
            self._series = {}
        except Exception:
            self.close()
            raise

    @staticmethod
    def _headers(token):
        return {
            "Accept": "application/json",
            "X-Plex-Token": token,
            "X-Plex-Client-Identifier": plexapi.X_PLEX_IDENTIFIER,
        }

    @staticmethod
    def _container(data):
        if not isinstance(data, dict) or not isinstance(
            data.get("MediaContainer"), dict
        ):
            raise NativeStateError("Plex returned an invalid library response.")
        return data["MediaContainer"]

    def _user_token(self, remote_id, machine):
        from app.services.media.plex import _get_plex_account

        cloud_step = "Plex cloud account lookup"
        try:
            account = _get_plex_account(self.server.api_key)
            if str(account.id) == remote_id:
                return (
                    self.server.api_key
                )  # Explicitly selected owner, never a fallback.
            cloud_step = "Plex cloud user list"
            matches = [
                member for member in account.users() if str(member.id) == remote_id
            ]
            if len(matches) != 1:
                raise NativeStateError(
                    "The exact Plex account is missing or ambiguous. Refresh users and check its server sharing."
                )
            member = matches[0]
            # Equivalent to MyPlexUser.get_token, without that method's raw exception logging.
            body = self._request(
                "GET",
                f"https://plex.tv/api/servers/{quote(machine, safe='')}/shared_servers",
                absolute=True,
                headers={
                    **self._headers(self.server.api_key),
                    "Accept": "application/xml",
                },
            )
            if b"<!DOCTYPE" in body.upper() or b"<!ENTITY" in body.upper():
                raise NativeStateError(
                    "Plex returned an invalid account-access response."
                )
            root = ElementTree.fromstring(body)  # noqa: S314 - DTD/entities refused above; bounded body.
            tokens = {
                item.get("accessToken")
                for item in root
                if item.get("userID") == remote_id and item.get("accessToken")
            }
            if len(tokens) == 1:
                return tokens.pop()
            if len(tokens) > 1:
                raise NativeStateError(
                    "Plex returned ambiguous credentials for this account."
                )
            if not getattr(member, "home", False) or getattr(
                member, "protected", False
            ):
                raise NativeStateError(
                    "Plex could not provide this user's server access. Protected Home accounts need working account access before migration; Wizarr does not collect their PIN."
                )
            cloud_step = "Plex cloud Home sign-in"
            switched = account.switchHomeUser(member)
            if str(switched.id) != remote_id:
                raise NativeStateError("Plex did not confirm the exact Home account.")
            cloud_step = "Plex cloud server access"
            resource = switched.resource(machine)
            if resource.clientIdentifier != machine:
                raise NativeStateError("Plex returned access to a different server.")
            return resource.accessToken
        except NativeStateError:
            raise
        except (requests.RequestException, ConnectionError, TimeoutError) as exc:
            raise _transport_error(exc, cloud_step) from None
        except Exception:
            raise NativeStateError(
                "Plex account access could not be verified. Check its sharing or Home-user access; no owner-account fallback was used."
            ) from None

    def _metadata(self, item_id):
        container = self._container(
            self._json(
                "GET",
                "/library/metadata/" + quote(_id(item_id), safe=""),
                params={"includeGuids": 1},
            )
        )
        rows = container.get("Metadata")
        if (
            not isinstance(rows, list)
            or len(rows) != 1
            or not isinstance(rows[0], dict)
            or str(rows[0].get("ratingKey")) != str(item_id)
        ):
            raise NativeStateError("Plex did not return the exact library item.")
        return rows[0]

    def _normalize(self, row, *, fresh=False):
        if not isinstance(row, dict) or row.get("type") not in ("movie", "episode"):
            raise NativeStateError("Plex returned an unsupported library item.")
        kind = row["type"]
        observed, series_observed = {}, {}
        providers, series = _plex_guids(
            row, kind, observations=observed, series_observations=series_observed
        )
        parent_edition = ""
        parent_unsupported = kind == "episode" and not row.get("grandparentRatingKey")
        if kind == "episode" and row.get("grandparentRatingKey"):
            parent_id = _id(row["grandparentRatingKey"])
            if fresh or parent_id not in self._series:
                parent = self._metadata(parent_id)
                if parent.get("type") != "show":
                    raise NativeStateError(
                        "Plex did not return the episode's exact series."
                    )
                parent_observed = {}
                parent_providers = _plex_guids(
                    parent, "show", observations=parent_observed
                )[0]
                self._series[parent_id] = {
                    "providers": parent_providers,
                    "observed": _candidate_ids(parent_observed),
                    "edition": str(parent.get("editionTitle") or "")[:200],
                    "unsupported": _multiple_versions(parent, plex=True, parent=True),
                }
            parent_edition = self._series[parent_id]["edition"]
            parent_unsupported = self._series[parent_id]["unsupported"]
            for name, values in self._series[parent_id]["observed"].items():
                series_observed.setdefault(name, set()).update(values)
            series = _provider_values(series_observed)
        conflict = _conflicting(observed) or _conflicting(series_observed)
        episode = _index(row.get("index")) if kind == "episode" else None
        return {
            "id": _id(row.get("ratingKey")),
            "title": str(row.get("title", ""))[:500],
            "kind": kind,
            "providers": {} if conflict else providers,
            "provider_candidates": _candidate_ids(observed) if conflict else {},
            "metadata_conflict": conflict,
            "series_providers": {} if conflict else series,
            "season": _index(row.get("parentIndex")) if kind == "episode" else None,
            "episode": episode,
            "watched": _number(row.get("viewCount"), default=0) > 0,
            "progress_ms": _number(row.get("viewOffset"), default=0),
            "playing": False,
            "edition": str(row.get("editionTitle") or parent_edition)[:200],
            "unsupported": bool(row.get("editionTitle") or parent_edition)
            or parent_unsupported
            or _multiple_versions(row, plex=True),
            "multi_episode": row.get("indexEnd") is not None
            and _number(row["indexEnd"]) != episode,
        }

    def snapshot(self):
        sections = self._container(self._json("GET", "/library/sections")).get(
            "Directory", []
        )
        if not isinstance(sections, list):
            raise NativeStateError("Plex returned an invalid library list.")
        result, seen = [], set()
        for section in sections:
            if not isinstance(section, dict) or section.get("type") not in (
                "movie",
                "show",
            ):
                continue
            start, total = 0, None
            while True:
                params = {
                    "type": 1 if section["type"] == "movie" else 4,
                    "includeGuids": 1,
                    "X-Plex-Container-Start": start,
                    "X-Plex-Container-Size": PAGE_SIZE,
                }
                data = self._container(
                    self._json(
                        "GET",
                        f"/library/sections/{quote(_id(section.get('key')), safe='')}/all",
                        params=params,
                    )
                )
                rows = data.get("Metadata", [])
                if not isinstance(rows, list) or len(rows) > PAGE_SIZE:
                    raise NativeStateError("Plex returned an invalid library page.")
                if "totalSize" in data:
                    current_total = _number(data["totalSize"])
                    if total is not None and total != current_total:
                        raise NativeStateError(
                            "The Plex library changed during scanning. Preview the migration again."
                        )
                    total = current_total
                for row in rows:
                    item = self._normalize(row)
                    if item["id"] in seen:
                        raise NativeStateError(
                            "Plex repeated an item while paging. Preview the migration again."
                        )
                    seen.add(item["id"])
                    result.append(item)
                    if len(result) > MAX_ITEMS:
                        raise NativeStateError(
                            "The library exceeds the migration item limit."
                        )
                start += len(rows)
                if total is not None and start >= total:
                    if start != total:
                        raise NativeStateError(
                            "Plex returned an inconsistent library count."
                        )
                    break
                if not rows or (total is None and len(rows) < PAGE_SIZE):
                    if total is not None and start < total:
                        raise NativeStateError(
                            "Plex returned an incomplete library scan."
                        )
                    break
        return result

    def item_state(self, item_id):
        return self._normalize(self._metadata(item_id), fresh=True)

    def is_watched(self, item_id):
        return self.item_state(item_id)["watched"]

    def mark_watched(self, _item_id):
        raise NativeStateError(
            "Native migration only reads Plex; it never changes Plex history."
        )


class MediaBrowserAccount(_HTTP):
    def __init__(self, user):
        super().__init__(user.server)
        try:
            user_id = _account_id(getattr(user, "remote_user_id", None) or user.token)
            self.headers = media_browser_auth_headers(self.server.api_key)
            info = self._json("GET", "/System/Info")
            if not isinstance(info, dict):
                raise NativeStateError(
                    "The destination server returned invalid identity information."
                )
            self.ref = {"server_id": _id(info.get("Id")), "user_id": user_id}
            account = self._json("GET", "/Users/" + quote(user_id, safe=""))
            if (
                not isinstance(account, dict)
                or _account_id(account.get("Id")) != user_id
                or not isinstance(account.get("Policy", {}), dict)
                or account.get("Policy", {}).get("IsDisabled") is True
            ):
                raise NativeStateError(
                    "The exact destination user is unavailable or disabled."
                )
            self._series = {}
        except Exception:
            self.close()
            raise

    def _item(self, item_id):
        data = self._json(
            "GET",
            f"/Users/{quote(self.ref['user_id'], safe='')}/Items/{quote(_id(item_id), safe='')}",
            params={
                "Fields": ITEM_FIELDS[self.server.server_type],
                "EnableUserData": "true",
            },
        )
        if not isinstance(data, dict) or _id(data.get("Id")) != str(item_id):
            raise NativeStateError(
                "The destination did not return the exact library item."
            )
        return data

    def _playing(self):
        rows = self._json("GET", "/Sessions")
        if not isinstance(rows, list):
            raise NativeStateError(
                "Active playback could not be checked. No watched-state changes were made."
            )
        active = set()
        for row in rows:
            if not isinstance(row, dict):
                raise NativeStateError(
                    "The destination returned invalid playback-session data."
                )
            members = [row.get("UserId")]
            additional = row.get("AdditionalUsers", [])
            if not isinstance(additional, list):
                raise NativeStateError(
                    "The destination returned invalid playback-session data."
                )
            members.extend(
                member.get("UserId")
                for member in additional
                if isinstance(member, dict)
            )
            if not any(
                value and _account_id(value) == self.ref["user_id"] for value in members
            ):
                continue
            item = row.get("NowPlayingItem")
            if item is not None:
                if not isinstance(item, dict):
                    raise NativeStateError(
                        "Active playback could not be verified for this user."
                    )
                active.add(_id(item.get("Id")))
        return active

    def _normalize(self, row, playing, *, fresh=False):
        if not isinstance(row, dict) or row.get("Type") not in ("Movie", "Episode"):
            raise NativeStateError(
                "The destination returned an unsupported library item."
            )
        user_data = row.get("UserData")
        if not isinstance(user_data, dict) or type(user_data.get("Played")) is not bool:
            raise NativeStateError(
                "The destination did not return this user's watched state."
            )
        series = {}
        observed, series_observed = {}, {}
        providers = _providers(row.get("ProviderIds"), observations=observed)
        parent_edition = ""
        kind = row["Type"].lower()
        parent_unsupported = kind == "episode" and not row.get("SeriesId")
        if kind == "episode" and row.get("SeriesId"):
            parent_id = _id(row["SeriesId"])
            if fresh or parent_id not in self._series:
                parent = self._item(parent_id)
                if parent.get("Type") != "Series":
                    raise NativeStateError(
                        "The destination did not return the episode's exact series."
                    )
                parent_observed = {}
                parent_providers = _providers(
                    parent.get("ProviderIds"), observations=parent_observed
                )
                self._series[parent_id] = {
                    "providers": parent_providers,
                    "observed": _candidate_ids(parent_observed),
                    "edition": str(parent.get("EditionName") or "")[:200],
                    "unsupported": _multiple_versions(parent, parent=True),
                }
            series = self._series[parent_id]["providers"]
            series_observed = {
                name: set(values)
                for name, values in self._series[parent_id]["observed"].items()
            }
            parent_edition = self._series[parent_id]["edition"]
            parent_unsupported = self._series[parent_id]["unsupported"]
        conflict = _conflicting(observed) or _conflicting(series_observed)
        item_id = _id(row.get("Id"))
        episode = _index(row.get("IndexNumber")) if kind == "episode" else None
        ticks = _number(user_data.get("PlaybackPositionTicks"))
        return {
            "id": item_id,
            "title": str(row.get("Name", ""))[:500],
            "kind": kind,
            "providers": {} if conflict else providers,
            "provider_candidates": _candidate_ids(observed) if conflict else {},
            "metadata_conflict": conflict,
            "series_providers": {} if conflict else series,
            "season": _index(row.get("ParentIndexNumber"))
            if kind == "episode"
            else None,
            "episode": episode,
            "watched": user_data["Played"],
            "progress_ms": (ticks + 9999) // 10000,
            "playing": item_id in playing,
            "edition": str(row.get("EditionName") or parent_edition)[:200],
            "unsupported": bool(row.get("EditionName") or parent_edition)
            or parent_unsupported
            or _multiple_versions(row),
            "multi_episode": row.get("IndexNumberEnd") is not None
            and _number(row["IndexNumberEnd"]) != episode,
        }

    def snapshot(self):
        result, seen, start, total = [], set(), 0, None
        playing = self._playing()
        while True:
            data = self._json(
                "GET",
                f"/Users/{quote(self.ref['user_id'], safe='')}/Items",
                params={
                    "Recursive": "true",
                    "IncludeItemTypes": "Movie,Episode",
                    "EnableUserData": "true",
                    "Fields": ITEM_FIELDS[self.server.server_type],
                    "StartIndex": start,
                    "Limit": PAGE_SIZE,
                    "SortBy": "SortName",
                    "SortOrder": "Ascending",
                },
            )
            if not isinstance(data, dict) or not isinstance(data.get("Items"), list):
                raise NativeStateError(
                    "The destination returned an invalid library page."
                )
            current_total = _number(data.get("TotalRecordCount"))
            if total is not None and current_total != total:
                raise NativeStateError(
                    "The destination library changed during scanning. Preview again."
                )
            total = current_total
            if total > MAX_ITEMS or len(data["Items"]) > PAGE_SIZE:
                raise NativeStateError(
                    "The destination library exceeds the migration scan limit."
                )
            for row in data["Items"]:
                item = self._normalize(row, playing)
                if item["id"] in seen:
                    raise NativeStateError(
                        "The destination repeated an item while paging. Preview again."
                    )
                seen.add(item["id"])
                result.append(item)
            start += len(data["Items"])
            if start == total:
                return result
            if not data["Items"] or start > total:
                raise NativeStateError(
                    "The destination returned an incomplete library scan."
                )

    def item_state(self, item_id):
        return self._normalize(self._item(item_id), self._playing(), fresh=True)

    def is_watched(self, item_id):
        return self.item_state(item_id)["watched"]

    def mark_watched(self, item_id):
        self._request(
            "POST",
            f"/Users/{quote(self.ref['user_id'], safe='')}/PlayedItems/{quote(_id(item_id), safe='')}",
        )


def open_account(user):
    """Open only the exact account represented by a stored media-user binding."""
    if not user or not user.server or user.is_disabled:
        raise NativeStateError(
            "Select an available media-server account before migrating."
        )
    if not user.server.api_key:
        raise NativeStateError(
            "The media-server administrator connection is not configured."
        )
    if user.server.server_type == "plex":
        return PlexAccount(user)
    if user.server.server_type in ("emby", "jellyfin"):
        return MediaBrowserAccount(user)
    raise NativeStateError(
        "Native watched-state migration supports Plex, Emby and Jellyfin accounts."
    )


# Only these fixed application messages may be persisted or shown as diagnostics.
_SAFE_ERROR_MESSAGES = frozenset(
    {
        "Active playback could not be checked. No watched-state changes were made.",
        "Active playback could not be verified for this user.",
        "An item has conflicting provider IDs. Review its metadata first.",
        "Configure a valid media-server address without embedded credentials.",
        "Configure a valid media-server address.",
        "Native migration only reads Plex; it never changes Plex history.",
        "Native watched-state migration supports Plex, Emby and Jellyfin accounts.",
        "Plex account access could not be verified. Check its sharing or Home-user access; no owner-account fallback was used.",
        "Plex could not provide this user's server access. Protected Home accounts need working account access before migration; Wizarr does not collect their PIN.",
        "Plex did not confirm the exact Home account.",
        "Plex did not provide access for this exact account. Check its server sharing; no owner-account fallback was used.",
        "Plex did not return the episode's exact series.",
        "Plex did not return the exact library item.",
        "Plex repeated an item while paging. Preview the migration again.",
        "Plex returned access to a different server.",
        "Plex returned ambiguous credentials for this account.",
        "Plex returned an incomplete library scan.",
        "Plex returned an inconsistent library count.",
        "Plex returned an invalid account-access response.",
        "Plex returned an invalid library list.",
        "Plex returned an invalid library page.",
        "Plex returned an invalid library response.",
        "Plex returned an unsupported library item.",
        "Plex returned conflicting provider IDs for an item.",
        "Plex returned conflicting series metadata.",
        "Plex returned invalid provider metadata.",
        "Refresh Plex users in Wizarr to save this account's exact Plex ID before migrating.",
        "Select an available media-server account before migrating.",
        "The Plex library changed during scanning. Preview the migration again.",
        "The Plex server identity changed while checking user access.",
        "The destination did not return the episode's exact series.",
        "The destination did not return the exact library item.",
        "The destination did not return this user's watched state.",
        "The destination library changed during scanning. Preview again.",
        "The destination library exceeds the migration scan limit.",
        "The destination repeated an item while paging. Preview again.",
        "The destination returned an incomplete library scan.",
        "The destination returned an invalid library page.",
        "The destination returned an unsupported library item.",
        "The destination returned invalid playback-session data.",
        "The destination server returned invalid identity information.",
        "The exact Plex account is missing or ambiguous. Refresh users and check its server sharing.",
        "The exact destination user is unavailable or disabled.",
        "The library exceeds the migration item limit.",
        "The media server could not be reached. Check its connection and retry the status check.",
        "The media server response exceeded the migration safety limit.",
        "The media server returned an invalid account or item ID.",
        "The media server returned an unreadable response.",
        "The media server returned incomplete playback metadata.",
        "The media server returned invalid provider metadata.",
        "The media-server administrator connection is not configured.",
    }
)


def safe_error_message(exc):
    """Expose controlled diagnostics without trusting arbitrary exception text."""
    if type(exc) is NativeStateError:
        message = str(exc)
        if message in _SAFE_TRANSPORT_MESSAGES:
            return message
        context, separator, remainder = message.partition(": ")
        if (
            separator
            and context in _TRANSPORT_CONTEXTS
            and re.fullmatch(
                r"HTTP [1-5][0-9]{2}\. Check this account's access before continuing\.",
                remainder,
            )
        ):
            return message
        if message in _SAFE_ERROR_MESSAGES or re.fullmatch(
            r"The media server returned HTTP [1-5][0-9]{2}\. Check this account's access before continuing\.",
            message,
        ):
            return message
    return (
        "The media server could not finish this step. "
        "Check its connection and account access, then try again."
    )
