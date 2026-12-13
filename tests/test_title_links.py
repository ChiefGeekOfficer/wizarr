from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import title_links


@pytest.mark.parametrize(
    ("platform", "suffix"),
    [
        ("plex", "/web#!/server/abcd/details?key=%2Flibrary%2Fmetadata%2F42"),
        ("emby", "/web/index.html#!/item?id=42&context=home&serverId=abcd"),
        ("jellyfin", "/web/index.html#!/details?id=42&context=home&serverId=abcd"),
    ],
)
def test_links(monkeypatch, platform, suffix):
    reader = Mock()
    reader.ref = {"server_id": "abcd", "user_id": "member"}
    monkeypatch.setattr(
        title_links, "open_account", lambda account: nullcontext(reader)
    )
    option = {
        "platform": platform,
        "base": "https://watch.example.org",
        "account": SimpleNamespace(),
    }
    item = {
        "kind": "movie",
        "id": 123,
        "year": "2026",
        "title": "Movie",
        "plex_key": "42",
    }
    plex = {"ratingKey": "42", "type": "movie", "Guid": [{"id": "tmdb://123"}]}
    media = {"Type": "Movie", "Id": "42", "ProviderIds": {"Tmdb": "123"}}
    reader._metadata.return_value = plex
    reader._json.return_value = {"Items": [media]}
    assert title_links.resolve(option, item) == option["base"] + suffix
    if platform != "plex":
        assert reader._json.call_args.args == ("GET", "/Users/member/Items")
    media["ProviderIds"]["Tmdb"] = "321"
    plex["Guid"] = []
    assert title_links.resolve(option, item) is None
