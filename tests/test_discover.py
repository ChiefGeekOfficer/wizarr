"""Exercise scoped media discovery without contacting Seerr or a media server."""

import pytest

from app.services import portal_auth, seerr
from tests.test_portal_actions import _login
from tests.test_portal_auth import _user

ROOT = "/account/discover"


class Member:
    user_id = 42

    def __init__(self):
        self.profile = {"permissions": 32}
        self.calls = []
        self.sent = []
        self.movie = {
            "id": 73,
            "title": "High Tide",
            "mediaType": "movie",
            "voteAverage": 8.35,
            "posterPath": "/abc123.jpg",
            "relatedVideos": [
                {"type": "Trailer", "site": "YouTube", "key": "abc12345678"},
            ],
            "overview": "A long voyage.",
            "mediaInfo": {"status": 1, "requests": [{"email": "private"}]},
        }
        self.tv = {
            "id": 55,
            "name": "Lighthouse",
            "mediaType": "tv",
            "seasons": [{"seasonNumber": n, "episodeCount": 4} for n in range(5)],
            "mediaInfo": {
                "status": 4,
                "seasons": [{"seasonNumber": 1, "status": 5}],
                "requests": [{"status": 1, "seasons": [{"seasonNumber": 2}]}],
            },
        }
        self.limits = {
            "movie": {"restricted": False},
            "tv": {"restricted": False, "remaining": 1, "limit": 3, "days": 7},
        }

    def get(self, path, params=None):
        self.calls.append((path, params))
        if path == "/user/42/quota":
            return self.limits
        if path == "/request":
            return {
                "pageInfo": {"pages": 2},
                "results": [
                    {
                        "requestedBy": {"id": 41},
                        "media": {"tmdbId": 2, "title": "Other member"},
                        "type": "movie",
                    },
                    {
                        "requestedBy": {"id": 42, "email": "private"},
                        "media": {"tmdbId": 55, "status": 3},
                        "type": "tv",
                        "status": 2,
                        "seasons": [{"seasonNumber": 2}],
                    },
                ],
            }
        if path == "/movie/73":
            return self.movie
        if path == "/tv/55":
            return self.tv
        return {
            "totalPages": 3,
            "results": [self.movie, self.tv, {"mediaType": "person", "name": "Skip"}],
        }

    def post(self, path, data):
        self.sent.append((path, data))
        return {"id": 99}


@pytest.fixture
def member(client, session, monkeypatch):
    monkeypatch.setattr(portal_auth, "portal_available", lambda: True)
    monkeypatch.setattr(seerr, "enabled", lambda: True)
    api = Member()
    user = _user("jellyfin")
    session.add(user)
    session.flush()
    portal_auth.grant_portal([user], True)
    session.commit()
    _login(client, user)

    def mapped(accounts, *, provision):
        assert accounts == [user] and not provision
        return api

    monkeypatch.setattr(seerr, "member", mapped)
    return api


def test_access(client, app, member, monkeypatch):
    guest = app.test_client()
    assert guest.get(ROOT).status_code == 403
    assert guest.post(ROOT + "/movie/73").status_code == 403
    monkeypatch.setattr(seerr, "enabled", lambda: False)
    assert client.get(ROOT).status_code == 404
    assert client.post(ROOT + "/movie/73").status_code == 404
    assert not member.calls


def test_search_and_links(client, member):
    page = client.get(ROOT + "?q=the+sea&page=2")
    assert page.headers["Cache-Control"] == "no-store"
    assert "High Tide" in page.text and "Lighthouse" in page.text
    assert "/movie/73" in page.text and "Skip" not in page.text
    assert (
        "private" not in page.text and "image.tmdb.org/t/p/w342/abc123.jpg" in page.text
    )
    assert member.calls == [("/search", {"query": "the sea", "page": 2})]
    assert client.get(ROOT + "?feed=movies").status_code == 200
    assert member.calls[-1][0] == "/discover/movies"
    assert client.get(ROOT + "?feed=admin").status_code == 400
    assert client.get(ROOT + "/user/1").status_code == 404
    assert client.get(ROOT + "?page=501").status_code == 400
    page = client.get(ROOT + "/movie/73").text
    assert "https://www.youtube.com/watch?v=abc12345678" in page
    assert "A long voyage." in page and "Request movie" in page
    member.movie["posterPath"] = "https://other.example.net/abc.jpg"
    member.movie["relatedVideos"][0]["key"] = "javascript:prompt()"
    page = client.get(ROOT + "/movie/73").text
    assert "other.example.net" not in page and "Watch trailer" not in page


def test_movie_request_rechecks_permissions_limits_and_status(client, member):
    url = ROOT + "/movie/73"
    member.profile["permissions"] = 524288
    client.post(url)
    member.profile["permissions"] = 262144
    member.limits["movie"]["restricted"] = True
    client.post(url)
    member.limits["movie"]["restricted"] = False
    member.movie["mediaInfo"]["status"] = 5
    client.post(url)
    assert not member.sent
    member.movie["mediaInfo"]["status"] = 1
    page = client.post(url, data={"userId": "1", "is4k": "true", "ignoreQuota": "true"})
    assert page.status_code == 303 and page.location.endswith("/discover/requests")
    assert member.sent == [
        ("/request", {"mediaType": "movie", "mediaId": 73, "is4k": False})
    ]


