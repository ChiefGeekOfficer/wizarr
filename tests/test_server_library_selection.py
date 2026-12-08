"""A new server must retain the libraries the admin explicitly unchecked."""

from html.parser import HTMLParser
from unittest.mock import Mock, patch

import pytest
from werkzeug.datastructures import MultiDict

from app.models import Invitation, Library, MediaServer
from app.services.media import plex
from app.services.media.service import upsert_scanned_libraries

INVENTORY = {"101": "Movies", "202": "TV", "303": "Private <Family>"}
SERVER_DATA = {
    "server_name": "New Plex",
    "server_type": "plex",
    "server_url": "http://plex.local",
    "api_key": "test-key",
}


class LibraryForm(HTMLParser):
    def __init__(self, html, selected):
        super().__init__()
        self.data = MultiDict()
        self.checked = []
        self.feed(html)
        self.data.setlist("libraries", selected)

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if (
            tag == "input"
            and attributes.get("name") == "libraries"
            and "checked" in attributes
        ):
            self.checked.append(attributes["value"])
        if tag == "input" and attributes.get("type") == "hidden":
            self.data.add(attributes["name"], attributes.get("value", ""))


def scan_form(admin_client, selected):
    with patch("app.blueprints.settings.routes.scan_media", return_value=INVENTORY):
        response = admin_client.post("/settings/scan-libraries", data=SERVER_DATA)
    assert response.status_code == 200
    form = LibraryForm(response.get_data(as_text=True), selected).data
    form.update(SERVER_DATA)
    return form


def enabled(server):
    return {
        lib.external_id: (lib.name, lib.enabled)
        for lib in Library.query.filter_by(server_id=server.id)
    }


def test_create_retains_unchecked_libraries_through_rescan(admin_client, session):
    selected = ["101"]
    existing = MediaServer(name="Existing", server_type="plex", url="http://old.local")
    session.add(existing)
    session.flush()
    session.add(
        Library(server_id=existing.id, external_id="303", name="Other", enabled=True)
    )
    session.commit()
    form = scan_form(admin_client, selected)

    # Another admin's scan can replace the shared legacy preview rows. The
    # submitted form still contains this server's own inventory and names.
    Library.query.filter_by(server_id=None).delete()
    session.commit()
    with (
        patch(
            "app.blueprints.media_servers.routes._check_connection",
            return_value=(True, ""),
        ),
        patch("app.blueprints.media_servers.routes.list_users_for_server"),
    ):
        response = admin_client.post("/settings/servers/create", data=form)
    assert response.status_code == 302
    server = MediaServer.query.filter_by(name="New Plex").one()
    expected = {key: (name, key in selected) for key, name in INVENTORY.items()}
    assert enabled(server) == expected
    upsert_scanned_libraries(server, INVENTORY, authoritative=True)
    session.commit()
    assert enabled(server) == expected
    assert enabled(existing) == {"303": ("Other", True)}

    with patch(
        "app.blueprints.admin.routes.scan_libraries_for_server",
        return_value=(INVENTORY, True),
    ):
        invite_picker = admin_client.post(
            "/invite/scan-libraries", data={"server_ids": str(server.id)}
        )
    assert invite_picker.status_code == 200
    assert invite_picker.get_data(as_text=True).count("checked") == len(selected)


def test_failed_connection_retains_full_library_form(admin_client):
    form = scan_form(admin_client, ["101"])
    with patch(
        "app.blueprints.media_servers.routes._check_connection",
        return_value=(False, "Offline"),
    ):
        response = admin_client.post("/settings/servers/create", data=form)
    html = response.get_data(as_text=True)
    restored = LibraryForm(html, ["101"]).data
    assert restored.getlist("available_libraries") == form.getlist(
        "available_libraries"
    )
    assert restored["library_name_303"] == INVENTORY["303"]
    assert LibraryForm(html, []).checked == ["101"]
    assert MediaServer.query.count() == 0


def test_create_all_unchecked_is_rejected_before_connecting(admin_client):
    form = scan_form(admin_client, [])
    with patch("app.blueprints.media_servers.routes._check_connection") as connect:
        response = admin_client.post("/settings/servers/create", data=form)
    assert response.status_code == 200
    assert "Select at least one library" in response.text
    assert LibraryForm(response.text, []).checked == []
    assert LibraryForm(response.text, []).data.getlist(
        "available_libraries"
    ) == form.getlist("available_libraries")
    assert MediaServer.query.count() == 0
    connect.assert_not_called()


