"""Classify WatchState v1.11.1 command records, never words in media titles.

Only controlled summaries leave this module. Raw output can contain credentials
or third-party response details and must not be persisted or displayed.
"""

import json
import re
from collections import Counter

ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)")
LOG = re.compile(
    r"^(?:(?:\d{2}/\d{2},\s*\d{2}:\d{2}:\d{2}|\[[^\]]+\])\s+)?"
    r"(DEBUG|INFO|NOTICE|WARNING|ERROR|CRITICAL|ALERT|EMERGENCY)"
    r"(?:\s+logger)?\s*:?\s+(.*)$"
)
COUNT = r"([0-9][0-9,]*)"


def classify_output(output, phase, identity, backends):
    """Return a credential-safe review reason, or None for a completed phase.

    Job status, exit code, command scope and a complete replay are verified by
    the caller. Import additionally needs the exact identity's zero-failure
    counters and completion marker; export needs the exact backend end marker.
    A completed command is not proof that every media item was copied.
    """
    if not isinstance(output, str) or not output.strip():
        return "WatchState returned no command output, so completion could not be verified."
    if phase not in ("import", "export") or not identity or not backends:
        return "The saved sync phase could not be verified."
    try:
        structured = _json_records(output)
    except ValueError:
        return "WatchState returned incomplete or invalid structured command output. Review its command history."
    summary = None
    imported_backends = set()
    finished = False
    expected = set(backends)
    summary_pattern = re.compile(
        rf"Imported '{re.escape(identity)}' play states: {COUNT} added, "
        rf"{COUNT} updated, {COUNT} failed \(movies\); "
        rf"{COUNT} added, {COUNT} updated, {COUNT} failed \(episodes\)\."
    )
    for level, message in _records(output):
        if level in ("ERROR", "CRITICAL", "ALERT", "EMERGENCY"):
            return "WatchState logged an error during this command. Review its command history for details."
        if re.match(
            r"(?:The command/task|Command)\b.*\bis already running\b", message, re.I
        ):
            return "WatchState skipped this command because another copy was already running."
        if message.startswith("Dry run mode."):
            return "WatchState ran a preview rather than applying the requested sync."
        # Scoped export intentionally runs with scheduled export disabled. These
        # two documented warnings describe its normal full-export path.
        expected_export_warning = phase == "export" and any(
            message
            in {
                f"Exporting to an export disabled backend '{identity}@{name}' as requested.",
                f"Using export mode for '{identity}@{name}'. The backend metadata not imported. "
                "You need to run import to populate the database.",
            }
            for name in expected
        )
        if level == "WARNING" and not expected_export_warning:
            return "WatchState logged a warning; some work may have been skipped. Review its command history before retrying."
        if message.startswith("Not updating '") and "due to errors recorded" in message:
            return "WatchState reported import errors and did not advance its sync checkpoint."
        if message.startswith(
            (
                "[-s, --select-backend] flag did not match any backend",
                "No backends were found",
            )
        ):
            return "WatchState did not process the selected backend. Check the account match."
        if phase == "import":
            backend_started = re.fullmatch(
                rf"Importing '{re.escape(identity)}@([^']+)' metadata & play state changes\.",
                message,
            )
            if backend_started:
                imported_backends.add(backend_started[1])
            match = summary_pattern.fullmatch(message)
            if match:
                if summary is not None:
                    return "WatchState returned multiple import summaries; completion needs review."
                summary = [int(value.replace(",", "")) for value in match.groups()]
                if summary[2] or summary[5]:
                    return f"WatchState reported {summary[2]} movie and {summary[5]} episode import failures."
            if re.fullmatch(
                r"Import process completed in '[0-9.]+'s for all users\.", message
            ):
                finished = True
        else:
            match = re.fullmatch(
                rf"Export mode ended for '{re.escape(identity)}: ([^']+)' in '[0-9.]+'s\.",
                message,
            )
            if match and set(match[1].split(", ")) == expected:
                finished = True
    if phase == "import" and (
        summary is None or not finished or not expected <= imported_backends
    ):
        return "WatchState did not provide a complete import summary for this account."
    if phase == "export" and structured is not None:
        finished = any(
            record["level"] == "notice"
            and record["fields"].get("identity.user") == identity
            and isinstance(record["fields"].get("backends"), str)
            and set(record["fields"]["backends"].split(", ")) == expected
            and _matches_template(record, EXPORT_END)
            for record in structured
        )
    if phase == "export" and not finished:
        return "WatchState did not confirm export completion for the selected Emby account."
    return None


