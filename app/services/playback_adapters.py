"""Bidirectional playback writes, isolated from the additive migration API.

The inherited readers paginate with exact account credentials, normalize
provider IDs and reject ambiguous editions. Every mutation requires a fresh
comparison and a separate readback. A failed verification is never retried here.
"""

from datetime import datetime

import requests

from app.services import native_media_state as media
from app.services.native_matching import fingerprint, protected
from app.services.native_media_state import NativeStateError


def _same_item(left, right):
    return (
        left["id"] == right["id"]
        and fingerprint(left) == fingerprint(right)
        and left["duration_ms"] == right["duration_ms"]
    )


class _VerifiedWrites:
    supports_resume = True
    report_progress = None
    _read_count = 0

    def _scanned(self):
        if self.report_progress is not None:
            self._read_count += 1
            self.report_progress(self._read_count)

    def apply(self, expected: dict, watched: bool, progress_ms: int) -> dict:
        """Return the observed state only when the exact item reflects the write."""
        if (
            type(watched) is not bool
            or type(progress_ms) is not int
            or progress_ms < 0
            or (watched and progress_ms)
            or protected(expected)
            or expected["playing"]
        ):
            raise NativeStateError("Playback change is not safe for this item.")

        self._verify_binding()
        current = self.item_state(expected["id"])
        if (
            not _same_item(current, expected)
            or current["playing"]
            or current["watched"] != expected["watched"]
            or current["progress_ms"] != expected["progress_ms"]
            or current["last_played"] != expected["last_played"]
        ):
            raise NativeStateError("Playback changed before the update.")

        if (current["watched"], current["progress_ms"]) == (watched, progress_ms):
            return current
        if current["watched"] and current["progress_ms"]:
            raise NativeStateError("A partial rewatch must be reviewed.")
        if progress_ms:
            if current["watched"] or progress_ms >= (current["duration_ms"] or 0):
                raise NativeStateError("Cannot verify the requested resume position.")
            self._resume(current["id"], progress_ms)
        elif watched != current["watched"]:
            self._set_watched(current["id"], watched)
        else:
            raise NativeStateError("Clearing a partial watch requires review.")

        after = self.item_state(current["id"])
        if (
            not _same_item(after, current)
            or after["playing"]
            or after["watched"] != watched
            or after["progress_ms"] != progress_ms
        ):
            raise NativeStateError("The server did not confirm the playback change.")
        return after

    def _progress_request(self, method, path, **kwargs):
        # The migration transport retries GETs. Plex's legacy progress endpoint
        # mutates state with a GET, so use a single guarded request here.
        try:
            with self._session.request(
                method,
                self.base + path,
                headers=self.headers,
                allow_redirects=False,
                timeout=media.TIMEOUT,
                stream=True,
                **kwargs,
            ) as response:
                if response.status_code not in (200, 204):
                    raise NativeStateError("The server rejected the position update.")
        except requests.RequestException:
            raise NativeStateError("Could not confirm the position update.") from None


class _Plex(_VerifiedWrites, media.PlexAccount):
    def _user_token(self, remote_id, machine):
        token = super()._user_token(remote_id, machine)
        if token == self.server.api_key:
            raise NativeStateError(
                "The Plex owner cannot participate in playback sync."
            )
        return token

    def _verify_binding(self):
        machine = self._container(self._json("GET", "/")).get("machineIdentifier")
        if machine != self.ref["server_id"]:
            raise NativeStateError("Plex server identity changed.")

    def _playing(self):
        # /status/sessions is admin-only. Use the owner's header for just this
        # read and protect the item even when the session hides the viewer ID.
        data = self._container(
            self._json(
                "GET", "/status/sessions", headers=self._headers(self.server.api_key)
            )
        )
        rows = data.get("Metadata", [])
        if not isinstance(rows, list) or media._number(data.get("size")) != len(rows):
            raise NativeStateError("Plex did not confirm current playback.")
        active = set()
        for row in rows:
            if not isinstance(row, dict):
                raise NativeStateError("Invalid Plex session.")
            if row.get("type") in ("movie", "episode", None):
                active.add(media._id(row.get("ratingKey")))
        return active

    def _normalize(self, row, *, fresh=False):
        if not fresh:
            self._scanned()
        item = super()._normalize(row, fresh=fresh)
        item["duration_ms"] = media._number(row.get("duration"), default=0) or None
        item["last_played"] = media._number(row.get("lastViewedAt"), default=0) or None
        return item

    def snapshot(self):
        items = super().snapshot()
        playing = self._playing()
        for item in items:
            item["playing"] = item["id"] in playing
        return items

    def item_state(self, item_id):
        item = super().item_state(item_id)
        item["playing"] = item["id"] in self._playing()
        return item

    def _set_watched(self, item_id, watched):
        self._request(
            "PUT",
            "/:/scrobble" if watched else "/:/unscrobble",
            params={"key": item_id, "identifier": "com.plexapp.plugins.library"},
        )

    def _resume(self, item_id, progress_ms):
        self._progress_request(
            "GET",
            "/:/progress",
            params={
                "key": item_id,
                "identifier": "com.plexapp.plugins.library",
                "time": progress_ms,
                "state": "stopped",
            },
        )


