"""Native adapters use exact user-scoped requests against fake media HTTP servers."""

import json
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from app.services import native_media_state as media

ADMIN = "TEST-ADMIN-SECRET"
CHILD = "TEST-USER-SECRET"


@contextmanager
def wire(router):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.handle_request()

        def do_POST(self):
            self.handle_request()

        def handle_request(self):
            parsed = urlsplit(self.path)
            query = parse_qs(parsed.query)
            headers = dict(self.headers)
            requests.append((self.command, parsed.path, query, headers))
            status, value = router(self.command, parsed.path, query, headers)
            body = value if isinstance(value, bytes) else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def account(url, kind="emby", remote="user-42"):
    return SimpleNamespace(
        remote_user_id=remote,
        token=remote,
        is_disabled=False,
        server=SimpleNamespace(url=url, server_type=kind, api_key=ADMIN),
    )


def movie(item_id="film-1", played=False, ticks=0, **extra):
    return {
        "Id": item_id,
        "Name": "Synthetic Film",
        "Type": "Movie",
        "MediaSources": [{"Id": item_id}],
        "ProviderIds": {"Tmdb": "0012", "Imdb": "TT1234567"},
        "UserData": {"Played": played, "PlaybackPositionTicks": ticks},
        **extra,
    }


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_destination_snapshot_paginated_exact_user_and_verified_write(
    kind, monkeypatch
):
    monkeypatch.setattr(media, "PAGE_SIZE", 1)
    played = False

    def router(method, path, query, headers):
        nonlocal played
        assert headers["X-Emby-Token"] == ADMIN
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42", "Policy": {"IsDisabled": False}}
        if path == "/Sessions":
            return 200, [{"UserId": "other-user", "NowPlayingItem": {"Id": "film-1"}}]
        if path == "/Users/user-42/Items":
            assert query["EnableUserData"] == ["true"]
            assert query["Fields"] == [
                "ProviderIds,MediaSources,AlternateMediaSources,SeriesId"
                if kind == "emby"
                else "ProviderIds,MediaSources,MediaSourceCount"
            ]
            index = int(query["StartIndex"][0])
            return 200, {"Items": [movie(f"film-{index + 1}")], "TotalRecordCount": 2}
        if path == "/Users/user-42/Items/film-1":
            return 200, movie(played=played)
        if path == "/Users/user-42/PlayedItems/film-1" and method == "POST":
            assert "DatePlayed" not in query
            played = True
            return 200, {"Played": True}
        return 404, {}

    with (
        wire(router) as (url, requests),
        media.open_account(account(url, kind)) as adapter,
    ):
        assert adapter.ref == {"server_id": "server-uuid", "user_id": "user-42"}
        items = adapter.snapshot()
        assert [item["id"] for item in items] == ["film-1", "film-2"]
        assert items[0]["providers"] == {"tmdb": "12", "imdb": "tt1234567"}
        assert items[0]["watched"] is False and items[0]["playing"] is False
        assert adapter.is_watched("film-1") is False
        adapter.mark_watched("film-1")
        assert adapter.is_watched("film-1") is True
        assert [request[:2] for request in requests if request[0] != "GET"] == [
            ("POST", "/Users/user-42/PlayedItems/film-1")
        ]