def _records(output):
    """Normalize console records without returning their context to callers."""
    try:
        structured = _json_records(output)
    except ValueError:
        return
    if structured is not None:
        for record in structured:
            # LogMessageProcessor interpolates before JsonlFormatter. Each
            # decoded message stays atomic even when a title contains newlines.
            yield record["level"].upper(), record["message"]
        return
    for raw in ANSI.sub("", output).splitlines():
        line = raw.strip()
        if not line:
            continue
        record = LOG.fullmatch(line)
        level, message = record.groups() if record else (None, line)
        # ConsoleHandler may append structured context when logs.context is on.
        # Strip only a valid JSON object suffix; never expose its contents.
        if record and message.endswith("}"):
            for suffix in re.finditer(r" \{", message):
                try:
                    context = json.loads(message[suffix.start() + 1 :])
                except ValueError:
                    continue
                if isinstance(context, dict):
                    message = message[: suffix.start()]
                    break
        yield level, message


COUNTERS = (
    "movies_added",
    "movies_updated",
    "movies_failed",
    "episodes_added",
    "episodes_updated",
    "episodes_failed",
)


def output_details(output, phase, identity, backends):
    """Extract only controlled status and exact-identity import counters.

    ExportCommand provides an end marker, not aggregate item totals. Never turn
    the import totals into a count of items copied to Emby.
    """
    reason = classify_output(output, phase, identity, backends)
    details = {"status": "review" if reason else "completed", "reason": reason}
    if phase == "export":
        details.update(_export_counts(output, identity, backends, reason))
        return details
    if phase != "import" or not isinstance(output, str) or not identity:
        return details
    pattern = re.compile(
        rf"Imported '{re.escape(identity)}' play states: {COUNT} added, "
        rf"{COUNT} updated, {COUNT} failed \(movies\); "
        rf"{COUNT} added, {COUNT} updated, {COUNT} failed \(episodes\)\."
    )
    summaries = [
        match
        for _, message in _records(output)
        if (match := pattern.fullmatch(message))
    ]
    if len(summaries) == 1:
        details["counts"] = dict(
            zip(
                COUNTERS,
                (int(value.replace(",", "")) for value in summaries[0].groups()),
                strict=True,
            )
        )
    return details


JSON_LEVELS = {
    "debug",
    "info",
    "notice",
    "warning",
    "error",
    "critical",
    "alert",
    "emergency",
}


def _json_records(output):
    """Parse bounded v1.11.1 JSONL records with trustworthy message boundaries.

    Plain text remains supported for old command completion, never for counts.
    Record templates and context remain transient; nothing raw is persisted.
    """
    if not isinstance(output, str) or not output.lstrip().startswith("{"):
        return None
    if len(output) > 16 * 1024 * 1024:
        raise ValueError("Output limit")
    records = []
    ids = set()
    for line in output.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            raise ValueError("Invalid structured output") from None
        if (
            not isinstance(record, dict)
            or any(
                not isinstance(record.get(key), str) or not record[key].strip()
                for key in ("id", "datetime", "logger")
            )
            or not isinstance(record.get("level"), str)
            or record["level"] not in JSON_LEVELS
            or not isinstance(record.get("message"), str)
            or not isinstance(record.get("fields"), dict)
            or record["id"] in ids
        ):
            raise ValueError("Invalid structured output")
        ids.add(record["id"])
        records.append(record)
    return records


