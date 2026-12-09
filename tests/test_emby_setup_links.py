"""Existing-account setup issuance preflights its exact target and is replay-safe."""

import re
from datetime import UTC, datetime, timedelta
from html import unescape
from unittest.mock import Mock

import pytest

from app.models import EmbyConnectSetup, EmbyConnectSetupAction, MediaServer, User
from app.services import emby_setup_links


@pytest.fixture
def setup_user(admin_client, session, monkeypatch):
    server = MediaServer(
        name="Existing Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="PRIVATE-ADMIN-KEY",
    )
    user = User(
        server=server,
        username="Existing Family",
        token="exact_remote-id",
        email="family@example.com",
        code="empty",
        accessible_libraries='["keep-library"]',
        notes="keep notes",
    )
    session.add(user)
    session.commit()
    remote = {
        "Id": user.token,
        "Policy": {"IsDisabled": False},
        "Private": "PRIVATE-RESPONSE",
    }
    transport = Mock(
        side_effect=lambda _client, method, path: (
            dict(remote) if method == "GET" and path == "/Users/" + user.token else None
        )
    )
    monkeypatch.setattr("app.services.emby_account_status.connect_request", transport)
    user._test_remote = remote
    user._test_transport = transport
    return user


def test_create_snapshots_exact_target_and_corrected_recipient_without_changing_user(
    setup_user,
):
    user = setup_user
    setup = emby_setup_links.create_or_reuse(user, "first", "corrected@example.com")
    assert re.fullmatch("[a-f0-9]{64}", setup.code)
    assert setup.user_id == user.id and setup.server_id == user.server_id
    assert setup.external_user_id == user.token and setup.username == user.username
    assert (
        setup.email == "family@example.com"
        and setup.recipient_email == "corrected@example.com"
    )
    assert setup.connect_email == "" and setup.state == "connect_details"
    assert setup.expires_at - setup.created_at == timedelta(days=7)
    assert (
        user.email == "family@example.com"
        and user.accessible_libraries == '["keep-library"]'
    )
    assert user.notes == "keep notes" and User.query.count() == 1


def test_same_and_different_form_tokens_reuse_without_retargting(setup_user):
    first = emby_setup_links.create_or_reuse(setup_user, "first", "first@example.com")
    assert (
        emby_setup_links.create_or_reuse(setup_user, "first", "wrong@example.com").id
        == first.id
    )
    assert (
        emby_setup_links.create_or_reuse(setup_user, "second", "other@example.com").id
        == first.id
    )
    assert first.recipient_email == "first@example.com"
    assert (
        EmbyConnectSetup.query.count() == 1
        and EmbyConnectSetupAction.query.count() == 2
    )


@pytest.mark.parametrize("state", ["complete", "support", "pending"])
def test_terminal_and_pending_links_reused_until_explicit_revocation(
    setup_user, session, state
):
    first = emby_setup_links.create_or_reuse(setup_user, "first")
    first.state = state
    first.expires_at = datetime.now(UTC) - timedelta(days=1)
    session.commit()
    with pytest.raises(ValueError, match="unavailable"):
        emby_setup_links.create_or_reuse(setup_user, "second")
    emby_setup_links.revoke(first)
    replacement = emby_setup_links.create_or_reuse(setup_user, "third")
    assert replacement.id != first.id and replacement.code != first.code
    assert first.state == state and first.revoked_at and first.active_key is None
    with pytest.raises(ValueError, match="unavailable"):
        emby_setup_links.create_or_reuse(setup_user, "first")
    assert EmbyConnectSetup.query.count() == 2


def test_aliases_share_remote_target_slot_without_reassigning(setup_user, session):
    first = emby_setup_links.create_or_reuse(setup_user, "first", "owner@example.com")
    alias = User(
        server=setup_user.server,
        username="Alias",
        token=setup_user.token,
        email="alias@example.com",
        code="empty",
    )
    session.add(alias)
    session.commit()
    reused = emby_setup_links.create_or_reuse(alias, "alias-key", alias.email)
    assert reused.id == first.id and reused.user_id == setup_user.id
    assert (
        reused.username == setup_user.username
        and reused.recipient_email == "owner@example.com"
    )
    assert first in emby_setup_links.history(alias)
    with pytest.raises(ValueError, match="selected user"):
        emby_setup_links.create_or_reuse(alias, "first")


