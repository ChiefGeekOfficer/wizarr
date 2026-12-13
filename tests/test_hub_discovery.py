"""Hub discovery must never publish private configuration or change links."""

from unittest.mock import Mock

import pytest
import requests

from app.models import Connection
from app.services import hub, hub_discovery, seerr
from tests.test_portal_auth import _user


@pytest.mark.parametrize(
    ("platform", "path", "config", "expected"),
    [
        (
            "emby",
            "/System/Configuration",
            {"WanDdns": "emby.example.org", "PublicHttpsPort": 443},
            "https://emby.example.org",
        ),
        (
            "emby",
            "/System/Configuration",
            {
                "WanDdns": "emby.example.org",
                "PublicHttpsPort": 8920,
                "BaseUrl": "/media/",
            },
            "https://emby.example.org:8920/media",
        ),
        (
            "jellyfin",
            "/System/Configuration/network",
            {
                "PublishedServerUriBySubnet": [
                    "internal=https://internal.example.org",
                    "external=https://jf.example.org",
                ]
            },
            "https://jf.example.org",
        ),
        (
            "jellyfin",
            "/System/Configuration/network",
            {"PublishedServerUriBySubnet": ["all=https://jf.example.org/base"]},
            "https://jf.example.org/base",
        ),
    ],
)
def test_server_address(
    admin_client, app, session, monkeypatch, platform, path, config, expected
):
    user = _user(platform)
    user.server.external_url = "https://old.example.org"
    session.add(user)
    session.commit()
    response = Mock(status_code=200)
    response.json.return_value = dict(config, secret="server-secret")
    get = Mock(return_value=response)
    monkeypatch.setattr(hub_discovery.outbound, "get", get)
    url = f"/admin/hub/address/{user.server.id}"
    assert app.test_client().get(url).status_code != 200
    get.assert_not_called()
    result = admin_client.get(url)
    assert result.json == {"address": expected}
    assert "no-store" in result.headers["Cache-Control"]
    assert get.call_args.args == (user.server.url + path,)
    assert get.call_args.kwargs["headers"]["X-Emby-Token"] == user.server.api_key
    assert get.call_args.kwargs["allow_redirects"] is False
    assert hub.service_for(user)["url"] == "https://old.example.org"


@pytest.mark.parametrize(
    "entries",
    [
        ["internal=https://internal.example.org"],
        ["external=https://192.168.1.15"],
        ["external=http://example.org", "all=https://fallback.example.org"],
        ["external=https://a.example.org", "external=https://b.example.org"],
        ["external=https://jf.example.org?token=secret"],
        "external=https://jf.example.org",
    ],
)
def test_bad_jellyfin_address(entries):
    assert hub_discovery._jellyfin({"PublishedServerUriBySubnet": entries}) is None


def test_unavailable(monkeypatch):
    assert hub_discovery._emby({"WanDdns": "localhost"}) is None
    assert hub_discovery._emby({"WanDdns": "example.org", "PublicHttpsPort": 0}) is None
    monkeypatch.setattr(
        hub_discovery.outbound, "get", Mock(side_effect=requests.Timeout)
    )
    assert hub_discovery.discover(_user("emby").server) is None


def test_central_seerr_preserves_overrides(admin_client, session, monkeypatch):
    user = _user("emby")
    user.server.connections = [
        Connection(
            name="Legacy requests", connection_type="overseerr", url="http://seerr:5055"
        )
    ]
    session.add(user)
    session.commit()
    main, legacy = hub.destinations(user.server)
    path = "/admin/hub"
    address = "https://requests.example.org"
    admin_client.post(path, data={"url_" + legacy["key"]: address})
    monkeypatch.setattr(seerr, "enabled", lambda: True)
    assert "Legacy requests" not in admin_client.get(path).text
    admin_client.post(path, data={"url_" + main["key"]: "https://watch.example.org"})
    monkeypatch.setattr(seerr, "enabled", lambda: False)
    assert address in admin_client.get(path).text
