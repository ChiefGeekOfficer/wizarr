"""Classify WatchState v1.11.1 command records, never words in media titles.

Only controlled summaries leave this module. Raw output can contain credentials
or third-party response details and must not be persisted or displayed.
"""

import json
import re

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
    if phase == "export" and not finished:
        return "WatchState did not confirm export completion for the selected Emby account."
    return None


def _records(output):
    """Normalize console records without returning their context to callers."""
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