@pytest.mark.parametrize(
    "value", ["", "../other", "a/b", "a?token=SECRET", "x" * 65, "é"]
)
def test_invalid_remote_id_never_issues(setup_user, value):
    setup_user.token = value
    with pytest.raises(ValueError, match="valid server account"):
        emby_setup_links.create_or_reuse(setup_user, "bad")
    assert EmbyConnectSetup.query.count() == 0


def test_non_emby_never_issues(setup_user):
    setup_user.server.server_type = "plex"
    with pytest.raises(ValueError):
        emby_setup_links.create_or_reuse(setup_user, "bad")


def test_deleted_setup_tombstone_prevents_recreation(setup_user, session):
    setup = emby_setup_links.create_or_reuse(setup_user, "first")
    session.delete(setup)
    session.commit()
    with pytest.raises(ValueError, match="removed setup"):
        emby_setup_links.create_or_reuse(setup_user, "first")
    assert EmbyConnectSetup.query.count() == 0
    assert session.get(EmbyConnectSetupAction, "first").setup_id is None


@pytest.mark.parametrize("lease", ["operation", "email"])
def test_revoke_blocks_active_leases_and_allows_expired_ones(
    setup_user, session, lease
):
    setup = emby_setup_links.create_or_reuse(setup_user, "first")
    setup.connect_pin_secret = "encrypted-pin"
    setup.connect_pin_created_at = datetime.now(UTC)
    if lease == "operation":
        setup.locked_at = datetime.now(UTC)
    else:
        setup.email_status = "sending"
        setup.email_attempted_at = datetime.now(UTC)
    session.commit()
    with pytest.raises(ValueError, match="running"):
        emby_setup_links.revoke(setup)
    assert setup.active_key and setup.connect_pin_secret
    if lease == "operation":
        setup.locked_at = datetime.now(UTC) - timedelta(minutes=11)
    else:
        setup.email_attempted_at = datetime.now(UTC) - timedelta(minutes=11)
    session.commit()
    emby_setup_links.revoke(setup)
    assert setup.revoked_at and setup.active_key is None
    assert setup.connect_pin_secret is None and setup.connect_pin_created_at is None
    assert (
        setup.external_user_id == setup_user.token and setup.state == "connect_details"
    )


def action_token(html, action):
    forms = re.findall(r"<form\b.*?</form>", html, re.S)
    form = next(
        form
        for form in forms
        if re.search(r'name="action"\s+value="' + re.escape(action) + '"', form)
    )
    return unescape(re.search(r'name="action_token"\s+value="([^"]+)"', form).group(1))


@pytest.fixture
def admin_setup(setup_user, monkeypatch):
    from app.services import emby_setup_email

    send = Mock(return_value=None)
    monkeypatch.setattr(emby_setup_email, "send_setup", send)
    monkeypatch.setattr(
        emby_setup_email,
        "link",
        lambda setup: "https://wizarr.example.com/emby/setup/" + setup.code,
    )
    return setup_user, send


def endpoint(user):
    return f"/user/{user.id}/emby-connect-setup"


def generate(admin_client, user, recipient="corrected@example.com"):
    page = admin_client.get(endpoint(user))
    token = action_token(page.text, "generate")
    return admin_client.post(
        endpoint(user),
        data={
            "action": "generate",
            "action_token": token,
            "recipient_email": recipient,
        },
    )


def test_admin_get_is_read_only_and_generate_never_sends(admin_client, admin_setup):
    user, send = admin_setup
    page = admin_client.get(endpoint(user))
    assert page.status_code == 200 and page.headers["Cache-Control"] == "no-store"
    assert 'value="family@example.com"' in page.text
    assert EmbyConnectSetup.query.count() == 0
    response = generate(admin_client, user)
    setup = EmbyConnectSetup.query.one()
    assert f"ECS-{setup.id}" in response.text and setup.code in response.text
    assert user.token not in response.text and "PRIVATE-ADMIN-KEY" not in response.text
    send.assert_not_called()


