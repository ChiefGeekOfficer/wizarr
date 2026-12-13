"""Permission boundaries and live server failure behavior for the account portal."""

from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from app.models import Identity, Library, MediaServer, User
from app.services import portal_sync as sync


@pytest.fixture
def pair(session, app, monkeypatch):
    identity = Identity(primary_username="alex")
    accounts = []
    clients = {}
    for platform in ("emby", "jellyfin"):
        server = MediaServer(
            name=platform,
            url=f"https://{platform}.test",
            server_type=platform,
            allow_downloads=True,
        )
        account = User(
            identity=identity,
            identity_link_source="manual",
            username="alex",
            email="alex@example.com",
            token=f"{platform}-id",
            remote_user_id=f"{platform}-id",
            code="invite",
            server=server,
        )
        session.add(account)
        accounts.append(account)
        client = clients[platform] = Mock()
        client.get.return_value.status_code = 200
        client.get.return_value.json.return_value = {
            "Name": account.username,
            "Id": account.token,
            "Policy": {
                "IsAdministrator": False,
                "IsDisabled": False,
                "EnableAllFolders": False,
                "EnabledFolders": ["e"] if platform == "emby" else ["j-only"],
                "EnableContentDownloading": platform == "emby",
                "EnableLiveTvAccess": platform == "emby",
                "EnableRemoteAccess": platform == "emby",
                "MaxParentalRating": 12,
            },
        }
        client.post.return_value.status_code = 204
    clients["emby"].libraries.return_value = {"e": "Movies", "e-other": "Shows"}
    clients["jellyfin"].libraries.return_value = {
        "j": "Movies",
        "j-other": "Shows",
        "j-only": "Music",
    }
    for key, name in clients["jellyfin"].libraries.return_value.items():
        session.add(Library(server=accounts[1].server, external_id=key, name=name))
    session.commit()
    monkeypatch.setitem(
        app.config,
        "PORTAL_SYNC_PAIRS",
        f"{accounts[0].server_id}:{accounts[1].server_id}",
    )
    monkeypatch.setattr(
        sync, "get_media_client", lambda platform, server: clients[platform]
    )
    return accounts, clients["emby"], clients["jellyfin"]


def _policy(client):
    return client.get.return_value.json.return_value["Policy"]


def test_preview_and_apply_only_add_permitted_grants(pair):
    users, source, target = pair
    users[0].identity_link_source = "invitation"
    previous = _policy(target).copy()
    plan = sync.preview_sync(users)
    assert plan.changes == ["Add library Movies", "Allow downloads"]
    target.post.assert_not_called()
    sync.apply_sync(users, plan.token)
    source.post.assert_not_called()
    target.post.assert_called_once_with(
        "/Users/jellyfin-id/Policy",
        json={
            **previous,
            "EnabledFolders": ["j-only", "j"],
            "EnableContentDownloading": True,
        },
        allow_redirects=False,
    )
    _policy(target).update(target.post.call_args.kwargs["json"])
    preview = sync.preview_sync(users)
    assert not preview.changes
    sync.apply_sync(users, preview.token)
    assert target.post.call_count == 1


def test_unconfigured_or_mismatched_accounts_have_no_sync(pair, app, monkeypatch):
    users, source, _ = pair
    assert sync.sync_available(users)
    with monkeypatch.context() as ctx:
        ctx.setitem(app.config, "PORTAL_SYNC_PAIRS", "")
        assert not sync.sync_available(users)
    users[1].identity_link_source = "email"
    assert not sync.sync_available(users)
    users[1].identity_link_source = "manual"
    users[1].identity_id = None
    assert not sync.sync_available(users)
    with pytest.raises(sync.PortalSyncError):
        sync.preview_sync(users)
    source.get.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("is_admin", True),
        ("is_disabled", True),
        ("is_ldap_user", True),
        ("expires", datetime.now(UTC) - timedelta(hours=1)),
        ("remote_user_id", None),
        ("remote_user_id", "another-id"),
        ("token", "../other"),
    ],
)
def test_forbid_ineligible_local_accounts_before_mutation(pair, field, value):
    users, source, target = pair
    setattr(users[1], field, value)
    assert sync.password_accounts(users) == [users[0]]
    assert not sync.sync_available(users)
    with pytest.raises(sync.PortalSyncError):
        sync.change_password(users, [u.id for u in users], "changed-password")
    source.get.assert_not_called()
    target.get.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("IsAdministrator", True),
        ("IsAdministrator", None),
        ("IsDisabled", True),
        ("IsDisabled", None),
        ("AuthenticationProviderId", "LDAP.Provider"),
    ],
)
def test_revalidate_live_policy_before_powerful_actions(pair, field, value):
    users, _, target = pair
    _policy(target)[field] = value
    with pytest.raises(sync.PortalSyncError):
        sync.preview_sync(users)
    assert not sync.change_password(users, [users[1].id], "changed-password")[0].success
    target.post.assert_not_called()