def test_only_valid_seasons_allowed(client, member):
    url = ROOT + "/tv/55"
    page = client.get(url).text
    assert "1 left" in page and "Season 3" in page and "Season 0" not in page
    for values in ([], ["1"], ["2"], ["3", "4"], ["7"], ["all"]):
        client.post(url, data={"seasons": values})
    assert not member.sent
    client.post(url, data={"seasons": ["4", "4"]})
    assert member.sent == [
        ("/request", {"mediaType": "tv", "mediaId": 55, "is4k": False, "seasons": [4]})
    ]


def test_personal_history_ownership(client, member):
    page = client.get(ROOT + "/requests?page=2&requestedBy=41")
    assert member.calls[0] == ("/request", {"take": 10, "skip": 10, "requestedBy": 42})
    assert "private" not in page.text and "Other member" not in page.text
    assert "Approved" in page.text and "Awaiting availability" in page.text
    assert "/tv/55?label=1" in page.text
    label = client.get(ROOT + "/tv/55?label=1").text
    assert "Lighthouse" in label and "html" not in label


def test_activation_only_by_post(client, member, monkeypatch):
    def first_visit(accounts, *, provision):
        if not provision:
            raise seerr.Unlinked("Link your account.")
        return member

    monkeypatch.setattr(seerr, "member", first_visit)
    monkeypatch.setattr(seerr, "auto_provision", lambda: True)
    assert "Activate requests" in client.get(ROOT).text
    assert client.get(ROOT + "/activate").status_code == 405
    assert client.post(ROOT + "/activate").status_code == 303
    assert not member.calls


@pytest.mark.parametrize(
    ("regular", "uhd", "label"),
    [
        (7, 5, "Available in 4K"),
        (5, 5, "Available in HD &amp; 4K"),
        (1, 3, "Awaiting 4K availability"),
        (1, 2, "4K pending approval"),
        (3, 1, "Awaiting availability"),
    ],
)
def test_multiple_qualities(client, member, regular, uhd, label):
    member.movie["mediaInfo"] = {"status": regular, "status4k": uhd}
    assert label in client.get(ROOT + "?q=test").text
    url = ROOT + "/movie/73"
    page = client.get(url).text
    assert label in page and "Request movie" not in page
    client.post(url)
    assert not member.sent


def test_mixed_seasons(client, member):
    info = member.tv["mediaInfo"]
    info["seasons"].append({"seasonNumber": 3, "status": 7, "status4k": 5})
    info["requests"][0]["is4k"] = True
    url = ROOT + "/tv/55"
    page = client.get(url).text
    assert "Available in 4K" in page and "Requested in 4K" in page
    for n in ("1", "2", "3"):
        client.post(url, data={"seasons": n})
    assert not member.sent
    client.post(url, data={"seasons": "4"})
    assert member.sent[0][1]["seasons"] == [4]


def test_transfer_evidence(client, member):
    row = {"status": "queued", "title": "private-release"}
    member.movie["mediaInfo"] = {"status": 3, "downloadStatus": [row]}
    url = ROOT + "/movie/73"
    assert "Download queued" in client.get(url).text
    row.update(status="downloading", sizeLeft=34)
    page = client.get(url).text
    assert "Downloading" in page and "private-release" not in page
    row.update(sizeLeft=0)
    assert "Awaiting availability" in client.get(url).text


def test_playback_access_and_fallback(client, member, session, monkeypatch):
    from app.models import User
    from app.services import title_links

    user = User.query.one()
    user.server.external_url = "https://media.example.org"
    link = seerr.SeerrLink(
        person=seerr.person([user]),
        remote_id=member.user_id,
        binding="test",
        fingerprint="stamp",
        email=user.email,
        playback_platform="plex",
    )
    session.add(link)
    session.commit()
    member.movie["mediaInfo"] = {"status": 7, "status4k": 5}
    url = ROOT + "/movie/73"
    assert client.post(url, data={"play": user.id + 1}).status_code == 403
    monkeypatch.setattr(title_links, "resolve", lambda option, item: None)
    page = client.post(url, data={"play": user.id})
    assert "Direct link unavailable" in page.text and "Open Jellyfin" in page.text
    assert link.playback_platform == "plex"
    user.server.external_url = None
    session.commit()
    assert client.post(url, data={"play": user.id}).status_code == 403
    assert not member.sent


def test_upgraded_request_history(client, member, monkeypatch):
    from app.services.discover import history

    data = member.get("/request")
    data["results"][1]["media"].update(status=7, status4k=5)
    monkeypatch.setattr(member, "get", lambda path, params: data)
    entries, _ = history(member, 1)
    assert entries[0]["availability"] == "Available in 4K" and not entries[0]["uhd"]