def test_only_explicit_send_dispatches_mail_with_own_purpose_token(
    admin_client, admin_setup
):
    user, send = admin_setup
    response = generate(admin_client, user)
    setup = EmbyConnectSetup.query.one()
    create_token = action_token(response.text, "generate")
    bad = admin_client.post(
        endpoint(user),
        data={"action": "send", "setup_id": setup.id, "action_token": create_token},
    )
    assert "expired" in bad.text
    send.assert_not_called()
    good = admin_client.post(
        endpoint(user),
        data={
            "action": "send",
            "setup_id": setup.id,
            "action_token": action_token(response.text, "send"),
        },
    )
    assert good.status_code == 200
    send.assert_called_once()
    assert send.call_args.args[0].id == setup.id


def test_admin_revoke_invalidates_link_without_deleting_history(
    admin_client, admin_setup
):
    user, send = admin_setup
    response = generate(admin_client, user)
    setup = EmbyConnectSetup.query.one()
    response = admin_client.post(
        endpoint(user),
        data={
            "action": "revoke",
            "setup_id": setup.id,
            "action_token": action_token(response.text, "revoke"),
        },
    )
    assert "Revoked" in response.text and setup.revoked_at
    assert f'id="emby-setup-url-{setup.id}"' not in response.text
    assert EmbyConnectSetup.query.count() == 1
    send.assert_not_called()


def test_admin_setup_requires_login_csrf_and_valid_target(
    app, admin_client, admin_setup, monkeypatch
):
    user, send = admin_setup
    assert app.test_client().get(endpoint(user)).status_code in (302, 401)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert (
        admin_client.post(endpoint(user), data={"action": "generate"}).status_code
        == 400
    )
    send.assert_not_called()


def test_concurrent_forms_issue_one_target_link(app, setup_user, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from app.extensions import db

    user_id = setup_user.id
    barrier = Barrier(2, timeout=5)
    real_flush = db.session.flush

    def collide_first_insert(*args, **kwargs):
        if any(isinstance(row, EmbyConnectSetup) for row in db.session.new):
            barrier.wait()
        return real_flush(*args, **kwargs)

    monkeypatch.setattr(db.session, "flush", collide_first_insert)

    def issue(index):
        with app.app_context():
            user = db.session.get(User, user_id)
            return emby_setup_links.create_or_reuse(
                user, f"concurrent-{index}", "family@example.com"
            ).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(issue, range(2)))
    assert ids[0] == ids[1]
    assert EmbyConnectSetup.query.count() == 1
    assert EmbyConnectSetupAction.query.count() == 2


def test_orphan_slot_is_history_only_until_explicit_revocation(
    admin_client, admin_setup, session
):
    user, send = admin_setup
    old = emby_setup_links.create_or_reuse(user, "old", user.email)
    server_id, external_id = user.server_id, user.token
    session.delete(user)
    session.commit()
    replacement = User(
        server_id=server_id,
        username="Replacement row",
        token=external_id,
        code="empty",
        email="owner@example.com",
    )
    session.add(replacement)
    session.commit()
    assert old.user_id is None
    with pytest.raises(ValueError, match="unavailable"):
        emby_setup_links.create_or_reuse(replacement, "new")
    response = admin_client.get(endpoint(replacement))
    assert f"ECS-{old.id}" in response.text
    assert f'id="emby-setup-url-{old.id}"' not in response.text
    assert "Send setup email" not in response.text
    assert "Revoke setup link" in response.text
    assert "Account changed — review" in response.text
    assert not emby_setup_links.is_current_target(old, replacement)
    emby_setup_links.revoke(old)
    fresh = emby_setup_links.create_or_reuse(replacement, "fresh")
    assert fresh.id != old.id and fresh.user_id == replacement.id
    send.assert_not_called()


