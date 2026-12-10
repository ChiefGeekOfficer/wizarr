"""Classify actual WatchState CLI records without treating media titles as errors.

Shapes are based on WatchState v1.11.1 ImportCommand/ExportCommand and
LogsCommand::formatEventLine. No production account names or tokens are fixtures.
"""

import pytest

from app.services.watchstate_output import classify_output, output_details


def record(message, level="NOTICE"):
    return f"12/09,18:31:56 {level} logger {message}\n"


def import_success(identity="family", movie_failed=0, episode_failed=0):
    return (
        record(f"Importing '{identity}@plex_source' metadata & play state changes.")
        + record(
            f"Imported '{identity}' play states: 1764 added, 0 updated, {movie_failed} failed (movies); "
            f"5975 added, 0 updated, {episode_failed} failed (episodes)."
        )
        + record("Import process completed in '15.407's for all users.")
        + record("Using WatchState v1.11.1 - branch: HEAD build: 20261128 sha: example")
    )


def export_success(identity="family", backend="emby_target"):
    return (
        record(f"Export mode started for '{identity}@{backend}'.")
        + record(f"Exporting play state to '{identity}@{backend}'.")
        + record(f"No play state changes detected for '{identity}'.")
        + record(f"Export mode ended for '{identity}: {backend}' in '3.1's.")
        + record("Using WatchState v1.11.1 - branch: HEAD build: 20261128 sha: example")
    )


def check(output, phase="import", backends=None):
    return classify_output(
        output,
        phase=phase,
        identity="family",
        backends=backends
        or (["plex_source"] if phase == "import" else ["emby_target"]),
    )


@pytest.mark.parametrize(
    "title",
    [
        "Failure to Launch (2006)",
        "The Exception (2016)",
        "Trial & Error (2017)",
        "Mission Failed (2025)",
        "Already Running (2026)",
        "The flag did not match any backend (2026)",
    ],
)
def test_successful_media_titles_do_not_become_failures(title):
    output = (
        record(f"[N] Added '#123: {title}' by 'family@plex_source'.") + import_success()
    )
    assert check(output) is None


def test_zero_failure_import_summary_and_ansi_records_pass():
    output = import_success().replace("NOTICE", "\x1b[33mNOTICE\x1b[0m")
    assert check(output) is None


@pytest.mark.parametrize("counts", [(1, 0), (0, 1), (2, 3)])
def test_nonzero_summary_failures_block_export(counts):
    assert check(import_success(movie_failed=counts[0], episode_failed=counts[1]))


@pytest.mark.parametrize("level", ["ERROR", "CRITICAL", "ALERT", "EMERGENCY"])
def test_actual_error_level_blocks_even_with_zero_summary(level):
    output = (
        record("Could not read remote media. secret-token-must-not-escape", level)
        + import_success()
    )
    error = check(output)
    assert error
    assert "secret-token-must-not-escape" not in error


@pytest.mark.parametrize(
    "message",
    [
        "The command/task 'state:import' is already running in another process.",
        "[-s, --select-backend] flag did not match any backend for 'family'.",
        "No backends were found for import.",
        "Not updating 'family@plex_source' import last sync date due to errors recorded during the operation.",
    ],
)
def test_actual_skipped_work_diagnostics_are_not_success(message):
    assert check(record(message, "WARNING") + import_success())


@pytest.mark.parametrize(
    "output",
    [
        "",
        "\n \n",
        record("Using WatchState v1.11.1"),
        record("Import process completed in '1's for all users."),
        import_success("someone_else"),
        import_success().replace("Import process completed", "Import process stopped"),
    ],
)
def test_missing_or_wrong_identity_completion_is_not_success(output):
    assert check(output)


def test_media_title_cannot_supply_missing_import_summary():
    output = record(
        "[N] Added '#123: Imported family play states 0 failed' by 'family@plex_source'."
    ) + record("Import process completed in '1's for all users.")
    assert check(output)


