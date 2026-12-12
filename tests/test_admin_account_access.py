"""Server-confirmed access changes from User Details."""

from unittest.mock import Mock

import pytest

from app.models import Library, MediaServer, User
from app.services.media.plex import PlexClient


@pytest.fixture
def member(session, monkeypatch):
    server = MediaServer(
        name="Media", server_type="emby", url="http://media", api_key="key"
    )
    account = User(
        server=server,
        username="Alex",
        token="member",
        code="existing",
        allow_live_tv=True,
    )
    account.set_accessible_libraries(["News"])
    movies = Library(name="Movies", external_id="11", server=server)
    session.add_all([account, movies])
    session.commit()
    adapter = Mock()
    adapter.update_user_permissions.return_value = True
    adapter.update_user_libraries.return_value = True
    monkeypatch.setattr(
        "app.services.media.service.get_client_for_media_server", lambda _: adapter
    )
    return account, movies, adapter


@pytest.mark.parametrize("operation", ["permissions", "libraries"])
@pytest.mark.parametrize("error", [False, RuntimeError("private data")])
def test_rejected_server_change_leaves_cache_intact(
    admin_client, session, member, operation, error
):
    account, movies, adapter = member
    method = getattr(adapter, "update_user_" + operation)
    if error:
        method.side_effect = error
    else:
        method.return_value = False
    values = (
        {"permission_type": "allow_downloads", "enabled": "true"}
        if operation == "permissions"
        else {"access_mode": "selected", "library_ids[]": str(movies.id)}
    )
    response = admin_client.post(f"/user/{account.id}/{operation}", data=values)
    assert response.status_code == 502
    assert b"private data" not in response.data
    assert "HX-Trigger" not in response.headers
    session.refresh(account)
    assert not account.allow_downloads
    assert account.get_accessible_libraries() == ["News"]


def test_permission_edit_preserves_other_settings(admin_client, session, member):
    account, _, adapter = member
    path = f"/user/{account.id}/permissions"
    assert (
        admin_client.post(path, data={"permission_type": "allow_downloads"}).status_code
        == 400
    )
    assert (
        admin_client.post(
            path, data={"permission_type": "allow_camera_upload", "enabled": "true"}
        ).status_code
        == 400
    )
    response = admin_client.post(
        path, data={"permission_type": "allow_downloads", "enabled": "true"}
    )
    assert response.headers["HX-Trigger"] == "refreshUserTable"
    adapter.update_user_permissions.assert_called_once_with(
        "member",
        {"allow_downloads": True, "allow_live_tv": True, "allow_camera_upload": False},
    )
    session.refresh(account)
    assert account.allow_downloads
    assert account.allow_live_tv


def test_invalid_library_selection_never_grants_all(admin_client, session, member):
    account, movies, adapter = member
    other = MediaServer(
        name="Another", server_type="emby", url="http://another", api_key="key"
    )
    foreign = Library(name="Foreign", server=other, external_id="foreign")
    hidden = Library(
        name="Disabled", server=account.server, external_id="disabled", enabled=False
    )
    session.add_all([foreign, hidden])
    session.commit()
    path = f"/user/{account.id}/libraries"
    for selection in [
        [],
        ["bad"],
        [str(movies.id), str(foreign.id)],
        [str(hidden.id)],
        ["1000000000000000000000000"],
    ]:
        response = admin_client.post(
            path, data={"access_mode": "selected", "library_ids[]": selection}
        )
        assert response.status_code == 400
    assert admin_client.post(path).status_code == 400
    adapter.update_user_libraries.assert_not_called()
    response = admin_client.post(
        path, data={"access_mode": "selected", "library_ids[]": [str(movies.id)]}
    )
    assert response.status_code == 200
    adapter.update_user_libraries.assert_called_once_with("member", ["Movies"])
    session.refresh(account)
    assert account.get_accessible_libraries() == ["Movies"]
    response = admin_client.post(path, data={"access_mode": "all"})
    assert response.status_code == 200
    adapter.update_user_libraries.assert_called_with("member", None)
    session.refresh(account)
    assert account.accessible_libraries is None


def test_plex_updates_preserve_unrelated_filters(monkeypatch, member):
    account, _, _ = member
    client = PlexClient.__new__(PlexClient)
    client._admin = Mock()
    client.server_id = account.server_id
    share = {
        "id": 3,
        "libraries": [{"id": 1, "title": "News"}],
        "filterMusic": "label=family",
        "settings": {"filterMovies": "label!=private", "allowTuners": 1},
    }
    client._get_share_data = lambda _: share
    permissions = {
        "allow_downloads": True,
        "allow_live_tv": True,
        "allow_camera_upload": False,
    }
    client._get_current_plex_state = lambda _: (permissions, None)
    update = Mock(return_value=True)
    monkeypatch.setattr("app.services.media.plex.update_shared_server", update)
    assert client.update_user_permissions("member@example.com", permissions)
    assert client.update_user_libraries("member@example.com", None)
    assert update.call_count == 2
    for call in update.call_args_list:
        settings = call.args[2]
        assert settings["filterMovies"] == "label!=private"
        assert settings["filterMusic"] == "label=family"
        assert settings["allowTuners"] == 1
        assert "filterTelevision" not in settings