def test_admin_cannot_send_or_revoke_unrelated_users_setup(
    admin_client, admin_setup, session
):
    user, send = admin_setup
    first = generate(admin_client, user)
    setup = EmbyConnectSetup.query.one()
    other = User(
        server=user.server, username="Other", token="different-remote-id", code="empty"
    )
    session.add(other)
    session.commit()
    for action in ("send", "revoke"):
        response = admin_client.post(
            endpoint(other),
            data={
                "action": action,
                "setup_id": setup.id,
                "action_token": action_token(first.text, action),
            },
        )
        assert response.status_code == 404
    assert setup.revoked_at is None
    send.assert_not_called()


def test_admin_completed_setup_shows_safe_failure_history_without_send(
    admin_client, admin_setup, session
):
    user, send = admin_setup
    setup = emby_setup_links.create_or_reuse(user, "first", user.email)
    setup.state = "complete"
    setup.diagnostic_stage = "verify_link"
    setup.diagnostic_code = "http"
    setup.diagnostic_http_status = 401
    setup.diagnostic_at = datetime.now(UTC)
    setup.last_checked_at = datetime.now(UTC)
    session.commit()
    html = admin_client.get(endpoint(user)).text
    assert "Connect verified" in html
    assert "Send setup email" not in html
    assert "Last automatic status check" in html
    assert "Verifying the Emby Connect link" in html and "HTTP 401" in html
    assert "Emby denied access" in html
    assert "PRIVATE" not in html and user.token not in html
    assert setup.diagnostic_http_status == 401
    send.assert_not_called()


def test_admin_diagnostics_never_echoes_unknown_codes_or_stages(
    admin_client, admin_setup, session
):
    user, _send = admin_setup
    setup = emby_setup_links.create_or_reuse(user, "first")
    setup.diagnostic_stage = "PRIVATE-STAGE"
    setup.diagnostic_code = "PRIVATE-RESPONSE"
    setup.diagnostic_http_status = 9999
    session.commit()
    html = admin_client.get(endpoint(user)).text
    assert "Last recorded failure" in html
    assert "PRIVATE" not in html and "HTTP 9999" not in html


@pytest.mark.parametrize(
    "state", ["unlinked", "linked", "pending", "verified", "unavailable", "review"]
)
def test_live_fragment_actions_follow_exact_account_evidence(
    admin_client, admin_setup, session, state
):
    from app.services.emby_connect import ConnectAPIError

    user, _send = admin_setup
    if state in {"pending", "verified"}:
        setup = emby_setup_links.create_or_reuse(user, "snapshot", user.email)
        setup.connect_name = "connect-family"
        setup.state = "pending" if state == "pending" else "complete"
        setup.link_is_pending = state == "pending"
        setup.link_is_new_user_invitation = False
        session.commit()
    if state in {"linked", "pending", "verified"}:
        user._test_remote.update(
            ConnectUserName="connect-family", ConnectLinkType="LinkedUser"
        )
    elif state == "review":
        user._test_remote.update(
            ConnectUserName="connect-family", ConnectLinkType="Guest"
        )
    elif state == "unavailable":
        user._test_transport.side_effect = ConnectAPIError(401)
    user._test_transport.reset_mock()
    response = admin_client.get(f"/user/{user.id}/emby-connect-status")
    assert (
        response.status_code == 200 and response.headers["Cache-Control"] == "no-store"
    )
    assert f'data-connect-state="{state}"' in response.text
    assert ("Set up Emby Connect" in response.text) is (state == "unlinked")
    assert ("Verify Connect access" in response.text) is (
        state in {"linked", "pending"}
    )
    assert "View status / history" in response.text
    if state in {"unavailable", "review"}:
        assert "Retry status" in response.text
    if state == "unavailable":
        assert "Unable to check status" in response.text and "HTTP 401" in response.text
    assert "PRIVATE" not in response.text and user.token not in response.text
    user._test_transport.assert_called_once()
    assert user._test_transport.call_args.args[1:] == ("GET", "/Users/" + user.token)


