"""Regression tests for wizarrrr/wizarr#1343.

The Overseerr/Jellyseerr (Info Only) connection type rendered the required
``name`` and ``media_server_id`` fields as ``disabled``. Disabled inputs are not
submitted by browsers, so ``ConnectionForm`` never validated and the connection
could not be created through the UI.
"""

import re

import pytest

from app.models import Connection, MediaServer


@pytest.fixture
def media_server(session):
    server = MediaServer(
        name="Jellyfin",
        server_type="jellyfin",
        url="http://jellyfin:8096",
        api_key="test-key",
    )
    session.add(server)
    session.commit()
    yield server.id
    # The conftest cleanup does not delete connections.
    session.rollback()
    session.query(Connection).delete()
    session.commit()


def _field_tag(html: str, tag: str, name: str) -> str:
    match = re.search(rf"<{tag}\b[^>]*\bname=\"{name}\"[^>]*>", html)
    assert match is not None, f"<{tag} name={name!r}> not rendered"
    return match.group(0)


@pytest.mark.parametrize("htmx", [False, True], ids=["page", "modal"])
def test_overseerr_form_renders_for_seerr(admin_client, media_server, htmx):
    """Both connection form templates must render a usable Seerr form."""
    headers = {"HX-Request": "true"} if htmx else {}
    resp = admin_client.get(
        "/settings/connections/create?connection_type=overseerr", headers=headers
    )
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)

    # #1343: the browser must submit the required fields.
    assert "disabled" not in _field_tag(html, "input", "name")
    assert "disabled" not in _field_tag(html, "select", "media_server_id")

    # #1419: the label names Seerr, but the stored value stays "overseerr" so
    # that existing connections keep their type.
    option = re.search(
        r"<option\b[^>]*\bvalue=\"overseerr\"[^>]*>([^<]*)</option>", html
    )
    assert option is not None
    assert option.group(1).strip() == "Seerr (Overseerr/Jellyseerr)"
    assert "Seerr Information" in html


def test_create_overseerr_connection_persists(
    admin_client, session, media_server, monkeypatch
):
    """Submitting the info-only form with its required fields creates the row."""
    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection",
        lambda self, connection: {"status": "success", "message": "Reached Seerr"},
    )
    resp = admin_client.post(
        "/settings/connections/create",
        data={
            "connection_type": "overseerr",
            "name": "Jellyseerr",
            "media_server_id": str(media_server),
            "url": "https://jellyseerr.example.com",
            "api_key": "",
        },
    )
    assert resp.status_code == 302

    conn = Connection.query.filter_by(name="Jellyseerr").one()
    assert conn.connection_type == "overseerr"
    assert conn.media_server_id == media_server
    assert conn.url == "https://jellyseerr.example.com"


@pytest.mark.parametrize("platform", ["jellyfin", "emby"])
def test_native_import_settings_persist_and_plex_flags_are_ignored(
    admin_client, session, media_server, monkeypatch, platform
):
    server = session.get(MediaServer, media_server)
    server.server_type = platform
    session.commit()
    checked = []

    def check(self, connection):
        checked.append((connection.media_server.id, connection.provision_media_users))
        return {"status": "success", "message": "Selected media server verified."}

    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection", check
    )
    data = {
        "connection_type": "overseerr",
        "name": "Native requests",
        "media_server_id": media_server,
        "url": "https://requests.example.test",
        "api_key": "SYNTHETIC-SEERR-KEY",
        "provision_media_users": "y",
        "provision_plex_users": "y",
        "enable_watchlist_sync": "y",
    }
    response = admin_client.post("/settings/connections/test", data=data)
    assert response.status_code == 200
    assert "Selected media server verified" in response.text
    assert checked == [(media_server, True)]
    assert Connection.query.count() == 0
    response = admin_client.post("/settings/connections/create", data=data)
    assert response.status_code == 302
    saved = Connection.query.one()
    assert saved.provision_media_users is True
    assert saved.provision_plex_users is False
    assert saved.enable_watchlist_sync is False
    assert saved.api_key == "SYNTHETIC-SEERR-KEY"
    data.pop("provision_media_users")
    response = admin_client.post(f"/settings/connections/{saved.id}/edit", data=data)
    assert response.status_code == 302
    session.refresh(saved)
    assert saved.provision_media_users is False


def test_native_import_requires_key_before_network_or_save(
    admin_client, media_server, monkeypatch
):
    def unexpected(*args, **kwargs):
        raise AssertionError("Invalid form must not call Seerr")

    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection", unexpected
    )
    response = admin_client.post(
        "/settings/connections/test",
        data={
            "connection_type": "overseerr",
            "name": "Requests",
            "media_server_id": media_server,
            "url": "https://requests.example.test",
            "provision_media_users": "y",
        },
    )
    assert "Enter your Seerr API key" in response.text
    assert "Invalid form data" not in response.text
    assert "{'" not in response.text
    assert Connection.query.count() == 0


def test_failed_import_preflight_keeps_existing_connection_and_modal(
    admin_client, session, media_server, monkeypatch
):
    saved = Connection(
        connection_type="overseerr",
        name="Existing requests",
        media_server_id=media_server,
        url="https://requests.example.test",
        api_key="OLD-KEY",
        provision_media_users=False,
    )
    session.add(saved)
    session.commit()
    monkeypatch.setattr(
        "app.services.companions.overseerr.OverseerrClient.test_connection",
        lambda self, connection: {
            "status": "error",
            "message": "Seerr points to a different media-server installation.",
        },
    )
    response = admin_client.post(
        f"/settings/connections/{saved.id}/edit",
        headers={"HX-Request": "true"},
        data={
            "connection_type": "overseerr",
            "name": "Unsaved rename",
            "media_server_id": media_server,
            "url": "https://requests.example.test",
            "api_key": "NEW-KEY",
            "provision_media_users": "y",
        },
    )
    assert response.headers["HX-Retarget"] == "#connection-modal"
    assert "different media-server installation" in response.text
    session.refresh(saved)
    assert saved.name == "Existing requests"
    assert saved.api_key == "OLD-KEY"
    assert saved.provision_media_users is False