FULL_EXPORT_UPDATE = "Updated '{identity.user}@{identity.backend}' {item.type} '{item.title}' play state to '{play_state}'."
PUSH_UPDATE = "Updated '{identity.user}@{identity.backend}' - '#{history.id}: {history.title}' watch state to '{play_state}'."
WATCHED_UPDATES = {
    FULL_EXPORT_UPDATE,
    PUSH_UPDATE,
}
RESUME_UPDATE = "Updated '{identity.user}@{identity.backend}' '{history.title}' watch progress to '{progress}'."
HTTP_FAILURES = {
    "Request to change '{identity.user}@{identity.backend}' {item.type} '{item.title}' play state returned HTTP {response.status_code}.",
    "Request to change '{identity.user}@{identity.backend}' - '#{history.id}: {history.title}' play state returned HTTP {response.status_code}.",
    "Request to change '{identity.user}@{identity.backend}' {history.type} '{history.title}' watch progress returned HTTP {response.status_code}.",
}
REQUEST_FAILURES = {
    "Failed during '{identity.user}@{identity.backend}' request to change play state of {item.type} '{item.title}'. {exception.message}",
    "Failed during '{identity.user}@{identity.backend}' request to change play state of {history.type} '#{history.id}: {history.title}'. {exception.message}",
    "Failed during '{identity.user}@{identity.backend}' request to change watch progress of {history.type} '{history.title}'. {exception.message}",
}
EXPORT_START = "Export mode started for '{identity.user}@{backends}'."
EXPORT_END = "Export mode ended for '{identity.user}: {backends}' in '{duration}'s."
NO_CHANGES = "No play state changes detected for '{identity.user}'."
SENT_REQUESTS = "Sent '{total}' change play state requests for '{identity.user}'."


def _matches_template(record, template):
    """Match the real pre-interpolated JSONL message against trusted structure."""
    fields = record["fields"]
    missing = False

    def replacement(match):
        nonlocal missing
        key = match[1]
        value = fields.get(key)
        if key.startswith("exception.") and value is None:
            exception = record.get("exception")
            if isinstance(exception, dict):
                value = exception.get(key.removeprefix("exception."))
        if not isinstance(value, (str, int, float)) or isinstance(value, bool):
            missing = True
            return match[0]
        return format(value, ".14g") if isinstance(value, float) else str(value)

    expected = re.sub(r"\{([^{}]+)\}", replacement, template)
    return not missing and record["message"] == expected


def _full_export_key(fields):
    """Correlate two callbacks for one request; never deduplicate by title."""
    item_id = fields.get("item.id")
    if type(item_id) not in (str, int) or not str(item_id):
        return None
    keys = (
        "identity.user",
        "identity.backend",
        "item.type",
        "item.title",
        "play_state",
    )
    if any(not isinstance(fields.get(key), str) for key in keys):
        return None
    return (type(item_id), item_id, *(fields[key] for key in keys))


def _is_full_export_echo(record):
    """WatchState runs its generic callback after the item-specific callback.

    v1.11.1 helpers.php send_requests calls both request.success and opts.ok.
    ExportCommand's generic notice uses history placeholders absent from the
    full-export item context. Recognize only those two literal placeholders;
    the normal matcher must still reject arbitrary unresolved fields.
    """
    fields = record["fields"]
    if "history.id" in fields or "history.title" in fields:
        return False
    if (
        type(fields.get("response.status_code")) is not int
        or fields["response.status_code"] != 200
    ):
        return False
    return _matches_template(
        {
            **record,
            "fields": {
                **fields,
                "history.id": "{history.id}",
                "history.title": "{history.title}",
            },
        },
        PUSH_UPDATE,
    )