def test_card_initially_waits_and_defers_status_until_visible(
    admin_client, admin_setup
):
    user, _send = admin_setup
    user._test_transport.reset_mock()
    response = admin_client.get("/users/table")
    assert "Waiting to check when visible…" in response.text
    assert "Set up Emby Connect" not in response.text
    assert (
        'hx-trigger="intersect once queue:none, refreshStatus queue:none"' in response.text
        and 'hx-target="this"' in response.text
    )
    assert f"/user/{user.id}/emby-connect-status" in response.text
    user._test_transport.assert_not_called()


def test_modal_hides_setup_copy_and_send_when_account_linked_or_unavailable(
    admin_client, admin_setup, session
):
    from app.services.emby_connect import ConnectAPIError

    user, send = admin_setup
    setup = emby_setup_links.create_or_reuse(user, "before-link", user.email)
    user._test_remote.update(
        ConnectUserName="family-connected", ConnectLinkType="LinkedUser"
    )
    response = admin_client.get(endpoint(user))
    assert 'data-live-connect-status="linked"' in response.text
    assert (
        "Generate setup link" not in response.text
        and "Copy setup link" not in response.text
    )
    assert "Send setup email" not in response.text
    assert "Generate verification link" not in response.text
    assert "Revoke" in response.text
    # Saved history alone cannot authorize copying a link against a different live account.
    assert f'id="emby-setup-url-{setup.id}"' not in response.text
    user._test_transport.side_effect = ConnectAPIError(code="timeout")
    response = admin_client.get(endpoint(user))
    assert 'data-live-connect-status="unavailable"' in response.text
    assert "Generate verification link" not in response.text
    assert (
        "Generate setup link" not in response.text
        and "Send setup email" not in response.text
    )
    assert f"ECS-{setup.id}" in response.text and "Revoke setup link" in response.text
    response = admin_client.post(
        endpoint(user),
        data={
            "action": "revoke",
            "setup_id": setup.id,
            "action_token": action_token(response.text, "revoke"),
        },
    )
    assert setup.revoked_at and "Revoked" in response.text
    send.assert_not_called()


def test_verification_actions_use_separate_tokens_and_checkpoint(
    admin_client, admin_setup
):
    user, send = admin_setup
    normal_page = admin_client.get(endpoint(user))
    normal_token = action_token(normal_page.text, "generate")
    user._test_remote.update(
        ConnectUserName="family-connected", ConnectLinkType="LinkedUser"
    )
    page = admin_client.get(endpoint(user))
    bad = admin_client.post(
        endpoint(user), data={"action": "generate_verify", "action_token": normal_token}
    )
    assert "expired" in bad.text and EmbyConnectSetup.query.count() == 0
    response = admin_client.post(
        endpoint(user),
        data={
            "action": "generate_verify",
            "action_token": action_token(page.text, "generate_verify"),
            "recipient_email": "owner@example.com",
        },
    )
    setup = EmbyConnectSetup.query.one()
    assert setup.connect_name == "family-connected"
    assert (
        "Copy verification link" in response.text
        and "Send verification email" in response.text
    )
    assert (
        "Copy setup link" not in response.text
        and "Send setup email" not in response.text
    )
    token = action_token(response.text, "send_verify")
    bad = admin_client.post(
        endpoint(user),
        data={"action": "send", "setup_id": setup.id, "action_token": token},
    )
    assert "expired" in bad.text
    send.assert_not_called()
    admin_client.post(
        endpoint(user),
        data={"action": "send_verify", "setup_id": setup.id, "action_token": token},
    )
    send.assert_called_once()
    assert send.call_args.kwargs == {"verification": True}


def test_modal_refresh_hides_stale_normal_setup_after_live_link_change(
    admin_client, admin_setup
):
    user, _send = admin_setup
    assert "Generate setup link" in admin_client.get(endpoint(user)).text
    user._test_remote.update(ConnectUserName="connected", ConnectLinkType="LinkedUser")
    html = admin_client.get(endpoint(user)).text
    assert "Generate setup link" not in html and "Generate verification link" in html
    assert "Refresh status" in html and "Current Emby status" in html


