"""Existing Emby visibility uses exact IDs, fresh policy, and verified writes."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.models import MediaServer, User
from app.services.emby_visibility import EmbyVisibilityError, visibility


@pytest.fixture
def existing_emby(admin_client, session, monkeypatch):
    server = MediaServer(
        name="Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="PRIVATE-API-KEY",
    )
    user = User(
        server=server,
        username="outside-user",
        email="outside@example.com",
        token="exact-emby-id",
        code="empty",
        notes="keep notes",
        allow_downloads=False,
    )
    session.add(user)
    session.commit()
    state = {
        "IsHidden": False,
        "IsHiddenRemotely": True,
        "IsHiddenFromUnusedDevices": True,
        "EnableAllFolders": False,
        "EnabledFolders": ["family-library"],
        "EnableRemoteAccess": True,
        "IsAdministrator": False,
        "IsDisabled": False,
    }
    fake = Mock()
    fake.get.side_effect = lambda _path: SimpleNamespace(
        json=lambda: {"Id": user.token, "Policy": deepcopy(state)}
    )
    fake.set_policy.side_effect = lambda _remote, policy: state.update(deepcopy(policy))
    factory = Mock(return_value=fake)
    monkeypatch.setattr(
        "app.services.emby_visibility.get_client_for_media_server", factory
    )
    return user, state, fake, factory


def endpoint(user):
    return f"/user/{user.id}/emby-lan-visibility"


def test_get_reads_selected_exact_id_without_modification(admin_client, existing_emby):
    user, state, fake, factory = existing_emby
    response = admin_client.get(endpoint(user))
    assert response.status_code == 200
    assert 'value="false" selected' in response.text
    fake.get.assert_called_once_with("/Users/exact-emby-id")
    factory.assert_called_once_with(user.server)
    fake.set_policy.assert_not_called()
    assert "PRIVATE-API-KEY" not in response.text
    assert state["IsHidden"] is False


@pytest.mark.parametrize("desired", [True, False])
def test_post_changes_only_lan_flag_and_verifies(admin_client, existing_emby, desired):
    user, state, fake, _factory = existing_emby
    state["IsHidden"] = not desired
    before = deepcopy(state)
    response = admin_client.post(endpoint(user), data={"hidden": str(desired).lower()})
    assert response.status_code == 200
    assert "Visibility confirmed by Emby" in response.text
    expected = {**before, "IsHidden": desired}
    fake.set_policy.assert_called_once_with("exact-emby-id", expected)
    assert fake.get.call_count == 2
    assert state == expected
    assert user.notes == "keep notes" and user.allow_downloads is False
    assert user.username == "outside-user" and user.token == "exact-emby-id"


def test_post_uses_fresh_policy_not_previous_screen(admin_client, existing_emby):
    user, state, fake, _factory = existing_emby
    admin_client.get(endpoint(user))
    state["EnabledFolders"] = ["new-admin-selection"]
    state["IsHiddenRemotely"] = False
    response = admin_client.post(endpoint(user), data={"hidden": "true"})
    assert "Visibility confirmed" in response.text
    assert state["EnabledFolders"] == ["new-admin-selection"]
    assert state["IsHiddenRemotely"] is False
    assert fake.get.call_count == 3


def test_repeated_explicit_value_does_not_write_again(admin_client, existing_emby):
    user, state, fake, _factory = existing_emby
    admin_client.post(endpoint(user), data={"hidden": "true"})
    response = admin_client.post(endpoint(user), data={"hidden": "true"})
    assert "Visibility confirmed" in response.text
    assert state["IsHidden"] is True
    assert fake.set_policy.call_count == 1


@pytest.mark.parametrize("value", [None, "", "1", "yes", "FALSE"])
def test_invalid_input_does_not_touch_server(admin_client, existing_emby, value):
    user, _state, fake, factory = existing_emby
    response = admin_client.post(
        endpoint(user), data={} if value is None else {"hidden": value}
    )
    assert 'role="alert"' in response.text
    assert "Choose Hidden or Visible" in response.text
    assert "Visibility confirmed" not in response.text
    fake.get.assert_not_called()
    factory.assert_not_called()


@pytest.mark.parametrize("method", ["get", "post"])
def test_read_failure_is_unknown_and_retryable(admin_client, existing_emby, method):
    user, _state, fake, _factory = existing_emby
    fake.get.side_effect = RuntimeError("PRIVATE API RESPONSE TOKEN")
    response = getattr(admin_client, method)(endpoint(user), data={"hidden": "true"})
    assert "Could not read" in response.text and "Reload visibility" in response.text
    assert 'name="hidden"' not in response.text
    assert "Visibility confirmed" not in response.text
    assert "PRIVATE" not in response.text
    fake.set_policy.assert_not_called()


def test_write_timeout_can_be_reloaded_without_claiming_failure_or_success(
    admin_client, existing_emby
):
    user, state, fake, _factory = existing_emby

    def interrupted(_remote, policy):
        state.update(policy)
        raise TimeoutError("PRIVATE SMTP TOKEN")

    fake.set_policy.side_effect = interrupted
    response = admin_client.post(endpoint(user), data={"hidden": "true"})
    assert "may have been applied" in response.text
    assert (
        "Visibility confirmed" not in response.text and "PRIVATE" not in response.text
    )
    assert 'name="hidden"' not in response.text
    reloaded = admin_client.get(endpoint(user))
    assert 'value="true" selected' in reloaded.text
    assert fake.set_policy.call_count == 1


def test_successful_post_with_unconfirmed_readback_is_not_claimed_saved(
    admin_client, existing_emby
):
    user, _state, fake, _factory = existing_emby
    fake.set_policy.side_effect = None  # Simulate server ignoring requested policy.
    response = admin_client.post(endpoint(user), data={"hidden": "true"})
    assert "did not confirm" in response.text
    assert "Visibility confirmed" not in response.text
    assert "Reload visibility" in response.text


@pytest.mark.parametrize(
    "payload",
    [
        {"Id": "different-user", "Policy": {"IsHidden": False}},
        {"Id": "exact-emby-id", "Policy": {}},
        {"Id": "exact-emby-id", "Policy": {"IsHidden": "false"}},
        {"Id": "exact-emby-id", "Policy": None},
        [],
    ],
)
def test_missing_or_wrong_account_policy_never_mutates(
    admin_client, existing_emby, payload
):
    user, _state, fake, _factory = existing_emby
    fake.get.side_effect = lambda _path: SimpleNamespace(json=lambda: payload)
    response = admin_client.post(endpoint(user), data={"hidden": "true"})
    assert 'role="alert"' in response.text
    assert "Visibility confirmed" not in response.text
    fake.set_policy.assert_not_called()


def test_non_emby_account_rejected(admin_client, existing_emby, session):
    user, _state, fake, _factory = existing_emby
    user.server.server_type = "jellyfin"
    session.commit()
    assert admin_client.get(endpoint(user)).status_code == 400
    assert admin_client.post(endpoint(user), data={"hidden": "true"}).status_code == 400
    fake.get.assert_not_called()
    with pytest.raises(EmbyVisibilityError):
        visibility(user, True)


def test_login_required(app, existing_emby):
    user, _state, fake, _factory = existing_emby
    anonymous = app.test_client()
    assert anonymous.get(endpoint(user)).status_code == 302
    assert anonymous.post(endpoint(user), data={"hidden": "true"}).status_code == 302
    fake.get.assert_not_called()


def test_csrf_protects_visibility_mutation(
    app, admin_client, existing_emby, monkeypatch
):
    user, _state, fake, _factory = existing_emby
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert admin_client.post(endpoint(user), data={"hidden": "true"}).status_code == 400
    fake.get.assert_not_called()


def test_editor_only_offers_visibility_for_emby(admin_client, existing_emby, session):
    user, _state, fake, _factory = existing_emby
    response = admin_client.get(f"/user/{user.id}")
    assert endpoint(user) in response.text
    assert 'hx-trigger="intersect once"' in response.text
    fake.get.assert_not_called()  # Lazy current state lookup is separate.
    user.server.server_type = "plex"
    session.commit()
    assert "emby-lan-visibility" not in admin_client.get(f"/user/{user.id}").text
