"""Read-only recovery of counts from the exact saved, completed export job."""

import copy
from datetime import UTC, datetime

import pytest

from app.extensions import db
from app.models import Settings, WatchStateLink
from app.services import watchstate as service
from tests.test_watchstate import pair  # noqa: F401
from tests.test_watchstate_output import (
    PUSH_TEMPLATE,
    WATCHED_TEMPLATE,
    callback_fields,
    callback_record,
    export_jsonl,
)


@pytest.fixture
def saved_export(pair):  # noqa: F811
    source, target, api = pair
    token = "a" * 64
    command = "state:export --user family --select-backend emby_target --force-full -v --jsonl"
    link = WatchStateLink(
        plex_user=source,
        emby_user=target,
        identity="family",
        plex_backend="plex_source",
        emby_backend="emby_target",
        instance_url=service.config()["url"],
        state="ready",
        action="copy",
        phase=None,
        command=command,
        command_token=token,
        message=service.COPY_COMPLETED_MESSAGE,
        updated_at=datetime(2026, 12, 9, 12, tzinfo=UTC).replace(tzinfo=None),
        result_details={
            "import": {"status": "completed", "finished_at": "2026-12-09T11:00:00Z"},
            "export": {
                "status": "completed",
                "reason": None,
                "exit_code": 0,
                "finished_at": "2026-12-09T12:00:00Z",
                "export_count_status": "unavailable",
            },
        },
    )
    db.session.add(link)
    db.session.commit()
    api.jobs = [
        {
            "token": token,
            "command": command,
            "status": "completed",
            "exit_code": 0,
            "outcome": "success",
        }
    ]
    records = []
    for number in range(2):
        fields = callback_fields(f"movie-{number}")
        records.extend(
            [
                callback_record(WATCHED_TEMPLATE, fields),
                callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
            ]
        )
    api.outputs[token] = export_jsonl(records, no_changes=False)
    return link, api


def test_refresh_reads_saved_job_and_preserves_operation_metadata(saved_export):
    link, api = saved_export
    before = {
        key: copy.deepcopy(getattr(link, key))
        for key in (
            "updated_at",
            "state",
            "message",
            "command",
            "command_token",
            "phase",
            "result_details",
        )
    }
    jobs = copy.deepcopy(api.jobs)
    service.refresh_export_result(link)
    assert link.result_details["export"]["export_counts"]["watched_updates"] == 2
    assert link.result_details["export"]["export_count_status"] == "confirmed"
    assert link.result_details["import"] == before["result_details"]["import"]
    for key in ("finished_at", "exit_code"):
        assert (
            link.result_details["export"][key]
            == before["result_details"]["export"][key]
        )
    for key in before.keys() - {"result_details"}:
        assert getattr(link, key) == before[key]
    assert api.jobs == jobs and api.writes == api.patch_calls == []
    assert "Synthetic Film" not in str(link.result_details)


@pytest.mark.parametrize(
    "field,value",
    [
        ("state", "exporting"),
        ("action", "two_way"),
        ("phase", "export"),
        ("command_token", None),
        (
            "command",
            "state:import --user family --select-backend plex_source --force-full",
        ),
        ("original_flags", {"pending": True}),
    ],
)
def test_refresh_is_unavailable_for_other_or_active_operations(
    saved_export, field, value
):
    link, api = saved_export
    setattr(link, field, value)
    db.session.commit()
    assert not service.can_refresh_export_result(link)
    with pytest.raises(ValueError, match="completed saved command"):
        service.refresh_export_result(link)
    assert api.writes == api.patch_calls == []


@pytest.mark.parametrize(
    "problem", ["expired", "command", "running", "instance", "scope"]
)
def test_refresh_rejects_unverifiable_history_without_changes(saved_export, problem):
    link, api = saved_export
    if problem == "expired":
        api.jobs = []
    elif problem == "command":
        api.jobs[0]["command"] += " --other"
    elif problem == "running":
        api.jobs[0]["status"] = "running"
    elif problem == "instance":
        link.instance_url = "http://another-watchstate.invalid"
        db.session.commit()
    else:
        api.outputs[link.command_token] = (
            "Export mode ended for 'other: different' in '1.2's."
        )
    original = copy.deepcopy(link.result_details)
    with pytest.raises(ValueError):
        service.refresh_export_result(link)
    db.session.refresh(link)
    assert link.result_details == original
    assert link.state == "ready" and api.writes == api.patch_calls == []