def test_export_success_with_failure_word_in_media_title():
    output = (
        record(
            "Updated 'family@emby_target' - '#123: Failure to Launch (2006)' watch state to 'played'."
        )
        + export_success()
    )
    assert check(output, "export") is None


def test_export_to_disabled_backend_as_explicitly_requested_is_allowed():
    output = (
        record(
            "Exporting to an export disabled backend 'family@emby_target' as requested.",
            "WARNING",
        )
        + export_success()
    )
    assert check(output, "export") is None


@pytest.mark.parametrize(
    "message",
    [
        "Not updating 'family@emby_target' export last sync date due to errors recorded during the operation.",
        "Request to change 'family@emby_target' - '#123: A Movie' play state returned HTTP 500.",
        "[-s, --select-backend] flag did not match any backend.. For 'family'.",
    ],
)
def test_export_failures_block_even_with_end_marker(message):
    assert check(record(message, "WARNING") + export_success(), "export")


@pytest.mark.parametrize(
    "output",
    [
        import_success(),
        export_success("someone_else"),
        export_success(backend="another_backend"),
        record("No play state changes detected for 'family'."),
    ],
)
def test_export_requires_completion_for_exact_identity_and_backend(output):
    assert check(output, "export")


def test_two_way_import_requires_every_selected_backend():
    output = import_success()
    assert check(output, backends=["plex_source", "emby_target"])


def test_two_way_import_accepts_both_processed_backends():
    output = (
        record("Importing 'family@emby_target' metadata & play state changes.")
        + import_success()
    )
    assert check(output, backends=["plex_source", "emby_target"]) is None


def test_import_marker_for_another_identity_does_not_cover_missing_backend():
    output = (
        record("Importing 'someone_else@emby_target' metadata & play state changes.")
        + import_success()
    )
    assert check(output, backends=["plex_source", "emby_target"])


def test_log_context_suffix_preserves_import_summary_and_markers():
    output = "\n".join(
        line
        + ' {"operation":"import.summary","identity.user":"family","movie.failed":0,"episode.failed":0}'
        for line in import_success().splitlines()
    )
    assert check(output) is None


def test_log_context_suffix_preserves_export_completion():
    output = "\n".join(
        line + ' {"identity":{"user":"family"},"backends":"emby_target"}'
        for line in export_success().splitlines()
    )
    assert check(output, "export") is None


def test_error_context_and_credentials_never_escape_diagnostics():
    output = (
        record(
            'Remote service refused the request. {"token":"secret-only-in-log","url":"https://private.invalid/?secret=hidden"}',
            "ERROR",
        )
        + import_success()
    )
    message = check(output)
    assert message
    assert "secret-only-in-log" not in message
    assert "private.invalid" not in message
    assert "hidden" not in message


def test_metadata_only_import_does_not_confirm_watch_state_import():
    output = import_success().replace(
        "metadata & play state changes", "metadata changes"
    )
    assert check(output)


def test_details_extract_exact_import_counts_without_raw_context():
    output = import_success().replace(
        "failed (episodes).", 'failed (episodes). {"token": "SECRET"}'
    )
    details = output_details(output, "import", "family", ["plex_source"])
    assert details["status"] == "completed"
    assert details["counts"] == {
        "movies_added": 1764,
        "movies_updated": 0,
        "movies_failed": 0,
        "episodes_added": 5975,
        "episodes_updated": 0,
        "episodes_failed": 0,
    }
    assert "SECRET" not in str(details)


def test_details_do_not_invent_export_counts():
    details = output_details(export_success(), "export", "family", ["emby_target"])
    assert details == {"status": "completed", "reason": None}


def test_ambiguous_or_wrong_identity_summary_has_no_counts():
    for output in (import_success() + import_success(), import_success("other")):
        details = output_details(output, "import", "family", ["plex_source"])
        assert details["status"] == "review"
        assert "counts" not in details
