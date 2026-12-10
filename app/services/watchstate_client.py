"""Small, credential-safe adapter for the tested WatchState v1.11.1 API."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import shlex
import time
from urllib.parse import quote, urlsplit

import requests

from app.services.outbound import guarded_session, url_error

MAX_COMMAND_OUTPUT_BYTES = 16 * 1_048_576


class WatchStateError(Exception):
    """Only controlled messages may cross the integration's admin boundary."""

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


def _name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9_]{1,100}", value):
        raise WatchStateError(
            "invalid_name",
            "WatchState returned an unsupported identity or backend name.",
        )
    return value


class WatchStateClient:
    """Secrets and full responses stay server-side; redirects are never followed."""

    def __init__(self, url: str, api_key: str):
        url = (url or "").strip().rstrip("/")
        try:
            parts = urlsplit(url)
        except ValueError:
            raise WatchStateError(
                "invalid_url", "Enter a valid WatchState HTTP(S) address."
            ) from None
        if (
            url_error(url)
            or parts.username
            or parts.password
            or parts.query
            or parts.fragment
        ):
            raise WatchStateError(
                "invalid_url",
                "Enter a valid WatchState HTTP(S) address without credentials, query, or fragment.",
            )
        if not api_key or any(ord(c) < 32 or ord(c) == 127 for c in api_key):
            raise WatchStateError(
                "invalid_key", "Configure a valid WatchState API key."
            )
        self.url = url if url.endswith("/v1/api") else url + "/v1/api"
        self._api_key = api_key

    def _request(self, method, path, *, body=None, identity=None, signed=False):
        headers = {"X-APIKEY": self._api_key, "Accept": "application/json"}
        if identity is not None:
            headers["X-User"] = _name(identity)
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":"), ensure_ascii=True).encode()
            headers["Content-Type"] = "application/json"
        if signed:
            headers["X-Sign-With"] = "api"
            headers["X-Signature"] = (
                "sha256="
                + hmac.new(
                    self._api_key.encode(), data or b"", hashlib.sha256
                ).hexdigest()
            )
        try:
            with guarded_session() as session:
                response = session.request(
                    method,
                    self.url + path,
                    headers=headers,
                    data=data,
                    timeout=(5, 45),
                    allow_redirects=False,
                )
                status = response.status_code
                if not 200 <= status < 300:
                    if status in (401, 403):
                        message = "WatchState rejected the credentials. Check its API key and permissions."
                    elif status == 409:
                        message = "This WatchState configuration already exists. Refresh its status before retrying."
                    else:
                        message = f"WatchState returned HTTP {status}. Check its connection and configuration."
                    raise WatchStateError("http_error", message, status)
                if not response.content:
                    return None
                return response.json()
        except WatchStateError:
            raise
        except requests.exceptions.RequestException:
            raise WatchStateError(
                "connection",
                "WatchState could not be reached. Check its address and connection; refresh status before retrying an action.",
            ) from None
        except ValueError:
            raise WatchStateError(
                "invalid_response",
                "WatchState returned an unreadable response. Check its version and address.",
            ) from None

    def check_version(self) -> str:
        result = self._request("GET", "/system/version")
        version = result.get("version") if isinstance(result, dict) else None
        if version not in ("1.11.1", "v1.11.1"):
            raise WatchStateError(
                "unsupported_version",
                "This integration is tested with WatchState v1.11.1. Use that release before enabling it.",
            )
        return version

    def identities(self) -> list[str]:
        result = self._request("GET", "/identities")
        rows = result.get("identities") if isinstance(result, dict) else None
        if not isinstance(rows, list) or len(rows) > 1000:
            raise WatchStateError(
                "invalid_response", "WatchState returned an invalid identity list."
            )
        try:
            return [_name(row["identity"]) for row in rows]
        except (KeyError, TypeError):
            raise WatchStateError(
                "invalid_response", "WatchState returned an invalid identity list."
            ) from None

    def identity(self, name: str) -> dict:
        result = self._request("GET", "/identities/" + quote(_name(name), safe=""))
        # PHP json_encode serializes an empty backend map as [] on first create.
        if result == []:
            return {}
        if not isinstance(result, dict):
            raise WatchStateError(
                "invalid_response",
                "WatchState returned an invalid identity configuration.",
            )
        return result

    def create_identity(self, name: str):
        return self._request("POST", "/identities", body={"identity": _name(name)})

    def add_backend(self, identity: str, payload: dict):
        _name(payload.get("name"))
        return self._request("POST", "/backends", body=payload, identity=identity)

    def update_sync(
        self, identity: str, backend: str, *, import_enabled: bool, export_enabled: bool
    ):
        body = [
            {"key": "import.enabled", "value": bool(import_enabled)},
            {"key": "export.enabled", "value": bool(export_enabled)},
        ]
        self._request(
            "PATCH",
            "/backend/" + quote(_name(backend), safe=""),
            body=body,
            identity=identity,
        )
        saved = self.identity(identity).get(backend, {})
        if saved.get("import", {}).get("enabled") is not bool(
            import_enabled
        ) or saved.get("export", {}).get("enabled") is not bool(export_enabled):
            raise WatchStateError(
                "verification",
                "WatchState did not confirm the requested sync settings. Refresh status before retrying.",
            )

    @staticmethod
    def _connection(server_type, url, token):
        if server_type not in ("plex", "emby") or url_error(url) or not token:
            raise WatchStateError(
                "invalid_server",
                "Configure a valid Plex or Emby server connection first.",
            )
        return {"url": url, "token": token}

    def server_uuid(self, server_type: str, url: str, token: str) -> str:
        body = self._connection(server_type, url, token)
        result = self._request("POST", "/backends/uuid/" + server_type, body=body)
        identifier = result.get("identifier") if isinstance(result, dict) else None
        if not isinstance(identifier, str) or not identifier:
            raise WatchStateError(
                "invalid_server", "WatchState could not identify the media server."
            )
        return identifier

    def server_users(
        self,
        server_type: str,
        url: str,
        token: str,
        uuid: str,
        *,
        target_user=None,
        tokens=False,
    ) -> list[dict]:
        body = {
            **self._connection(server_type, url, token),
            "uuid": uuid,
            "tokens": bool(tokens),
            "no_cache": True,
        }
        if target_user is not None:
            body["target_user"] = str(target_user)
        result = self._request("POST", "/backends/users/" + server_type, body=body)
        if not isinstance(result, list) or any(
            not isinstance(row, dict) for row in result
        ):
            raise WatchStateError(
                "invalid_response",
                "WatchState returned an invalid media-server user list.",
            )
        return result

    def start_command(self, command: str) -> dict:
        # No general shell access through this adapter. These are the only commands
        # the integration needs; user/backend values must be explicit safe names.
        try:
            args = shlex.split(command)
        except ValueError:
            args = []
        # Notice verbosity makes the import summary available for outcome checks.
        # Keep the historical no-verbosity shape valid for journal recovery.
        scoped = args
        if (
            len(args) >= 3
            and args[0] == "state:export"
            and args[-2:] == ["-v", "--jsonl"]
        ):
            scoped = args[:-2]
        elif args and args[-1] == "-v":
            scoped = args[:-1]
        if (
            len(scoped) not in (6, 8)
            or scoped[0] not in ("state:import", "state:export")
            or scoped[1] != "--user"
            or scoped[3] != "--select-backend"
            or scoped[-1] != "--force-full"
            or (len(scoped) == 8 and scoped[5] != "--select-backend")
        ):
            raise WatchStateError(
                "invalid_command",
                "Only explicitly scoped WatchState import/export commands are allowed.",
            )
        _name(scoped[2])
        _name(scoped[4])
        if len(scoped) == 8:
            _name(scoped[6])
        result = self._request(
            "POST",
            "/system/command",
            body={
                "command": " ".join(args),
                "timeout": 3600,
                "force_color": False,
                "pty": False,
            },
            signed=True,
        )
        if not isinstance(result, dict) or not re.fullmatch(
            r"[a-fA-F0-9]{64}", str(result.get("token", ""))
        ):
            raise WatchStateError(
                "invalid_response",
                "WatchState did not return a valid job reference. Refresh jobs before retrying.",
            )
        return {"token": result["token"]}

    def commands(self) -> list[dict]:
        result = self._request("GET", "/system/command")
        rows = result.get("items") if isinstance(result, dict) else None
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise WatchStateError(
                "invalid_response", "WatchState returned an invalid job list."
            )
        return rows

    def tasks(self) -> list[dict]:
        result = self._request("GET", "/tasks")
        rows = result.get("tasks") if isinstance(result, dict) else None
        if not isinstance(rows, list):
            raise WatchStateError(
                "invalid_response", "WatchState returned an invalid task list."
            )
        return rows

    def command_output(self, token: str) -> str:
        """Replay a completed job, bounded in time and size; never display this raw.

        The caller must first observe a completed session from commands(). Output
        can contain third-party response details, so it is for internal outcome
        classification only, never logs, persisted diagnostics, or template data.
        """
        if not re.fullmatch(r"[a-fA-F0-9]{64}", token):
            raise WatchStateError("invalid_job", "Invalid WatchState job reference.")
        started = time.monotonic()
        content = bytearray()
        try:
            with (
                guarded_session() as session,
                session.get(
                    self.url + "/system/command/" + token,
                    headers={"X-APIKEY": self._api_key, "Accept": "text/event-stream"},
                    timeout=(5, 10),
                    allow_redirects=False,
                    stream=True,
                ) as response,
            ):
                if response.status_code != 200:
                    raise WatchStateError(
                        "job_output",
                        "WatchState's job output is unavailable; its outcome could not be verified.",
                        response.status_code,
                    )
                if (
                    response.headers.get("Content-Type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                    != "text/event-stream"
                ):
                    raise WatchStateError(
                        "job_output",
                        "WatchState returned an unsupported job transcript.",
                    )
                for chunk in response.iter_content(chunk_size=8192):
                    content.extend(chunk)
                    if (
                        len(content) > MAX_COMMAND_OUTPUT_BYTES
                        or time.monotonic() - started > 30
                    ):
                        raise WatchStateError(
                            "job_output",
                            "WatchState's job output exceeded the verification limit. Review the job in WatchState.",
                        )
        except requests.exceptions.RequestException:
            raise WatchStateError(
                "connection",
                "WatchState's job output could not be read. Refresh its status before retrying.",
            ) from None
        return _command_transcript(content)

    def cancel_command(self, token: str):
        if not re.fullmatch(r"[a-fA-F0-9]{64}", token):
            raise WatchStateError("invalid_job", "Invalid WatchState job reference.")
        self._request("DELETE", "/system/command/" + token)


def _command_transcript(content):
    """Verify the v1.11.1 full replay before exposing any text to classifiers.

    ConsoleSessionService assigns contiguous IDs starting at one, including
    cmd/cwd/exit/close. A repeated transport event is safe to ignore only when
    its payload is identical. Never deduplicate log lines: two actual updates
    can have identical titles. No raw payload enters error messages.
    """

    def invalid():
        return WatchStateError(
            "job_output",
            "WatchState did not return a complete, readable job transcript.",
        )

    try:
        transcript = content.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        raise invalid() from None
    output, seen = [], {}
    closed = exited = False
    for event in transcript.split("\n\n"):
        fields = {"id": [], "event": [], "data": []}
        for line in event.splitlines():
            if not line or line.startswith(":"):
                continue
            name, sep, value = line.partition(":")
            if not sep or name not in fields:
                raise invalid()
            fields[name].append(value.removeprefix(" "))
        if not any(fields.values()):
            continue
        if len(fields["id"]) != 1 or len(fields["event"]) != 1:
            raise invalid()
        raw_id = fields["id"][0]
        if not re.fullmatch(r"[1-9][0-9]{0,12}", raw_id):
            raise invalid()
        sequence = int(raw_id)
        event_type, data = fields["event"][0], "\n".join(fields["data"])
        payload = (event_type, data)
        if sequence in seen:
            if seen[sequence] != payload:
                raise invalid()
            continue
        if closed or sequence != len(seen) + 1:
            raise invalid()
        seen[sequence] = payload
        if event_type == "data":
            if exited:
                raise invalid()
            try:
                value = json.loads(data)
            except (ValueError, RecursionError):
                raise invalid() from None
            if (
                not isinstance(value, dict)
                or not isinstance(value.get("data"), str)
                or value.get("type") not in ("out", "err", "stdout", "stderr")
            ):
                raise invalid()
            output.append(value["data"])
        elif event_type == "exit_code":
            if exited or not re.fullmatch(r"-?[0-9]+", data):
                raise invalid()
            exited = True
        elif event_type == "close":
            if not exited:
                raise invalid()
            closed = True
        elif event_type not in ("cmd", "cwd") or exited:
            raise invalid()
    if not closed:
        raise invalid()
    return "".join(output)


def _task_covers_pair(task, identity, backend_names):
    """Conservatively recognize v1.11.1 scheduling flags, never execute them."""
    if (
        task.get("enabled") is not True
        or not task.get("timer")
        or not task.get("next_run")
    ):
        return False
    raw = task.get("args", "")
    try:
        args = shlex.split(raw) if isinstance(raw, str) else raw
    except ValueError:
        return False
    if not isinstance(args, list) or any(not isinstance(arg, str) for arg in args):
        return False
    harmless = {
        "-v",
        "-vv",
        "-vvv",
        "--verbose",
        "-n",
        "--no-interaction",
        "--ansi",
        "--no-ansi",
        "--jsonl",
        "--context",
        "--force-full",
        "-f",
        "--sync-requests",
        "--async-requests",
        "--with-progress",
        "--ignore-date",
        "-i",
        "--always-update-metadata",
        "--show-messages",
    }
    users = []
    selected = []
    exclude = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in harmless:
            i += 1
            continue
        if arg in ("--exclude", "-e"):
            exclude = True
            i += 1
            continue
        key, equals, value = arg.partition("=")
        if key not in ("--user", "-u", "--select-backend", "-s"):
            return False
        if not equals:
            i += 1
            if i >= len(args):
                return False
            value = args[i]
        if not re.fullmatch(r"[a-z0-9_]+", value):
            return False
        (users if key in ("--user", "-u") else selected).append(value)
        i += 1
    if users and users != [identity]:
        return False
    if not selected:
        return True
    return all(
        any(name.startswith(prefix) for prefix in selected) != exclude
        for name in backend_names
    )


def check_schedule(
    client: WatchStateClient, identity: str, backend_names
) -> tuple[bool, str]:
    """Check existing schedules only; never enable or edit global WatchState tasks."""
    _name(identity)
    if len(backend_names) != 2:
        raise WatchStateError(
            "invalid_account", "Two exact backend names are required."
        )
    for name in backend_names:
        _name(name)
    try:
        tasks = client.tasks()
    except WatchStateError:
        return (
            False,
            "Two-way sync is configured, but schedules could not be checked. Verify the enabled import/export tasks in WatchState.",
        )
    covered = {
        command: any(
            isinstance(task, dict)
            and task.get("command") == command
            and _task_covers_pair(task, identity, backend_names)
            for task in tasks
        )
        for command in ("state:import", "state:export")
    }
    if all(covered.values()):
        return (
            True,
            "Enabled WatchState import/export schedules include this account pair. WatchState controls their timing and conflict rules; individual media results are not independently verified.",
        )
    return (
        False,
        "Two-way sync is configured, but an enabled import/export schedule covering both accounts could not be confirmed. Enable or review the tasks in WatchState, then check this identity again. Wizarr has not changed global schedules.",
    )
