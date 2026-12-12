"""Exercise the guarded HTTP boundary without contacting a media server."""

import json
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
import requests

from app.services import playback_adapters as sync
from tests.test_native_media_state import ADMIN, CHILD, account, movie

PLATFORMS = ["plex", "jellyfin", "emby"]


class Library:
    def __init__(self, platform):
        self.platform = platform
        self.user = account("https://home.test", platform, "42")
        self.user.remote_server_id = self.machine = "server"
        self.writes = []
        self.active = self.watched = self.admin = False
        self.offset = 0
        self.failure = None
        self.provider = "12"

    def request(self, method, url, **kwargs):
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == sync.media.TIMEOUT
        path = urlsplit(url).path
        headers = kwargs["headers"]
        if url == "https://plex.tv/api/servers/server/shared_servers":
            assert headers["X-Plex-Token"] == ADMIN
            body = f'<MediaContainer><SharedServer userID="42" accessToken="{CHILD}"/></MediaContainer>'.encode()
        else:
            assert url.startswith("https://home.test/")
            params = kwargs.get("params")
            if self.platform == "plex":
                if path == "/status/sessions":
                    assert headers["X-Plex-Token"] == ADMIN
                elif path != "/":
                    assert headers["X-Plex-Token"] == CHILD
            else:
                assert headers["X-Emby-Token"] == ADMIN
            if method != "GET" or path == "/:/progress":
                self.writes.append((method, path, params, kwargs.get("json")))
                if self.failure == "timeout":
                    raise requests.ReadTimeout("SECRET-REQUEST-DATA")
                if self.failure != "ignored":
                    self._write(method, path, params, kwargs.get("json"))
                body = b""
            else:
                body = json.dumps(self._read(path)).encode()
        response = requests.Response()
        response.status_code = 200
        response._content = body
        response._content_consumed = True
        return response

    def _read(self, path):
        if self.platform == "plex":
            item = {
                "ratingKey": "123",
                "Guid": [{"id": f"tmdb://{self.provider}"}],
                "type": "movie",
                "Media": [{"id": "1"}],
                "duration": 3600000,
                "lastViewedAt": 1735689600,
                "viewCount": int(self.watched),
                "viewOffset": self.offset,
            }
            data = {
                "/": {"machineIdentifier": self.machine},
                "/library/sections": {"Directory": [{"key": "1", "type": "movie"}]},
                "/library/sections/1/all": {"Metadata": [item], "totalSize": 1},
                "/library/metadata/123": {"Metadata": [item]},
                "/status/sessions": {
                    "size": int(self.active),
                    "Metadata": [item] if self.active else [],
                },
            }
            return {"MediaContainer": data[path]}
        item = movie(
            "123",
            played=self.watched,
            ticks=self.offset * 10000,
            RunTimeTicks=3600000 * 10000,
            ProviderIds={"Tmdb": self.provider},
        )
        item["UserData"].update(
            LastPlayedDate="2025-01-01T00:00:00Z", IsFavorite=True, PlayCount=2
        )
        return {
            "/System/Info": {"Id": self.machine},
            "/Users/42": {
                "Id": "42",
                "Policy": {"IsDisabled": False, "IsAdministrator": self.admin},
            },
            "/Users/42/Items": {"Items": [item], "TotalRecordCount": 1},
            "/Users/42/Items/123": item,
            "/Sessions": [
                {
                    "UserId": "67",
                    "AdditionalUsers": [{"UserId": "42"}],
                    "NowPlayingItem": {"Id": "123"},
                }
            ]
            if self.active
            else [],
        }[path]

    def _write(self, method, path, params, data):
        if self.platform == "plex":
            assert (
                params["key"] == "123"
                and params["identifier"] == "com.plexapp.plugins.library"
            )
            if path == "/:/progress":
                assert method == "GET" and params["state"] == "stopped"
                self.offset = params["time"]
                return
            assert method == "PUT" and path in ("/:/scrobble", "/:/unscrobble")
            self.watched = path == "/:/scrobble"
        elif path.endswith("/UserData"):
            assert method == "POST"
            if self.platform == "emby":
                assert path == "/Users/42/Items/123/UserData"
                assert data["IsFavorite"] is True and data["PlayCount"] == 2
            else:
                assert path == "/UserItems/123/UserData" and params == {"userId": "42"}
                assert set(data) == {"PlaybackPositionTicks"}
            self.offset = data["PlaybackPositionTicks"] // 10000
            return
        else:
            assert path == "/Users/42/PlayedItems/123" and method in ("POST", "DELETE")
            self.watched = method == "POST"
        self.offset = 0