def test_edit_all_unchecked_is_rejected_and_old_partial_post_preserves(
    admin_client, session
):
    server = MediaServer(name="Plex", server_type="plex", url="http://plex.local")
    session.add(server)
    session.flush()
    for key, name in INVENTORY.items():
        session.add(
            Library(server_id=server.id, external_id=key, name=name, enabled=True)
        )
    session.commit()
    with patch(
        "app.blueprints.media_servers.routes._check_connection", return_value=(True, "")
    ) as connect:
        response = admin_client.post(
            f"/settings/servers/{server.id}/edit", data=SERVER_DATA
        )
        assert response.status_code == 302
        assert all(flag for _, flag in enabled(server).values())
        connect.reset_mock()
        form = scan_form(admin_client, [])
        response = admin_client.post(f"/settings/servers/{server.id}/edit", data=form)
        connect.assert_not_called()
    assert response.status_code == 200
    assert "Select at least one library" in response.text
    assert LibraryForm(response.text, []).checked == []
    assert len(LibraryForm(response.text, []).data.getlist("available_libraries")) == 3
    assert all(flag for _, flag in enabled(server).values())


@pytest.mark.parametrize("selected_explicitly", [False, True])
def test_plex_empty_defaults_never_grant_all_access(session, selected_explicitly):
    server = MediaServer(name="Plex", server_type="plex", url="http://plex.local")
    session.add(server)
    session.flush()
    lib = Library(server_id=server.id, external_id="101", name="Movies", enabled=False)
    invite = Invitation(code="PLYTEST", server_id=server.id)
    session.add_all([lib, invite])
    if selected_explicitly:
        invite.libraries.append(lib)
    session.commit()
    client = Mock()
    with patch(
        "app.services.media.plex.get_client_for_media_server", return_value=client
    ) as get_client:
        if selected_explicitly:
            plex._invite_user("friend@example.com", invite.code, 1, server)
            assert client.invite_friend.call_args.args[1] == ["Movies"]
        else:
            with pytest.raises(
                plex.PlexInvitationError, match="No libraries are enabled"
            ):
                plex._invite_user("friend@example.com", invite.code, 1, server)
            get_client.assert_not_called()
            client.invite_friend.assert_not_called()
            client.update_user_libraries.assert_not_called()


@pytest.mark.parametrize("server_type", ["plex", "jellyfin", "komga"])
def test_empty_scan_can_add_server(admin_client, server_type):
    data = {**SERVER_DATA, "server_type": server_type}
    with patch("app.blueprints.settings.routes.scan_media", return_value={}):
        scan = admin_client.post("/settings/scan-libraries", data=data)
    form = LibraryForm(scan.text, []).data
    assert "libraries_present" in form
    assert not form.getlist("available_libraries")
    form.update(data)
    with (
        patch(
            "app.blueprints.media_servers.routes._check_connection",
            return_value=(True, ""),
        ),
        patch("app.blueprints.media_servers.routes.list_users_for_server"),
    ):
        response = admin_client.post("/settings/servers/create", data=form)
    assert response.status_code == 302
    server = MediaServer.query.one()
    assert server.server_type == server_type
    assert not server.libraries


def test_edit_empty_scan_preserves_saved_library_selection(admin_client, session):
    server = MediaServer(name="Plex", server_type="plex", url="http://plex.local")
    session.add(server)
    session.flush()
    session.add_all(
        [
            Library(
                server_id=server.id, external_id="101", name="Movies", enabled=True
            ),
            Library(
                server_id=server.id, external_id="303", name="Private", enabled=False
            ),
        ]
    )
    session.commit()
    with patch(
        "app.blueprints.media_servers.routes._check_connection", return_value=(True, "")
    ):
        response = admin_client.post(
            f"/settings/servers/{server.id}/edit",
            data={**SERVER_DATA, "libraries_present": "1"},
        )
    assert response.status_code == 302
    assert enabled(server) == {"101": ("Movies", True), "303": ("Private", False)}