def test_destination_episode_series_resume_and_additional_user_playback():
    episode = {
        "Id": "ep-1",
        "Type": "Episode",
        "Name": "Synthetic Episode",
        "SeriesId": "series-1",
        "ProviderIds": {"Tvdb": "567"},
        "IndexNumber": 2,
        "ParentIndexNumber": 1,
        "IndexNumberEnd": 3,
        "UserData": {"Played": False, "PlaybackPositionTicks": 1},
    }

    def router(_method, path, _query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42"}
        if path == "/Sessions":
            return 200, [
                {
                    "UserId": "other",
                    "AdditionalUsers": [{"UserId": "user-42"}],
                    "NowPlayingItem": {"Id": "ep-1"},
                }
            ]
        if path.endswith("/Items/series-1"):
            return 200, {
                "Id": "series-1",
                "Type": "Series",
                "ProviderIds": {"Tvdb": "123", "Tmdb": "45"},
            }
        if path.endswith("/Items/ep-1"):
            return 200, episode
        return 404, {}

    with wire(router) as (url, requests), media.open_account(account(url)) as adapter:
        item = adapter.item_state("ep-1")
        assert item["providers"] == {"tvdb": "567"}
        assert item["series_providers"] == {"tvdb": "123", "tmdb": "45"}
        assert item["season"] == 1 and item["episode"] == 2
        assert item["progress_ms"] == 1 and item["playing"] is True
        assert item["multi_episode"] is True
        assert all(request[0] == "GET" for request in requests)


@pytest.mark.parametrize(
    "extra",
    [
        {"MediaSources": [{"Id": "a"}, {"Id": "b"}]},
        {"MediaSourceCount": 2},
        {"MediaSourceCount": 0},
        {"MediaSources": []},
        {"PrimaryVersionId": "other-version"},
        {"EditionName": "Extended"},
        {"LocalAlternateVersions": [{"Id": "b"}]},
    ],
)
def test_destination_alternate_versions_and_editions_are_unsupported(extra):
    def router(_method, path, _query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42"}
        if path == "/Sessions":
            return 200, []
        return 200, movie(**extra)

    with wire(router) as (url, _requests), media.open_account(account(url)) as adapter:
        assert adapter.item_state("film-1")["unsupported"] is True


@pytest.mark.parametrize(
    "problem",
    ["wrong_user", "wrong_item", "missing_userdata", "session_failure", "redirect"],
)
def test_destination_errors_fail_closed_without_sensitive_responses(problem):
    def router(_method, path, _query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "wrong-user" if problem == "wrong_user" else "user-42"}
        if path == "/Sessions":
            return (
                (500, {"secret": ADMIN}) if problem == "session_failure" else (200, [])
            )
        if problem == "redirect":
            return 302, {"secret": ADMIN}
        row = movie("wrong-item" if problem == "wrong_item" else "film-1")
        if problem == "missing_userdata":
            row.pop("UserData")
        return 200, row

    with wire(router) as (url, requests):
        with (
            pytest.raises(media.NativeStateError) as error,
            media.open_account(account(url)) as adapter,
        ):
            adapter.item_state("film-1")
        assert ADMIN not in str(error.value)
        assert all(request[0] == "GET" for request in requests)


@pytest.mark.parametrize("problem", ["repeat", "incomplete", "changing_total"])
def test_destination_rejects_unreliable_pagination(problem, monkeypatch):
    monkeypatch.setattr(media, "PAGE_SIZE", 1)

    def router(_method, path, query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42"}
        if path == "/Sessions":
            return 200, []
        start = int(query["StartIndex"][0])
        return 200, {
            "Items": []
            if start and problem == "incomplete"
            else [movie("film-1" if problem == "repeat" else f"film-{start}")],
            "TotalRecordCount": 3 if start and problem == "changing_total" else 2,
        }

    with (
        wire(router) as (url, _requests),
        media.open_account(account(url)) as adapter,
        pytest.raises(media.NativeStateError),
    ):
        adapter.snapshot()


@pytest.fixture
def plex_access(monkeypatch):
    member = SimpleNamespace(
        id=42, title="Synthetic Person", home=False, protected=False
    )
    owner = SimpleNamespace(
        id=99, users=lambda: [SimpleNamespace(id=67, title="42"), member]
    )
    monkeypatch.setattr(
        "app.services.media.plex._get_plex_account", lambda _token: owner
    )
    original = media._HTTP._request

    def request(self, method, path, **kwargs):
        if kwargs.get("absolute"):
            assert (
                method == "GET"
                and path == "https://plex.tv/api/servers/plex-uuid/shared_servers"
            )
            return b'<MediaContainer><SharedServer userID="42" accessToken="TEST-USER-SECRET" /></MediaContainer>'
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(media._HTTP, "_request", request)
    return owner, member


def test_plex_snapshot_reads_exact_shared_user_not_owner(plex_access, monkeypatch):
    monkeypatch.setattr(media, "PAGE_SIZE", 1)

    def router(_method, path, query, headers):
        if path == "/":
            return 200, {"MediaContainer": {"machineIdentifier": "plex-uuid"}}
        assert headers["X-Plex-Token"] == CHILD
        if path == "/library/sections":
            return 200, {
                "MediaContainer": {"Directory": [{"key": "1", "type": "show"}]}
            }
        if path == "/library/metadata/series-1":
            return 200, {
                "MediaContainer": {
                    "Metadata": [
                        {
                            "ratingKey": "series-1",
                            "type": "show",
                            "Guid": [{"id": "tvdb://12"}],
                        }
                    ]
                }
            }
        start = int(query["X-Plex-Container-Start"][0])
        return 200, {
            "MediaContainer": {
                "totalSize": 2,
                "Metadata": [
                    {
                        "ratingKey": f"ep-{start}",
                        "type": "episode",
                        "title": "Synthetic Episode",
                        "viewCount": start,
                        "index": start + 1,
                        "parentIndex": 1,
                        "grandparentRatingKey": "series-1",
                        "Guid": [{"id": f"tvdb://{100 + start}"}],
                    }
                ],
            }
        }

    with (
        wire(router) as (url, requests),
        media.open_account(account(url, "plex", "42")) as adapter,
    ):
        items = adapter.snapshot()
        assert [item["watched"] for item in items] == [False, True]
        assert items[1]["providers"] == {"tvdb": "101"}
        assert items[1]["series_providers"] == {"tvdb": "12"}
        assert adapter.ref == {"server_id": "plex-uuid", "user_id": "42"}
        with pytest.raises(media.NativeStateError):
            adapter.mark_watched("ep-1")
        assert all(request[0] == "GET" for request in requests)
        assert requests[0][3]["X-Plex-Token"] == ADMIN
        assert requests[1][3]["X-Plex-Token"] == CHILD


def test_plex_missing_stable_id_never_uses_username_or_saved_token():
    with wire(lambda *_: (500, {})) as (url, requests):
        with pytest.raises(media.NativeStateError, match="exact Plex ID"):
            media.open_account(account(url, "plex", None))
        assert requests == []


def test_plex_empty_shared_token_does_not_fall_back_to_owner(plex_access, monkeypatch):
    original = media._HTTP._request

    def request(self, method, path, **kwargs):
        return (
            b"<MediaContainer/>"
            if kwargs.get("absolute")
            else original(self, method, path, **kwargs)
        )

    monkeypatch.setattr(media._HTTP, "_request", request)
    with wire(
        lambda *_: (200, {"MediaContainer": {"machineIdentifier": "plex-uuid"}})
    ) as (url, requests):
        with pytest.raises(media.NativeStateError, match="server access"):
            media.open_account(account(url, "plex", "42"))
        assert len(requests) == 1


def test_plex_user_token_must_resolve_to_same_server(plex_access):
    def router(_method, _path, _query, headers):
        identity = "plex-uuid" if headers["X-Plex-Token"] == ADMIN else "other-uuid"
        return 200, {"MediaContainer": {"machineIdentifier": identity}}

    with (
        wire(router) as (url, _requests),
        pytest.raises(media.NativeStateError, match="identity changed"),
    ):
        media.open_account(account(url, "plex", "42"))


def test_provider_normalization_ignores_title_and_distinguishes_legacy_episode_ids():
    direct, series = media._plex_guids(
        {
            "guid": "com.plexapp.agents.thetvdb://121/2/3?lang=en",
            "Guid": [{"id": "tvdb://456"}, {"id": "imdb://tt1234567"}],
        },
        "episode",
    )
    assert direct == {"tvdb": "456", "imdb": "tt1234567"}
    assert series == {"tvdb": "121"}
    assert (
        media._providers({"Tmdb": "0", "Imdb": "Synthetic Film", "Other": "123"}) == {}
    )


@pytest.mark.parametrize(
    "failure", [None, "wrong_user", "wrong_server", "empty_token", "protected"]
)
def test_plex_home_fallback_requires_exact_unprotected_account(
    plex_access, monkeypatch, failure
):
    owner, member = plex_access
    member.home = True
    member.protected = failure == "protected"
    switches = []

    def switch(actual_member):
        switches.append(actual_member)
        assert actual_member is member
        return SimpleNamespace(
            id=67 if failure == "wrong_user" else 42,
            resource=lambda machine: SimpleNamespace(
                clientIdentifier="other" if failure == "wrong_server" else machine,
                accessToken=None if failure == "empty_token" else CHILD,
            ),
        )

    owner.switchHomeUser = switch
    original = media._HTTP._request

    def request(self, method, path, **kwargs):
        if kwargs.get("absolute"):
            return b"<MediaContainer/>"
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(media._HTTP, "_request", request)
    with wire(
        lambda *_: (200, {"MediaContainer": {"machineIdentifier": "plex-uuid"}})
    ) as (url, requests):
        if failure:
            with pytest.raises(media.NativeStateError):
                media.open_account(account(url, "plex", "42"))
            assert len(requests) == 1
        else:
            with media.open_account(account(url, "plex", "42")) as adapter:
                assert adapter.ref["user_id"] == "42"
            assert requests[1][3]["X-Plex-Token"] == CHILD
        assert switches == ([] if failure == "protected" else [member])


@pytest.mark.parametrize(
    "body",
    [
        b'<!DOCTYPE root [<!ENTITY token "TEST-ADMIN-SECRET">]><MediaContainer/>',
        b'<MediaContainer><SharedServer userID="42" accessToken="a"/><SharedServer userID="42" accessToken="b"/></MediaContainer>',
        b"not xml TEST-ADMIN-SECRET",
    ],
)
def test_plex_malformed_or_ambiguous_access_never_uses_owner(
    plex_access, monkeypatch, body
):
    original = media._HTTP._request

    def request(self, method, path, **kwargs):
        return (
            body if kwargs.get("absolute") else original(self, method, path, **kwargs)
        )

    monkeypatch.setattr(media._HTTP, "_request", request)
    with wire(
        lambda *_: (200, {"MediaContainer": {"machineIdentifier": "plex-uuid"}})
    ) as (url, requests):
        with pytest.raises(media.NativeStateError) as error:
            media.open_account(account(url, "plex", "42"))
        assert ADMIN not in str(error.value)
        assert len(requests) == 1


def test_destination_failed_write_is_single_request_and_never_reported_as_success():
    def router(method, path, _query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42"}
        assert method == "POST"
        return 500, {"error": ADMIN}

    with wire(router) as (url, requests), media.open_account(account(url)) as adapter:
        with pytest.raises(media.NativeStateError, match="HTTP 500") as error:
            adapter.mark_watched("film-1")
        assert ADMIN not in str(error.value)
        assert sum(request[0] == "POST" for request in requests) == 1


def test_timeout_is_sanitized_and_session_closed(monkeypatch):
    closed = []

    def fail(*_args, **kwargs):
        assert kwargs["timeout"] == (2, 8)
        assert kwargs["allow_redirects"] is False
        raise media.requests.Timeout("http://synthetic.test/?token=" + ADMIN)

    monkeypatch.setattr(
        media,
        "guarded_session",
        lambda: SimpleNamespace(request=fail, close=lambda: closed.append(True)),
    )
    with pytest.raises(media.NativeStateError) as error:
        media.open_account(account("http://synthetic.test"))
    assert ADMIN not in str(error.value)
    assert closed == [True]


def test_unknown_resume_or_version_metadata_never_allows_destination_write():
    adapter = object.__new__(media.MediaBrowserAccount)
    row = movie()
    row.pop("MediaSources")
    assert adapter._normalize(row, set())["unsupported"] is True
    row["UserData"].pop("PlaybackPositionTicks")
    with pytest.raises(media.NativeStateError, match="playback metadata"):
        adapter._normalize(row, set())


@pytest.mark.parametrize(
    "url",
    [
        "http://[invalid",
        "http://user:secret@synthetic.test",
        "http://synthetic.test?token=secret",
    ],
)
def test_invalid_server_url_is_rejected_before_network(url):
    with pytest.raises(media.NativeStateError, match="address"):
        media.open_account(account(url))


@pytest.mark.parametrize("platform", ["plex", "emby"])
@pytest.mark.parametrize("parent_flag", ["edition", "versions"])
def test_episode_inherits_parent_edition_and_version_protection(platform, parent_flag):
    if platform == "plex":
        adapter = object.__new__(media.PlexAccount)
        parent = {"type": "show", "Guid": [{"id": "tvdb://12"}]}
        parent["editionTitle" if parent_flag == "edition" else "Media"] = (
            "Extended" if parent_flag == "edition" else [{"id": "a"}, {"id": "b"}]
        )
        adapter._metadata = lambda _item_id: parent
        row = {
            "type": "episode",
            "ratingKey": "episode-1",
            "grandparentRatingKey": "series-1",
            "Guid": [{"id": "tvdb://123"}],
        }

        def normalize():
            return adapter._normalize(row, fresh=True)
    else:
        adapter = object.__new__(media.MediaBrowserAccount)
        parent = {"Type": "Series", "ProviderIds": {"Tvdb": "12"}}
        parent["EditionName" if parent_flag == "edition" else "MediaSources"] = (
            "Extended" if parent_flag == "edition" else [{"Id": "a"}, {"Id": "b"}]
        )
        adapter._item = lambda _item_id: parent
        row = {**movie(), "Type": "Episode", "SeriesId": "series-1"}

        def normalize():
            return adapter._normalize(row, set(), fresh=True)

    adapter._series = {}
    item = normalize()
    assert item["unsupported"] is True
    assert item["series_providers"] == {"tvdb": "12"}
    if parent_flag == "edition":
        assert item["edition"] == "Extended"


def test_episode_without_parent_metadata_is_not_eligible():
    plex = object.__new__(media.PlexAccount)
    source = plex._normalize(
        {"type": "episode", "ratingKey": "episode-1", "Guid": [{"id": "tvdb://123"}]}
    )
    destination = object.__new__(media.MediaBrowserAccount)._normalize(
        {**movie(), "Type": "Episode"}, set()
    )
    assert source["unsupported"] is True
    assert destination["unsupported"] is True


def test_plex_sharing_endpoint_negotiates_xml_while_media_requests_remain_json(
    monkeypatch,
):
    # Plex's legacy sharing API is XML; requesting JSON then parsing XML failed.
    # The person can have entirely different display and login names: only ID binds.
    member = SimpleNamespace(
        id=42, title="Family display", username="different_login", home=False
    )
    owner = SimpleNamespace(
        id=99, users=lambda: [SimpleNamespace(id=67, title="42"), member]
    )
    monkeypatch.setattr("app.services.media.plex._get_plex_account", lambda _: owner)
    original = media._HTTP._request

    def redirected_mock(self, method, path, **kwargs):
        if kwargs.pop("absolute", False):
            assert path == "https://plex.tv/api/servers/plex-uuid/shared_servers"
            path = "/sharing"
        return original(self, method, path, **kwargs)

    monkeypatch.setattr(media._HTTP, "_request", redirected_mock)

    def router(_method, path, _query, headers):
        if path == "/sharing":
            if headers["Accept"] == "application/xml":
                return (
                    200,
                    b'<MediaContainer><SharedServer userID="67" accessToken="WRONG-ACCOUNT"/><SharedServer userID="42" accessToken="TEST-USER-SECRET"/></MediaContainer>',
                )
            return 200, {
                "MediaContainer": {
                    "SharedServer": [{"userID": 42, "accessToken": CHILD}]
                }
            }
        assert headers["Accept"] == "application/json"
        if path == "/":
            return 200, {"MediaContainer": {"machineIdentifier": "plex-uuid"}}
        assert headers["X-Plex-Token"] == CHILD
        return 200, {"MediaContainer": {"Directory": []}}

    with (
        wire(router) as (url, requests),
        media.open_account(account(url, "plex", "42")) as adapter,
    ):
        assert adapter.snapshot() == []
        assert adapter.ref["user_id"] == "42"
        assert all(request[0] == "GET" for request in requests)


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_each_destination_uses_its_own_supported_item_field_enum(kind):
    supported = {"ProviderIds", "MediaSources"} | (
        {"AlternateMediaSources", "SeriesId"}
        if kind == "emby"
        else {"MediaSourceCount"}
    )

    def router(_method, path, query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42"}
        if path == "/Sessions":
            return 200, []
        requested = set(query["Fields"][0].split(","))
        if not requested <= supported:
            return 400, {"error": "Unsupported field " + ADMIN}
        if path.endswith("/Items"):
            return 200, {"Items": [movie()], "TotalRecordCount": 1}
        return 200, movie()

    with (
        wire(router) as (url, requests),
        media.open_account(account(url, kind)) as adapter,
    ):
        assert adapter.snapshot()[0]["id"] == "film-1"
        assert adapter.item_state("film-1")["watched"] is False
        assert all(request[0] == "GET" for request in requests)


@pytest.mark.parametrize("message", sorted(media._SAFE_ERROR_MESSAGES))
def test_safe_adapter_diagnostics_preserve_only_fixed_messages(message):
    assert media.safe_error_message(media.NativeStateError(message)) == message


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("SECRET-TOKEN"),
        ValueError("SECRET-TOKEN"),
        media.NativeStateError("SECRET-TOKEN"),
        media.NativeStateError("The media server returned HTTP 401. SECRET-TOKEN"),
    ],
)
def test_safe_adapter_diagnostics_never_echo_arbitrary_exception_text(error):
    assert "SECRET-TOKEN" not in media.safe_error_message(error)
    assert "Check its connection" in media.safe_error_message(error)


def test_safe_adapter_diagnostics_allow_bounded_http_status_only():
    message = "The media server returned HTTP 403. Check this account's access before continuing."
    assert media.safe_error_message(media.NativeStateError(message)) == message
    assert (
        media.safe_error_message(
            media.NativeStateError(message.replace("403", "SECRET-TOKEN"))
        )
        != message
    )


def test_plex_conflicting_item_does_not_abort_snapshot_or_become_a_partial_match(
    plex_access,
):
    from app.services.native_matching import plan

    rows = [
        {
            "ratingKey": "10",
            "type": "movie",
            "title": "Conflict fixture",
            "viewCount": 1,
            "Guid": [
                {"id": "tmdb://100"},
                {"id": "tmdb://200"},
                {"id": "imdb://tt300"},
            ],
        },
        {
            "ratingKey": "20",
            "type": "movie",
            "title": "Clean fixture",
            "viewCount": 1,
            "Guid": [{"id": "tmdb://400"}],
        },
    ]

    def router(_method, path, _query, headers):
        if path == "/":
            return 200, {"MediaContainer": {"machineIdentifier": "plex-uuid"}}
        assert headers["X-Plex-Token"] == CHILD
        if path == "/library/sections":
            return 200, {
                "MediaContainer": {"Directory": [{"key": "1", "type": "movie"}]}
            }
        return 200, {"MediaContainer": {"Metadata": rows, "totalSize": 2}}

    with (
        wire(router) as (url, requests),
        media.open_account(account(url, "plex", "42")) as adapter,
    ):
        snapshot = adapter.snapshot()
        assert len(snapshot) == 2
        bad = snapshot[0]
        assert bad["providers"] == {}
        assert bad["metadata_conflict"] is True
        assert bad["provider_candidates"] == {"tmdb": ["100", "200"], "imdb": ["tt300"]}
        targets = [
            {
                **snapshot[1],
                "id": "destination-bad",
                "providers": {"tmdb": "100"},
                "watched": False,
            },
            {**snapshot[1], "id": "destination-good", "watched": False},
        ]
        preview = plan(snapshot, targets)
        assert [entry["state"] for entry in preview] == ["ambiguous", "pending"]
        assert "Conflicting provider IDs" in preview[0]["message"]
        assert all(request[0] == "GET" for request in requests)


@pytest.mark.parametrize("kind", ["emby", "jellyfin"])
def test_destination_conflicting_provider_ids_preserve_scan_and_block_partial_match(
    kind,
):
    from app.services.native_matching import plan

    def router(_method, path, _query, _headers):
        if path == "/System/Info":
            return 200, {"Id": "server-uuid"}
        if path == "/Users/user-42":
            return 200, {"Id": "user-42"}
        if path == "/Sessions":
            return 200, []
        return 200, {
            "Items": [
                movie(
                    "10", ProviderIds={"Tmdb": "100", "tmdb": "200", "Imdb": "tt300"}
                ),
                movie("20", ProviderIds={"Tmdb": "400"}),
            ],
            "TotalRecordCount": 2,
        }

    with (
        wire(router) as (url, requests),
        media.open_account(account(url, kind)) as adapter,
    ):
        snapshot = adapter.snapshot()
        assert snapshot[0]["metadata_conflict"] is True
        assert snapshot[0]["providers"] == {}
        assert snapshot[0]["provider_candidates"]["tmdb"] == ["100", "200"]
        sources = [
            {
                **snapshot[1],
                "id": "source",
                "providers": {"tmdb": "100"},
                "watched": True,
            }
        ]
        preview = plan(sources, snapshot)
        assert preview[0]["state"] == "ambiguous"
        assert "Conflicting provider IDs" in preview[0]["message"]
        assert all(request[0] == "GET" for request in requests)


@pytest.mark.parametrize("platform", ["plex", "emby"])
def test_parent_provider_conflicts_protect_child_episode_without_aborting(platform):
    from app.services.native_matching import protected

    if platform == "plex":
        adapter = object.__new__(media.PlexAccount)
        adapter._series = {}
        adapter._metadata = lambda _: {
            "type": "show",
            "Guid": [{"id": "tvdb://100"}, {"id": "tvdb://200"}],
        }
        row = adapter._normalize(
            {
                "type": "episode",
                "ratingKey": "episode-1",
                "grandparentRatingKey": "series-1",
                "Guid": [{"id": "tvdb://300"}],
            }
        )
    else:
        adapter = object.__new__(media.MediaBrowserAccount)
        adapter._series = {}
        adapter._item = lambda _: {
            "Type": "Series",
            "ProviderIds": {"Tvdb": "100", "tvdb": "200"},
        }
        row = adapter._normalize(
            {
                **movie(),
                "Type": "Episode",
                "SeriesId": "series-1",
                "ProviderIds": {"Tvdb": "300"},
            },
            set(),
        )
    assert row["metadata_conflict"] is True
    assert row["providers"] == {} and row["series_providers"] == {}
    assert row["provider_candidates"] == {"tvdb": ["300"]}
    assert protected(row) is True


def test_legacy_plex_series_guid_conflict_with_parent_is_a_safe_item_skip():
    adapter = object.__new__(media.PlexAccount)
    adapter._series = {}
    adapter._metadata = lambda _: {"type": "show", "Guid": [{"id": "tvdb://200"}]}
    row = adapter._normalize(
        {
            "type": "episode",
            "ratingKey": "episode-1",
            "grandparentRatingKey": "series-1",
            "guid": "com.plexapp.agents.thetvdb://100/1/2",
            "Guid": [{"id": "tvdb://300"}],
        }
    )
    assert row["metadata_conflict"] is True
    assert row["provider_candidates"] == {"tvdb": ["300"]}