@pytest.fixture(params=PLATFORMS)
def library(request, monkeypatch):
    lib = Library(request.param)
    owner = SimpleNamespace(id=99, users=lambda: [SimpleNamespace(id=42)])
    monkeypatch.setattr("app.services.media.plex._get_plex_account", lambda _key: owner)
    monkeypatch.setattr(requests.Session, "request", lib.request)
    return lib


def test_exact_user_watched_completion_reset_and_resume(library):
    with sync.open_account(library.user) as adapter:
        assert adapter.ref == {"server_id": "server", "user_id": "42"}
        (item,) = adapter.snapshot()
        assert item["duration_ms"] == 3600000 and item["last_played"] == 1735689600
        resumed = adapter.apply(item, False, 800000)
        assert resumed["progress_ms"] == 800000
        completed = adapter.apply(resumed, True, 0)
        assert completed["watched"] and completed["progress_ms"] == 0
        reset = adapter.apply(completed, False, 0)
        assert reset["watched"] is False and reset["progress_ms"] == 0
        assert adapter.apply(reset, False, 0) == reset
        assert len(library.writes) == 3


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("offset", 50000),
        ("active", True),
        ("provider", "99"),
        ("machine", "replacement"),
    ],
)
def test_do_not_overwrite_live_changes(library, field, value):
    with sync.open_account(library.user) as adapter:
        (item,) = adapter.snapshot()
        setattr(library, field, value)
        with pytest.raises(sync.NativeStateError):
            adapter.apply(item, True, 0)
        assert not library.writes


@pytest.mark.parametrize("failure", ["ignored", "timeout"])
def test_unverified_progress_write_never_retried(library, failure):
    with sync.open_account(library.user) as adapter:
        (item,) = adapter.snapshot()
        library.failure = failure
        with pytest.raises(sync.NativeStateError) as error:
            adapter.apply(item, False, 900000)
        assert "SECRET" not in str(error.value)
        assert len(library.writes) == 1


def test_reject_owner_and_admin(library):
    library.admin = True
    if library.platform == "plex":
        library.user.remote_user_id = "99"
    with pytest.raises(sync.NativeStateError):
        sync.open_account(library.user)
    assert not library.writes


def test_reject_changed_binding(library):
    library.user.remote_server_id = "different"
    with pytest.raises(sync.NativeStateError):
        sync.open_account(library.user)
    library.user.remote_server_id = library.machine
    library.user.remote_user_id = None
    with pytest.raises(sync.NativeStateError):
        sync.open_account(library.user)


def test_reject_reset_of_rewatch(library):
    library.watched = True
    library.offset = 75000
    with sync.open_account(library.user) as adapter:
        (item,) = adapter.snapshot()
        with pytest.raises(sync.NativeStateError):
            adapter.apply(item, False, 0)
        assert not library.writes


def test_snapshot_and_fresh_time_units_match(library, monkeypatch):
    read = library._read

    def with_progress(path):
        data = read(path)
        if library.platform == "plex":
            if path in ("/library/sections/1/all", "/library/metadata/123"):
                item = data["MediaContainer"]["Metadata"][0]
                item.update(duration="3612007", viewOffset="45123")
        elif path in ("/Users/42/Items", "/Users/42/Items/123"):
            item = data["Items"][0] if "Items" in data else data
            item["RunTimeTicks"] = 36120070000
            item["UserData"]["PlaybackPositionTicks"] = 451220001
        return data

    monkeypatch.setattr(library, "_read", with_progress)
    with sync.open_account(library.user) as adapter:
        (item,) = adapter.snapshot()
        assert item == adapter.item_state("123")
        assert item["duration_ms"] == 3612007
        assert item["progress_ms"] == 45123


def test_invalid_target_position_rejected(library):
    with sync.open_account(library.user) as adapter:
        (item,) = adapter.snapshot()
        for ms in (-1, 3600000, 3600001):
            with pytest.raises(sync.NativeStateError):
                adapter.apply(item, False, ms)
        assert not library.writes
