"""Only explicitly public URLs appear in the Hub."""

import pytest

from app.models import Connection
from app.services import hub
from tests.test_portal_auth import _user


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "https://localhost:8443",
        "https://nas.local",
        "https://[::1]",
        "https://user:password@example.org",
        "https://192.168.1.5:4443",
        "https://172.16.1.1",
        "https://host.lan",
        "https://2130706433",
        "https://127.1",
        "https://0x7f.0.0.1",
        "https://bad.example.org/?apikey=secret",
        "https://example.org/#private",
        "https://example.org\\@192.168.1.2",
        "https://example.org:65536",
        "https://example.org/%0A",
        "http://example.org",
        "//example.com",
        "https://bad.example.org/\n",
    ],
)
def test_reject_non_public(url):
    assert hub.public_url(url) is None


def test_only_assigned_public_links(session):
    emby, plex = _user("emby"), _user("plex")
    emby.server.url = "https://api.example.org"
    emby.server.connections = [
        Connection(
            connection_type="ombi",
            name="Ombi",
            url="https://ombi.example.org/",
            api_key="private-key",
        ),
        Connection(
            connection_type="overseerr", name="Seerr", url="https://host.internal:5055/"
        ),
        Connection(
            connection_type="overseerr",
            name="Proxy",
            url="https://server.example.org/api/key",
        ),
        Connection(
            connection_type="other", name="Other", url="https://other.example.org"
        ),
    ]
    session.add_all([emby, plex])
    session.commit()
    assert hub.service_for(emby) == {
        "url": None,
        "requests": [{"name": "Ombi", "url": "https://ombi.example.org/"}],
    }
    assert hub.service_for(plex) == {"url": "https://app.plex.tv", "requests": []}
    emby.server.external_url = "https://watch.example.org/emby"
    assert hub.service_for(emby)["url"] == emby.server.external_url


def test_hub_settings(admin_client, session, app):
    emby = _user("emby")
    emby.server.connections = [
        Connection(
            name="Requests",
            connection_type="overseerr",
            url="http://seerr:5055",
            api_key="private-key",
        )
    ]
    emby.server.external_url = "https://watch.example.org"
    session.add(emby)
    session.commit()
    main, request_link = hub.destinations(emby.server)
    path = "/admin/hub"
    assert app.test_client().get(path).status_code != 200
    page = admin_client.get(path)
    assert "no-store" in page.headers["Cache-Control"]
    assert "https://watch.example.org" in page.text
    assert "seerr:5055" not in page.text and "private-key" not in page.text
    form = {
        "hub_name": "Family Hub",
        "hide_" + main["key"]: "yes",
        "url_" + request_link["key"]: "https://requests.example.org/seerr",
        "resource_name": "Status",
        "resource_url": "https://status.example.org",
    }
    assert admin_client.post(path, data=form).status_code == 303
    assert hub.hub_name() == "Family Hub"
    assert hub.service_for(emby) == {
        "url": None,
        "requests": [{"name": "Requests", "url": "https://requests.example.org/seerr"}],
    }
    assert hub.resources() == [{"name": "Status", "url": "https://status.example.org"}]
    assert (
        admin_client.post(
            path, data={**form, "resource_url": "https://foo.local"}
        ).status_code
        == 400
    )
    assert hub.resources()[0]["url"] == "https://status.example.org"
    assert admin_client.post(path, data={"hub_name": ""}).status_code == 303
    assert hub.hub_name() == "Wizarr Hub" and hub.resources() == []
    assert hub.service_for(emby) == {"url": "https://watch.example.org", "requests": []}
