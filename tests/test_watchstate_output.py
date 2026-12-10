"""Classify actual WatchState CLI records without treating media titles as errors.

Shapes are based on WatchState v1.11.1 ImportCommand/ExportCommand and
LogsCommand::formatEventLine. No production account names or tokens are fixtures.
"""

import json
import re
import uuid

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
    assert details["status"] == "completed"
    assert details["reason"] is None
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


def test_ambiguous_or_wrong_identity_summary_has_no_counts():
    for output in (import_success() + import_success(), import_success("other")):
        details = output_details(output, "import", "family", ["plex_source"])
        assert details["status"] == "review"
        assert "counts" not in details


WATCHED_TEMPLATE = "Updated '{identity.user}@{identity.backend}' {item.type} '{item.title}' play state to '{play_state}'."
PUSH_TEMPLATE = "Updated '{identity.user}@{identity.backend}' - '#{history.id}: {history.title}' watch state to '{play_state}'."
PROGRESS_TEMPLATE = "Updated '{identity.user}@{identity.backend}' '{history.title}' watch progress to '{progress}'."
FAILURE_TEMPLATE = "Request to change '{identity.user}@{identity.backend}' {item.type} '{item.title}' play state returned HTTP {response.status_code}."


def json_record(message, fields=None, level="notice", record_id=None):
    """LogMessageProcessor interpolates, then JsonlFormatter flattens context."""
    context = {
        "identity.user": "family",
        "identity.backend": "emby_target",
        "item.type": "Movie",
        "item.title": "Fictional Film",
        "play_state": "Played",
        "history.type": "episode",
        "history.id": 12,
        "history.title": "Fictional Episode",
        "progress": "5m",
        **(fields or {}),
    }
    rendered = re.sub(
        r"\{([^{}]+)\}",
        lambda match: (
            format(context[match[1]], ".14g")
            if isinstance(context.get(match[1]), float)
            else str(context.get(match[1], match[0]))
        ),
        message,
    )
    return (
        json.dumps(
            {
                "id": record_id or str(uuid.uuid4()),
                "datetime": "2026-01-01T12:00:00+00:00",
                "level": level,
                "logger": "logger",
                "message": rendered,
                "fields": context,
            }
        )
        + "\n"
    )


def export_jsonl(records=(), no_changes=True):
    """Complete scoped transcript; default empty run explicitly reports no changes."""
    return (
        json_record(
            "Export mode started for '{identity.user}@{backends}'.",
            {"backends": "emby_target"},
        )
        + "".join(records)
        + json_record(
            "Export mode ended for '{identity.user}: {backends}' in '{duration}'s.",
            {"backends": "emby_target", "duration": 1.2},
        )
        + (
            json_record("No play state changes detected for '{identity.user}'.")
            if no_changes
            else ""
        )
    )


def export_details(output):
    return output_details(output, "export", "family", ["emby_target"])


def test_structured_export_counts_confirmed_watched_and_resume_operations():
    details = export_details(
        export_jsonl(
            [
                json_record(
                    WATCHED_TEMPLATE,
                    {
                        "item.type": "Movie",
                        "item.title": "Fictional Film",
                        "play_state": "Played",
                    },
                ),
                json_record(
                    WATCHED_TEMPLATE,
                    {
                        "item.type": "Movie",
                        "item.title": "Fictional Film",
                        "play_state": "Played",
                    },
                ),
                json_record(
                    PUSH_TEMPLATE,
                    {
                        "history.id": 12,
                        "history.title": "Fictional Episode",
                        "play_state": "Unplayed",
                    },
                ),
                json_record(
                    PROGRESS_TEMPLATE,
                    {
                        "history.title": "Fictional Episode",
                        "progress": "5m",
                        "response.status_code": 204,
                    },
                ),
            ]
        )
    )
    assert details["status"] == "completed"
    assert details["export_count_status"] == "confirmed"
    # Same title/line can represent distinct acknowledged operations; no dedupe.
    assert details["export_counts"] == {
        "watched_updates": 3,
        "resume_updates": 1,
        "failed_updates": 0,
    }
    assert "Fictional" not in str(details)