def test_refresh_cannot_overwrite_a_concurrently_queued_operation(
    saved_export, monkeypatch
):
    link, api = saved_export
    old_output = api.outputs[link.command_token]
    link_id = link.id

    def output(_token):
        WatchStateLink.query.filter_by(id=link_id).update(
            {
                "state": "queued",
                "command_token": None,
                "command": None,
                "result_details": {"new_operation": True},
            },
            synchronize_session=False,
        )
        db.session.commit()
        return old_output

    monkeypatch.setattr(api, "command_output", output)
    with pytest.raises(ValueError, match="operation changed"):
        service.refresh_export_result(link)
    db.session.refresh(link)
    assert link.state == "queued" and link.command_token is None
    assert link.result_details == {"new_operation": True}
    assert api.writes == api.patch_calls == []


def test_refresh_rechecks_instance_after_output_read(saved_export, monkeypatch):
    link, api = saved_export
    old_output = api.outputs[link.command_token]
    before = copy.deepcopy(link.result_details)

    def output(_token):
        Settings.query.filter_by(key="watchstate_url").update(
            {"value": "http://changed.invalid"}
        )
        db.session.commit()
        return old_output

    monkeypatch.setattr(api, "command_output", output)
    with pytest.raises(ValueError, match="connection changed"):
        service.refresh_export_result(link)
    assert db.session.get(WatchStateLink, link.id).result_details == before
    assert api.writes == api.patch_calls == []


def test_admin_route_refreshes_without_enqueue_and_reports_expired_history(
    admin_client, saved_export, monkeypatch
):
    link, api = saved_export
    monkeypatch.setattr(
        service, "queue_pair", lambda *_: pytest.fail("Refresh must not enqueue")
    )
    url = f"/users/{link.plex_user_id}/watchstate"
    response = admin_client.post(
        url, data={"action": "refresh_export_result", "link_id": link.id}
    )
    assert response.status_code == 302
    db.session.refresh(link)
    assert link.result_details["export"]["export_counts"]["watched_updates"] == 2
    api.jobs = []
    response = admin_client.post(
        url, data={"action": "refresh_export_result", "link_id": link.id}
    )
    assert response.status_code == 200
    assert "Saved export history is no longer available" in response.text
    assert "WATCHSTATE-SECRET" not in response.text
    assert api.writes == api.patch_calls == []


def test_saved_export_refresh_requires_authenticated_admin(client, saved_export):
    link, api = saved_export
    response = client.post(
        f"/users/{link.plex_user_id}/watchstate",
        data={"action": "refresh_export_result", "link_id": link.id},
    )
    assert response.status_code in (302, 401, 403)
    assert api.writes == api.patch_calls == []


def test_completed_export_with_json_null_restored_flags_can_refresh(saved_export):
    link, _api = saved_export
    link.original_flags = {"temporary": True}
    db.session.commit()
    link.original_flags = None
    db.session.commit()
    service.refresh_export_result(link)
    assert link.result_details["export"]["export_counts"]["watched_updates"] == 2


def test_refresh_preserves_known_counts_when_history_is_no_longer_countable(
    saved_export,
):
    link, api = saved_export
    service.refresh_export_result(link)
    original = copy.deepcopy(link.result_details)
    api.outputs[link.command_token] = (
        "Export mode ended for 'family: emby_target' in '1.2's."
    )
    with pytest.raises(ValueError, match="does not contain verifiable update counts"):
        service.refresh_export_result(link)
    db.session.refresh(link)
    assert link.result_details == original


def test_refresh_does_not_overwrite_new_restore_journal(saved_export, monkeypatch):
    link, api = saved_export
    old_output = api.outputs[link.command_token]
    link_id = link.id
    before = copy.deepcopy(link.result_details)

    def output(_token):
        WatchStateLink.query.filter_by(id=link_id).update(
            {"original_flags": {"new": True}}, synchronize_session=False
        )
        db.session.commit()
        return old_output

    monkeypatch.setattr(api, "command_output", output)
    with pytest.raises(ValueError, match="operation changed"):
        service.refresh_export_result(link)
    db.session.refresh(link)
    assert link.original_flags == {"new": True}
    assert link.result_details == before
