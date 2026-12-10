"""Explicit Plex account selection must be scoped, read-only, and recoverable."""

# Imported pytest fixture is injected by parameter name.
# ruff: noqa: F811

from datetime import UTC, datetime

import pytest

from app.blueprints.watchstate import routes
from app.models import User, WatchStateDiscovery, WatchStateLink
from tests.test_watchstate import pair  # noqa: F401


@pytest.fixture
def unresolved(session, pair, monkeypatch):
    source, target, api = pair
    link = WatchStateLink(
        plex_user_id=source.id,
        emby_user_id=target.id,
        action="copy",
        state="error",
        message="Select and confirm the exact Plex account; Wizarr could not verify it automatically.",
    )
    session.add(link)
    session.commit()
    reads = []

    def candidates(account):
        reads.append(account.id)
        return [
            {
                "id": "42",
                "name": "Family",
                "title": "Family Display",
                "email": "family@example.com",
                "token": "MUST-NOT-RENDER",
            }
        ]

    monkeypatch.setattr(routes, "list_plex_candidates", candidates)
    return source.id, target.id, link.id, api, reads


def choose(client, source_id, link_id):
    return client.post(
        f"/users/{source_id}/watchstate",
        data={"action": "choose_plex", "link_id": link_id},
    )


def test_plex_picker_requires_admin_and_csrf(
    app, admin_client, unresolved, monkeypatch
):
    source_id, _, link_id, api, reads = unresolved
    assert choose(app.test_client(), source_id, link_id).status_code in (302, 401, 403)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert choose(admin_client, source_id, link_id).status_code == 400
    assert reads == []
    assert api.jobs == api.writes == []


def test_plex_picker_is_read_only_and_keeps_choices_stable(
    admin_client, session, unresolved
):
    source_id, _, link_id, api, reads = unresolved
    response = choose(admin_client, source_id, link_id)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'value="42"' in body
    assert "family@example.com" in body
    assert "Confirm Plex account and create match" in body
    assert 'data-needs-check="false"' in body
    assert "MUST-NOT-RENDER" not in body
    assert "WATCHSTATE-SECRET" not in body
    assert "Console command history" not in body
    assert reads == [source_id]
    assert session.get(WatchStateLink, link_id).state == "error"
    assert session.get(WatchStateLink, link_id).plex_remote_id is None
    assert WatchStateDiscovery.query.count() == 0
    assert api.jobs == api.writes == api.patch_calls == []


def test_confirmed_plex_selection_queues_only_matching(
    admin_client, session, unresolved
):
    source_id, _, link_id, api, reads = unresolved
    response = admin_client.post(
        f"/users/{source_id}/watchstate",
        data={"action": "create", "link_id": link_id, "plex_remote_id": "42"},
    )
    assert response.status_code == 302
    link = session.get(WatchStateLink, link_id)
    assert link.state == "queued"
    assert link.action == "create"
    assert link.mode == "map"
    assert link.plex_remote_id == "42"
    assert reads == [source_id]
    assert api.jobs == api.writes == api.patch_calls == []


@pytest.mark.parametrize("remote_id", ["not-an-id", "999"])
def test_plex_selection_rejects_invalid_id(
    admin_client, session, unresolved, remote_id
):
    source_id, _, link_id, api, _reads = unresolved
    response = admin_client.post(
        f"/users/{source_id}/watchstate",
        data={"action": "create", "link_id": link_id, "plex_remote_id": remote_id},
    )
    assert response.status_code == 200
    assert (
        "Choose a valid Plex account from the current account list."
        in response.get_data(as_text=True)
    )
    assert session.get(WatchStateLink, link_id).state == "error"
    assert session.get(WatchStateLink, link_id).plex_remote_id is None
    assert 'value="42"' in response.get_data(as_text=True)
    assert 'data-needs-check="false"' in response.get_data(as_text=True)
    assert api.jobs == api.writes == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("identity", "family"),
        ("plex_backend", "plex"),
        ("emby_backend", "emby"),
        ("plex_server_uuid", "plex-uuid"),
        ("emby_server_uuid", "emby-uuid"),
        ("emby_remote_id", "emby-user"),
        ("instance_url", "http://watchstate.invalid"),
        ("mode", "two_way"),
        ("command", "state:import --user family"),
        ("command_token", "saved-job-token"),
        (
            "command_submitted_at",
            datetime(2026, 12, 9, tzinfo=UTC).replace(tzinfo=None),
        ),
        ("original_flags", {"plex": {"import": True}}),
        ("result_details", {"import": {"status": "failed"}}),
        ("state", "importing"),
        ("phase", "uncertain"),
    ],
)
def test_plex_picker_rejects_established_or_active_links(
    admin_client, session, unresolved, field, value
):
    source_id, _, link_id, api, reads = unresolved
    setattr(session.get(WatchStateLink, link_id), field, value)
    session.commit()
    response = choose(admin_client, source_id, link_id)
    assert response.status_code == 200
    assert "Confirm Plex account and create match" not in response.get_data(
        as_text=True
    )
    assert reads == []
    assert api.jobs == api.writes == []