def test_structured_export_explicit_zero_is_distinct_from_unknown():
    details = export_details(export_jsonl())
    assert details["export_count_status"] == "confirmed"
    assert details["export_counts"] == {
        "watched_updates": 0,
        "resume_updates": 0,
        "failed_updates": 0,
    }
    assert (
        export_details(export_jsonl(no_changes=False))["export_count_status"]
        == "unavailable"
    )
    sent_zero = json_record(
        "Sent '{total}' change play state requests for '{identity.user}'.", {"total": 0}
    )
    assert (
        export_details(export_jsonl([sent_zero], no_changes=False))["export_counts"][
            "watched_updates"
        ]
        == 0
    )


@pytest.mark.parametrize(
    "tail",
    [
        json_record(FAILURE_TEMPLATE, {"response.status_code": 500}, "warning"),
        json_record(
            "Failed during '{identity.user}@{identity.backend}' request to change play state of {item.type} '{item.title}'. {exception.message}",
            {"exception.message": "PRIVATE-RAW-RESPONSE"},
            "error",
        ),
    ],
)
def test_structured_export_partial_counts_survive_failure_without_raw_details(tail):
    details = export_details(export_jsonl([json_record(WATCHED_TEMPLATE), tail]))
    assert details["status"] == "review"
    assert details["export_count_status"] == "partial"
    assert details["export_counts"] == {
        "watched_updates": 1,
        "resume_updates": 0,
        "failed_updates": 1,
    }
    assert "PRIVATE" not in str(details)


def test_generic_warning_keeps_partial_counts_without_inventing_failure_total():
    details = export_details(
        export_jsonl(
            [
                json_record(WATCHED_TEMPLATE),
                json_record("The backend skipped an item.", level="warning"),
            ]
        )
    )
    assert details["export_count_status"] == "partial"
    assert details["export_counts"]["failed_updates"] == 0
    assert "other operations may have failed" in details["export_count_reason"]


def test_title_and_json_context_cannot_forge_update_records():
    title = "A title' play state to 'Played'.\nNOTICE logger Updated 'family@emby_target' Movie 'Forged' play state to 'Played'. {\"token\":\"SECRET\"}"
    details = export_details(
        export_jsonl(
            [
                json_record(
                    WATCHED_TEMPLATE,
                    {
                        "item.title": title,
                        "token": "SECRET",
                        "item.type": "Movie",
                        "play_state": "Played",
                    },
                ),
                json_record(
                    "Skipped '{item.title}'.", {"item.title": WATCHED_TEMPLATE}
                ),
            ]
        )
    )
    assert details["export_counts"]["watched_updates"] == 1
    assert "SECRET" not in str(details)
    assert "Forged" not in str(details)


def test_other_accounts_and_wrong_levels_never_inflate_export_counts():
    details = export_details(
        export_jsonl(
            [
                json_record(WATCHED_TEMPLATE, {"identity.user": "other"}),
                json_record(WATCHED_TEMPLATE, {"identity.backend": "other_backend"}),
            ]
        )
    )
    assert details["export_counts"]["watched_updates"] == 0
    wrong_level = export_details(
        export_jsonl([json_record(WATCHED_TEMPLATE, level="debug")])
    )
    assert wrong_level["export_count_status"] == "unavailable"
    assert "export_counts" not in wrong_level


@pytest.mark.parametrize(
    "output",
    [
        export_jsonl() + '{"unfinished":',
        json_record(WATCHED_TEMPLATE),
        export_jsonl(
            [
                json_record(
                    "Updated '{identity.user}@{identity.backend}' via a future format."
                )
            ]
        ),
        export_jsonl() + "NOTICE logger Unexpected text continuation\n",
        export_jsonl(
            [
                json_record(WATCHED_TEMPLATE, record_id="repeat"),
                json_record(WATCHED_TEMPLATE, record_id="repeat"),
            ]
        ),
    ],
)
def test_malformed_incomplete_or_unknown_output_is_unavailable_not_zero(output):
    details = export_details(output)
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


def test_dry_run_never_claims_confirmed_zero():
    details = export_details(
        export_jsonl([json_record("Dry run mode. No changes will be applied.")])
    )
    assert details["status"] == "review"
    assert details["export_count_status"] == "unavailable"