@pytest.mark.parametrize(
    "alter",
    [
        {"Id": "wrong"},
        {"ConnectLinkType": "Guest"},
        {"Name": "stale"},
    ],
)
def test_guest_or_changed_remote_account_is_ineligible(pair, alter):
    users, source, _ = pair
    source.get.return_value.json.return_value.update(alter)
    assert not sync.change_password(users, [users[0].id], "changed-password")[0].success
    source.post.assert_not_called()


def test_password_card_options_require_explicit_link(pair):
    users, _, _ = pair
    emby, jellyfin = users
    assert sync.password_options(users) == {emby.id: [jellyfin], jellyfin.id: [emby]}
    emby.identity_link_source = None
    assert sync.password_options(users) == {emby.id: [], jellyfin.id: []}
    jellyfin.remote_user_id = None
    assert sync.password_options(users) == {emby.id: []}


def test_invalid_selection_and_unlinked_bulk_password_rejected(pair):
    users, source, target = pair
    for selected in ([], [users[0].id, -1], [users[0].id] * 2):
        with pytest.raises(sync.PortalSyncError):
            sync.change_password(users, selected, "changed-password")
    for password in ("too short", " " * 13, "x" * 129):
        with pytest.raises(sync.PortalSyncError):
            sync.change_password(users, [users[1].id], password)
    users[0].identity_link_source = None
    with pytest.raises(sync.PortalSyncError):
        sync.change_password(users, [u.id for u in users], "changed-password")
    source.get.assert_not_called()
    target.get.assert_not_called()


def test_bulk_password_partial_failure_does_not_log_secrets(pair, caplog):
    users, source, target = pair
    password = "changed-password"
    source.post.side_effect = RuntimeError(password)
    results = sync.change_password(users, [u.id for u in users], password)
    assert [(r.user, r.success) for r in results] == [
        (users[0], False),
        (users[1], True),
    ]
    assert password not in caplog.text
    assert password not in repr(results)
    for client in (source, target):
        assert client.post.call_args.kwargs["allow_redirects"] is False
        assert client.post.call_args.kwargs["json"]["NewPw"] == password


def test_tampered_expired_or_changed_preview_cannot_update(pair, monkeypatch):
    users, source, target = pair
    preview = sync.preview_sync(users)
    with pytest.raises(sync.PortalSyncError):
        sync.apply_sync(users, "bad" + preview.token)
    with monkeypatch.context() as ctx:
        ctx.setattr("itsdangerous.timed.TimestampSigner.get_timestamp", lambda self: 1)
        expired = sync.preview_sync(users)
    with pytest.raises(sync.PortalSyncError):
        sync.apply_sync(users, expired.token)
    _policy(source)["EnabledFolders"] = []
    with pytest.raises(sync.PortalSyncError):
        sync.apply_sync(users, preview.token)
    target.post.assert_not_called()


def test_duplicate_names_disabled_libraries_and_unlimited_source(pair):
    users, source, target = pair
    _policy(source)["EnableAllFolders"] = True
    target.libraries.return_value["other"] = "Movies"
    users[1].server.allow_live_tv = True
    for library in users[1].server.libraries:
        if library.name == "Shows":
            library.enabled = False
    plan = sync.preview_sync(users)
    assert plan.changes == ["Allow downloads", "Allow live TV"]
    sync.apply_sync(users, plan.token)
    assert target.post.call_args.kwargs["json"]["EnableAllFolders"] is False


def test_missing_library_data_and_uncertain_remote_write(pair):
    users, source, target = pair
    target.post.return_value.status_code = 307
    with pytest.raises(sync.PortalSyncError):
        sync.apply_sync(users, sync.preview_sync(users).token)
    source.libraries.return_value = {}
    with pytest.raises(sync.PortalSyncError):
        sync.preview_sync(users)
    assert target.post.call_count == 1


def test_admin_edit_during_lookup_blocks_whole_policy_write(pair):
    users, _, target = pair
    token = sync.preview_sync(users).token
    original = target.get.return_value.json.return_value
    changed = {**original, "Policy": {**original["Policy"], "EnableRemoteAccess": True}}
    target.get.return_value.json.side_effect = [original, changed]
    with pytest.raises(sync.PortalSyncError):
        sync.apply_sync(users, token)
    target.post.assert_not_called()


def test_real_clients_redact_password_on_transport_error(pair, monkeypatch, caplog):
    from app.services.media import client_base, service

    users, source, target = pair
    password = "private-password"
    transport = Mock()
    transport.request.side_effect = [
        source.get.return_value,
        RuntimeError(password),
        target.get.return_value,
        RuntimeError(password),
    ]
    monkeypatch.setattr(sync, "get_media_client", service.get_media_client)
    monkeypatch.setattr(client_base, "get_http_session", lambda: transport)
    for user in users:
        user.server.api_key = "test-api-key"
    results = sync.change_password(users, [u.id for u in users], password)
    assert not any(r.success for r in results)
    posts = [
        call
        for call in transport.request.call_args_list
        if call.args[0].lower() == "post"
    ]
    assert [call.args[1] for call in posts] == [
        "https://emby.test/Users/emby-id/Password",
        "https://jellyfin.test/Users/jellyfin-id/Password",
    ]
    assert all(call.kwargs["json"]["NewPw"] == password for call in posts)
    assert caplog.text.count("API request failed") == 2
    assert password not in caplog.text
