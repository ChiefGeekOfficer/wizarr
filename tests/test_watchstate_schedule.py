"""Two-way configuration is not reported as scheduled without coverage."""

import copy

import pytest

from app.services.watchstate_client import WatchStateError, check_schedule


class ScheduledWatchState:
    def __init__(self):
        self.rows = [
            {
                "command": "state:import",
                "enabled": True,
                "args": "-v",
                "timer": "*/5 * * * *",
                "next_run": "2030-01-01T00:00:00Z",
            },
            {
                "command": "state:export",
                "enabled": True,
                "args": "-v",
                "timer": "*/5 * * * *",
                "next_run": "2030-01-01T00:00:00Z",
            },
        ]

    def tasks(self):
        return copy.deepcopy(self.rows)


def test_default_enabled_verbose_import_export_tasks_cover_pair():
    api = ScheduledWatchState()
    ready, message = check_schedule(api, "family", ["plex_source", "emby_target"])
    assert ready is True
    assert "schedules include" in message


@pytest.mark.parametrize(
    "changes",
    [
        {"enabled": False},
        {"next_run": None},
        {"timer": ""},
        {"args": "--user someone_else -v"},
        {"args": "--select-backend plex_source -v"},
        {"args": "--dry-run -v"},
        {"args": "--metadata-only -v"},
        {"args": "--unknown-option true"},
        {"args": "--select-backend"},
        {"args": "--select-backend plex_source --exclude"},
    ],
)
def test_disabled_or_incomplete_schedule_does_not_claim_two_way_is_running(changes):
    api = ScheduledWatchState()
    api.rows[0].update(changes)
    ready, message = check_schedule(api, "family", ["plex_source", "emby_target"])
    assert ready is False
    assert "could not be confirmed" in message


@pytest.mark.parametrize(
    "args",
    [
        "--user family --select-backend plex_source --select-backend emby_target -v",
        "--user=family --select-backend=plex_source --select-backend=emby_target -v",
        [
            "--user",
            "family",
            "--select-backend",
            "plex_source",
            "--select-backend",
            "emby_target",
            "-v",
        ],
        "--select-backend unrelated --exclude -v",
    ],
)
def test_explicit_schedule_covering_both_exact_backends_is_recognized(args):
    api = ScheduledWatchState()
    for row in api.rows:
        row["args"] = args
    assert check_schedule(api, "family", ["plex_source", "emby_target"])[0] is True


def test_unavailable_task_api_reports_unknown_without_mutating_any_schedule():
    class Unavailable:
        def tasks(self):
            raise WatchStateError("connection", "Unavailable")

    ready, message = check_schedule(
        Unavailable(), "family", ["plex_source", "emby_target"]
    )
    assert ready is False
    assert "could not be checked" in message