def _played_at(value):
    if isinstance(value, str):
        try:
            date = datetime.fromisoformat(value)
            if date.tzinfo is not None:
                return int(date.timestamp())
        except (ValueError, OverflowError, OSError):
            pass
    return None


class _MediaBrowser(_VerifiedWrites, media.MediaBrowserAccount):
    def _verify_binding(self):
        info = self._json("GET", "/System/Info")
        user = self._json("GET", f"/Users/{self.ref['user_id']}")
        if (
            not isinstance(info, dict)
            or info.get("Id") != self.ref["server_id"]
            or not isinstance(user, dict)
            or media._account_id(user.get("Id")) != self.ref["user_id"]
            or not isinstance(user.get("Policy"), dict)
            or user["Policy"].get("IsDisabled") is not False
            or user["Policy"].get("IsAdministrator") is not False
        ):
            raise NativeStateError("The media server or user is no longer available.")

    def _normalize(self, row, playing, *, fresh=False):
        if not fresh:
            self._scanned()
        item = super()._normalize(row, playing, fresh=fresh)
        item["duration_ms"] = (
            media._number(row.get("RunTimeTicks"), default=0) // 10000 or None
        )
        item["last_played"] = _played_at(row["UserData"].get("LastPlayedDate"))
        if fresh:
            # Emby accepts a full UserItemDataDto. Keep the exact user's
            # original flags in memory only, and only for the current item.
            self._current_data = row["UserData"]
        return item

    def _set_watched(self, item_id, watched):
        self._request(
            "POST" if watched else "DELETE",
            f"/Users/{self.ref['user_id']}/PlayedItems/{item_id}",
        )

    def _resume(self, item_id, progress_ms):
        ticks = progress_ms * 10000
        if self.server.server_type == "jellyfin":
            # The modern endpoint accepts a partial UpdateUserItemDataDto.
            self._progress_request(
                "POST",
                f"/UserItems/{item_id}/UserData",
                params={"userId": self.ref["user_id"]},
                json={"PlaybackPositionTicks": ticks},
            )
            return
        # Emby accepts a replacement DTO. Preserve rating, likes and play count.
        data = self._current_data.copy()
        if (
            type(data.get("IsFavorite")) is not bool
            or type(data.get("PlayCount")) is not int
            or str(data.get("ItemId") or item_id) != item_id
        ):
            raise NativeStateError("Cannot preserve this user's Emby item data.")
        data["PlaybackPositionTicks"] = ticks
        self._progress_request(
            "POST", f"/Users/{self.ref['user_id']}/Items/{item_id}/UserData", json=data
        )


def open_account(user):
    """Require a known remote account ID and reject stale server bindings."""
    if (
        not user
        or not user.server
        or user.is_disabled
        or getattr(user, "is_admin", False)
        or not user.server.api_key
    ):
        raise NativeStateError("Choose an active, configured media account.")
    platform = user.server.server_type
    remote = media._id(getattr(user, "remote_user_id", None))
    if platform == "plex":
        account = _Plex(user)
    elif platform in ("emby", "jellyfin"):
        if media._account_id(remote) != media._account_id(user.token):
            raise NativeStateError("The account identifier changed. Refresh users.")
        account = _MediaBrowser(user)
    else:
        raise NativeStateError("This platform cannot synchronize playback.")
    try:
        if (
            getattr(user, "remote_server_id", None)
            and user.remote_server_id != account.ref["server_id"]
        ):
            raise NativeStateError("The server identifier changed. Refresh users.")
        if isinstance(account, _MediaBrowser):
            account._verify_binding()
        return account
    except Exception:
        account.close()
        raise