def test_status_endpoint_requires_login_and_uses_no_global_fragment_ids(
    app, admin_client, admin_setup
):
    user, _send = admin_setup
    path = f"/user/{user.id}/emby-connect-status"
    user._test_transport.reset_mock()
    assert app.test_client().get(path).status_code in (302, 401)
    user._test_transport.assert_not_called()
    html = admin_client.get(path).text
    assert 'hx-target="this"' in html
    assert 'id="emby-account-status' not in html


@pytest.mark.parametrize("saved_state", ["support", "linking", "complete"])
def test_history_needing_review_or_completed_never_exposes_saved_link(
    admin_client, admin_setup, session, saved_state
):
    user, send = admin_setup
    setup = emby_setup_links.create_or_reuse(user, "before-failure", user.email)
    setup.state = saved_state
    session.commit()
    html = admin_client.get(endpoint(user)).text
    assert f"ECS-{setup.id}" in html
    assert "Copy setup link" not in html and "Send setup email" not in html
    assert f'id="emby-setup-url-{setup.id}"' not in html
    assert "Revoke setup link" in html
    send.assert_not_called()


@pytest.mark.parametrize("suffix", ["emby-connect-status", "emby-connect-setup"])
@pytest.mark.parametrize("change", ["delete", "server_type", "remote_id", "server"])
def test_live_admin_read_fails_closed_if_selected_account_changes(
    admin_client, admin_setup, session, suffix, change
):
    user, send = admin_setup
    user_id = user.id
    remote_before = dict(user._test_remote)

    def changed_during_read(_client, _method, _path):
        if change == "delete":
            session.delete(user)
        elif change == "server_type":
            user.server.server_type = "plex"
        elif change == "remote_id":
            user.token = "different-user"
        else:
            server = MediaServer(
                name="Changed target",
                server_type="emby",
                url="http://other.invalid",
                api_key="OTHER-PRIVATE",
            )
            session.add(server)
            user.server = server
        session.commit()
        return remote_before

    user._test_transport.side_effect = changed_during_read
    response = admin_client.get(f"/user/{user_id}/{suffix}")
    assert response.status_code == (404 if change == "delete" else 400)
    assert (
        "Generate setup link" not in response.text
        and "Set up Emby Connect" not in response.text
    )
    assert "PRIVATE" not in response.text
    assert EmbyConnectSetup.query.count() == 0
    send.assert_not_called()


@pytest.mark.parametrize("state", ["support", "linking", "complete", "expired"])
def test_unusable_active_record_hides_generation_until_revoked(
    admin_client, admin_setup, session, state
):
    user, _send = admin_setup
    setup = emby_setup_links.create_or_reuse(user, "original", user.email)
    if state == "expired":
        setup.expires_at = datetime.now(UTC) - timedelta(days=1)
    else:
        setup.state = state
    session.commit()
    html = admin_client.get(endpoint(user)).text
    assert "Generate setup link" not in html
    assert "Revoke setup link" in html
    emby_setup_links.revoke(setup)
    html = admin_client.get(endpoint(user)).text
    assert "Generate setup link" in html


def test_compatible_active_record_can_reuse_form(admin_client, admin_setup):
    user, _send = admin_setup
    emby_setup_links.create_or_reuse(user, "compatible", user.email)
    html = admin_client.get(endpoint(user)).text
    assert "Generate setup link" in html and "Copy setup link" in html


def test_linked_normal_record_requires_revoke_before_verification_generation(
    admin_client, admin_setup
):
    user, _send = admin_setup
    setup = emby_setup_links.create_or_reuse(user, "normal", user.email)
    user._test_remote.update(
        ConnectUserName="linked-account", ConnectLinkType="LinkedUser"
    )
    html = admin_client.get(endpoint(user)).text
    assert "Generate verification link" not in html
    assert "does not match the current Connect account" in html
    assert "Revoke setup link" in html
    emby_setup_links.revoke(setup)
    html = admin_client.get(endpoint(user)).text
    assert "Generate verification link" in html