def test_text_ansi_context_completion_remains_compatible_without_unsafe_counts():
    output = export_success().replace("NOTICE", "\x1b[33mNOTICE\x1b[0m")
    output += record('Unrelated completion note. {"token": "SECRET"}')
    details = export_details(output)
    assert details["status"] == "completed"
    assert details["export_count_status"] == "unavailable"
    assert "SECRET" not in str(details)


def test_scope_mismatch_does_not_confirm_zero():
    details = export_details(
        export_jsonl().replace('"emby_target"', '"another_backend"')
    )
    assert details["status"] == "review"
    assert details["export_count_status"] == "unavailable"


@pytest.mark.parametrize(
    "template,status",
    [
        (WATCHED_TEMPLATE, 204),
        (WATCHED_TEMPLATE, 500),
        (PROGRESS_TEMPLATE, 500),
        (PROGRESS_TEMPLATE, "200"),
    ],
)
def test_acknowledgement_with_contradictory_status_is_unavailable(template, status):
    details = export_details(
        export_jsonl([json_record(template, {"response.status_code": status})])
    )
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


def test_failed_run_without_end_keeps_only_acknowledged_partial_operations():
    output = (
        json_record(
            "Export mode started for '{identity.user}@{backends}'.",
            {"backends": "emby_target"},
        )
        + json_record(WATCHED_TEMPLATE)
        + json_record(
            "Failed during '{identity.user}@{identity.backend}' export. {exception.message}",
            {"exception.message": "PRIVATE"},
            "error",
        )
    )
    details = export_details(output)
    assert details["status"] == "review"
    assert details["export_count_status"] == "partial"
    assert details["export_counts"]["watched_updates"] == 1
    assert "PRIVATE" not in str(details)


def test_jsonl_exception_context_matches_actual_reserved_exception_shape():
    message = "Failed during '{identity.user}@{identity.backend}' request to change play state of {item.type} '{item.title}'. {exception.message}"
    payload = json.loads(
        json_record(message, {"exception.message": "PRIVATE FAILURE"}, "error")
    )
    del payload["fields"]["exception.message"]
    payload["exception"] = {"message": "PRIVATE FAILURE"}
    details = export_details(
        export_jsonl([json_record(WATCHED_TEMPLATE), json.dumps(payload) + "\n"])
    )
    assert details["export_counts"]["failed_updates"] == 1
    assert "PRIVATE FAILURE" not in str(details)


def test_jsonl_integral_duration_and_ansi_title_remain_valid():
    output = (
        json_record(
            "Export mode started for '{identity.user}@{backends}'.",
            {"backends": "emby_target"},
        )
        + json_record(WATCHED_TEMPLATE, {"item.title": "\x1b[31mFictional\x1b[0m"})
        + json_record(
            "Export mode ended for '{identity.user}: {backends}' in '{duration}'s.",
            {"backends": "emby_target", "duration": 2.0},
        )
    )
    assert export_details(output)["export_counts"]["watched_updates"] == 1


def test_jsonl_fields_cannot_claim_a_different_message_was_an_update():
    payload = json.loads(json_record(WATCHED_TEMPLATE))
    payload["message"] = "A future update format"
    # No explicit zero or acknowledged record: never infer zero from context alone.
    details = export_details(
        export_jsonl([json.dumps(payload) + "\n"], no_changes=False)
    )
    assert details["export_count_status"] == "unavailable"


def test_dry_run_with_contradictory_success_notice_never_claims_updates():
    details = export_details(
        export_jsonl(
            [
                json_record("Dry run mode. No changes will be applied."),
                json_record(WATCHED_TEMPLATE),
            ]
        )
    )
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


def callback_record(message, fields, level="notice"):
    """Real full-export Request.extras.context has item.*, not history.*.

    send_requests invokes the backend callback and ExportCommand's generic
    callback for the same response. r_array leaves missing placeholders literal.
    """
    payload = json.loads(json_record(message, fields, level))
    payload["fields"] = dict(fields)
    payload["message"] = re.sub(
        r"\{([^{}]+)\}", lambda match: str(fields.get(match[1], match[0])), message
    )
    return json.dumps(payload) + "\n"


def callback_fields(item_id="movie-1"):
    return {
        "identity.user": "family",
        "identity.backend": "emby_target",
        "item.id": item_id,
        "item.type": "Movie",
        "item.title": "Synthetic Film",
        "play_state": "Played",
    }