def test_plex_picker_rejects_unrelated_user(admin_client, session, unresolved):
    source_id, _, link_id, api, reads = unresolved
    source = session.get(User, source_id)
    outsider = User(
        username="Other",
        email="other@example.com",
        token="OTHER",
        code="other",
        server_id=source.server_id,
    )
    session.add(outsider)
    session.commit()
    assert choose(admin_client, outsider.id, link_id).status_code == 404
    assert reads == []
    assert api.jobs == api.writes == []


def test_access_failure_does_not_direct_user_back_to_account_selection(
    admin_client, session, unresolved
):
    source_id, _, link_id, api, _reads = unresolved
    link = session.get(WatchStateLink, link_id)
    link.plex_remote_id = "42"
    link.message = (
        "WatchState found the selected Plex user but returned no usable access token. "
        "Check this user's server sharing and configure their access in WatchState, then retry here."
    )
    session.commit()
    body = admin_client.get(f"/users/{source_id}/watchstate").get_data(as_text=True)
    assert "No sync was started." in body
    assert "no usable access token" in body
    assert "Confirm the Plex account below" not in body
    assert "Console command history" not in body
    assert api.jobs == api.writes == []


def test_command_history_help_only_shows_for_a_real_command(
    admin_client, session, unresolved
):
    source_id, _, link_id, _api, _reads = unresolved
    body = admin_client.get(f"/users/{source_id}/watchstate").get_data(as_text=True)
    assert "Console command history" not in body
    link = session.get(WatchStateLink, link_id)
    link.command = "state:import --user family --select-backend plex"
    link.message = "Plex import failed."
    link.result_details = {
        "import": {"status": "failed", "reason": "The command failed.", "exit_code": 3}
    }
    session.commit()
    body = admin_client.get(f"/users/{source_id}/watchstate").get_data(as_text=True)
    assert "Console command history" in body
    assert "Command exit code" in body


def test_plex_picker_confirmation_rejects_duplicate_remote_id(
    admin_client, session, unresolved, monkeypatch
):
    source_id, _, link_id, api, _reads = unresolved
    choice = {"id": "42", "name": "Family", "email": "family@example.com"}
    monkeypatch.setattr(
        routes, "list_plex_candidates", lambda _: [choice, dict(choice)]
    )
    response = admin_client.post(
        f"/users/{source_id}/watchstate",
        data={"action": "create", "link_id": link_id, "plex_remote_id": "42"},
    )
    assert response.status_code == 200
    assert "Choose a valid Plex account" in response.get_data(as_text=True)
    assert session.get(WatchStateLink, link_id).state == "error"
    assert api.jobs == api.writes == []


def test_plex_picker_can_correct_unverified_selection(
    admin_client, session, unresolved
):
    source_id, _, link_id, api, _reads = unresolved
    session.get(WatchStateLink, link_id).plex_remote_id = "999"
    session.commit()
    response = admin_client.post(
        f"/users/{source_id}/watchstate",
        data={"action": "create", "link_id": link_id, "plex_remote_id": "42"},
    )
    assert response.status_code == 302
    assert session.get(WatchStateLink, link_id).plex_remote_id == "42"
    assert session.get(WatchStateLink, link_id).action == "create"
    assert api.jobs == api.writes == []


@pytest.mark.parametrize("saved_id", [None, "999"])
def test_explicit_selection_cannot_overwrite_partial_command_history(
    admin_client, session, unresolved, saved_id
):
    source_id, _, link_id, api, _reads = unresolved
    link = session.get(WatchStateLink, link_id)
    link.plex_remote_id = saved_id
    link.command = "state:import --user family"
    session.commit()
    response = admin_client.post(
        f"/users/{source_id}/watchstate",
        data={"action": "create", "link_id": link_id, "plex_remote_id": "42"},
    )
    assert response.status_code == 200
    assert "different Plex user ID" in response.get_data(as_text=True)
    link = session.get(WatchStateLink, link_id)
    assert link.plex_remote_id == saved_id
    assert link.command == "state:import --user family"
    assert link.state == "error"
    assert api.jobs == api.writes == []