def _export_counts(output, identity, backends, reason):
    """Count acknowledged operations, never inferred unique exported media items."""

    def unavailable(message):
        return {"export_count_status": "unavailable", "export_count_reason": message}

    try:
        records = _json_records(output)
    except ValueError:
        return unavailable(
            "The export output is incomplete or invalid; update counts are unavailable."
        )
    if records is None:
        return unavailable(
            "This older run did not record export counts. New syncs record confirmed update operations."
        )
    if not identity or not backends:
        return unavailable("The export account scope could not be verified.")
    if any(record["message"].startswith("Dry run mode.") for record in records):
        return unavailable(
            "This was a preview; applied update counts cannot be confirmed."
        )
    expected = set(backends)
    counts = {"watched_updates": 0, "resume_updates": 0, "failed_updates": 0}
    started = ended = zero_evidence = False
    unknown = False
    failure_record = False
    full_export_acks = Counter()
    templates = (
        WATCHED_UPDATES
        | HTTP_FAILURES
        | REQUEST_FAILURES
        | {
            RESUME_UPDATE,
            EXPORT_START,
            EXPORT_END,
            NO_CHANGES,
            SENT_REQUESTS,
        }
    )
    for record in records:
        message, fields, level = record["message"], record["fields"], record["level"]
        if fields.get("identity.user") != identity:
            continue
        template = next(
            (value for value in templates if _matches_template(record, value)), None
        )
        backend = fields.get("identity.backend")
        scoped = backend in expected if isinstance(backend, str) else False
        if level in ("error", "critical", "alert", "emergency"):
            failure_record = True
        if template in (EXPORT_START, EXPORT_END) and level == "notice":
            names = fields.get("backends")
            if isinstance(names, str) and set(names.split(", ")) == expected:
                if template == EXPORT_START:
                    started = True
                else:
                    ended = True
            else:
                unknown = True
        elif template == NO_CHANGES and level == "notice":
            zero_evidence = True
        elif template == SENT_REQUESTS and level == "notice":
            total = fields.get("total")
            if total == 0 and type(total) is int:
                zero_evidence = True
        elif scoped and template in WATCHED_UPDATES and level == "notice":
            code = fields.get("response.status_code")
            key = _full_export_key(fields)
            if code is not None and (type(code) is not int or code != 200):
                unknown = True
            elif template == PUSH_UPDATE and key is not None and full_export_acks[key]:
                # A future callback carrying both item and history context is
                # ambiguous: do not assume it represents another operation.
                unknown = True
            else:
                counts["watched_updates"] += 1
                if template == FULL_EXPORT_UPDATE:
                    key = _full_export_key(fields)
                    if key is not None:
                        full_export_acks[key] += 1
        elif scoped and template == RESUME_UPDATE and level == "notice":
            code = fields.get("response.status_code")
            if code is not None and (type(code) is not int or code not in (200, 204)):
                unknown = True
            else:
                counts["resume_updates"] += 1
        elif scoped and template in HTTP_FAILURES and level == "warning":
            code = fields.get("response.status_code")
            success_codes = (200, 204) if "watch progress" in template else (200,)
            if type(code) is int and 100 <= code <= 599 and code not in success_codes:
                counts["failed_updates"] += 1
            else:
                unknown = True
        elif scoped and template in REQUEST_FAILURES and level == "error":
            counts["failed_updates"] += 1
        elif scoped and level == "notice" and _is_full_export_echo(record):
            key = _full_export_key(fields)
            if key is not None and full_export_acks[key] > 0:
                full_export_acks[key] -= 1
            else:
                unknown = True
        elif scoped and message.startswith(("Updated ", "Request to change ")):
            unknown = True
    if unknown:
        return unavailable(
            "WatchState returned an unfamiliar update record; update counts could not be verified."
        )
    if not started or (not ended and not (failure_record and any(counts.values()))):
        return unavailable(
            "The export output has no complete account-scoped start and end markers; update counts are unavailable."
        )
    if not any(counts.values()) and (not zero_evidence or reason):
        return unavailable(
            "WatchState did not provide enough evidence to determine update counts for this run."
        )
    return {
        "export_counts": counts,
        "export_count_status": "partial" if reason else "confirmed",
        "export_count_reason": (
            "These are confirmed operations from a run that needs review; other operations may have failed or been skipped."
            if reason
            else "Confirmed update operations reported by WatchState, not a count of unique media items."
        ),
    }