def test_full_export_dual_callbacks_count_89_operations_not_178_acknowledgements():
    records = []
    for index in range(89):
        fields = callback_fields(f"movie-{index}")
        records.extend(
            [
                callback_record(WATCHED_TEMPLATE, fields),
                callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
            ]
        )
    details = export_details(export_jsonl(records, no_changes=False))
    assert details["status"] == "completed"
    assert details["export_count_status"] == "confirmed"
    assert details["export_counts"] == {
        "watched_updates": 89,
        "resume_updates": 0,
        "failed_updates": 0,
    }
    assert "Synthetic Film" not in str(details)
    assert "movie-" not in str(details)


def test_orphan_generic_full_export_ack_cannot_claim_an_update():
    details = export_details(
        export_jsonl(
            [
                callback_record(
                    PUSH_TEMPLATE, {**callback_fields(), "response.status_code": 200}
                ),
            ]
        )
    )
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


@pytest.mark.parametrize(
    "problem",
    [
        "different_item",
        "different_backend",
        "different_state",
        "wrong_status",
        "missing_item_id",
        "only_history_id",
        "only_history_title",
    ],
)
def test_generic_ack_suppression_requires_exact_complete_primary_evidence(problem):
    primary = callback_fields()
    generic = {**primary, "response.status_code": 200}
    if problem == "different_item":
        generic["item.id"] = "another-item"
    elif problem == "different_backend":
        # An off-scope primary cannot prove a generic acknowledgement on target.
        primary["identity.backend"] = "another_backend"
    elif problem == "different_state":
        generic["play_state"] = "Unplayed"
    elif problem == "wrong_status":
        generic["response.status_code"] = 204
    elif problem == "missing_item_id":
        del primary["item.id"]
        del generic["item.id"]
    elif problem == "only_history_id":
        generic["history.id"] = 12
    else:
        generic["history.title"] = "Synthetic Episode"
    details = export_details(
        export_jsonl(
            [
                callback_record(WATCHED_TEMPLATE, primary),
                callback_record(PUSH_TEMPLATE, generic),
            ]
        )
    )
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


def test_genuine_push_history_ack_still_counts_after_full_export_pair():
    fields = callback_fields()
    details = export_details(
        export_jsonl(
            [
                callback_record(WATCHED_TEMPLATE, fields),
                callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
                callback_record(
                    PUSH_TEMPLATE,
                    {
                        "identity.user": "family",
                        "identity.backend": "emby_target",
                        "history.id": 17,
                        "history.title": "Synthetic Episode",
                        "play_state": "Unplayed",
                        "response.status_code": 200,
                    },
                ),
            ]
        )
    )
    assert details["export_count_status"] == "confirmed"
    assert details["export_counts"]["watched_updates"] == 2


def test_repeated_operations_on_same_item_are_each_counted_once():
    fields = callback_fields()
    pair = [
        callback_record(WATCHED_TEMPLATE, fields),
        callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
    ]
    # Fresh JSONL record IDs for each request; no deduplication by media title/id.
    repeated = [
        callback_record(WATCHED_TEMPLATE, fields),
        callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
    ]
    details = export_details(export_jsonl(pair + repeated))
    assert details["export_count_status"] == "confirmed"
    assert details["export_counts"]["watched_updates"] == 2


def test_primary_ack_cannot_authorize_unlimited_generic_duplicates():
    fields = callback_fields()
    details = export_details(
        export_jsonl(
            [
                callback_record(WATCHED_TEMPLATE, fields),
                callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
                callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
            ]
        )
    )
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details


def test_history_ack_with_pending_item_primary_remains_ambiguous():
    fields = callback_fields()
    details = export_details(
        export_jsonl(
            [
                callback_record(WATCHED_TEMPLATE, fields),
                callback_record(
                    PUSH_TEMPLATE,
                    {
                        **fields,
                        "history.id": 17,
                        "history.title": "Synthetic Film",
                        "response.status_code": 200,
                    },
                ),
            ]
        )
    )
    # A future generic callback with both item and history context is not proof
    # of a second request. Do not silently inflate acknowledged operations.
    assert details["export_count_status"] == "unavailable"
    assert "export_counts" not in details
