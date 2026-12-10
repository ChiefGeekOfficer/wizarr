"""WatchState v1.11.1 wire contracts, exercised over real loopback HTTP.

These fixtures use the upstream API's response envelopes and raw JSON patch
format. They never contact a media server or a real WatchState installation.
"""

import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.services.watchstate_client import WatchStateClient, WatchStateError

API_KEY = "TEST-WATCHSTATE-API-SECRET"
UPSTREAM_SECRET = "UPSTREAM-MEDIA-TOKEN-DO-NOT-DISPLAY"


class WatchStateHTTP:
    def __init__(self):
        self.requests = []
        self.responses = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def handle_request(self):
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                request = {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict(self.headers),
                    "raw": raw,
                    "json": json.loads(raw) if raw else None,
                }
                outer.requests.append(request)
                reply = outer.responses.get((self.command, self.path))
                if callable(reply):
                    reply = reply(request)
                status, body, headers = reply or (404, {"error": {"code": 404}}, {})
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for key, value in {
                    "Content-Type": "application/json",
                    **headers,
                }.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PATCH = do_DELETE = handle_request

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def reply(self, method, path, body=None, status=200, headers=None):
        self.responses[(method, "/v1/api" + path)] = (
            status,
            body,
            headers or {},
        )

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def ws_http():
    server = WatchStateHTTP()
    yield server
    server.close()


@pytest.fixture
def ws_client(ws_http):
    return WatchStateClient(ws_http.url, API_KEY)


def test_version_probe_is_authenticated_and_checks_protected_endpoint(
    ws_http, ws_client
):
    ws_http.reply("GET", "/system/version", {"version": "1.11.1", "build": "release"})
    assert "1.11.1" in ws_client.check_version()
    assert ws_http.requests[0]["path"] == "/v1/api/system/version"
    assert ws_http.requests[0]["headers"]["X-APIKEY"] == API_KEY
    assert API_KEY not in ws_http.requests[0]["path"]


@pytest.mark.parametrize("version", ["1.10.0", "dev-master", "1.12.0", "", None])
def test_untested_versions_fail_closed(ws_http, ws_client, version):
    ws_http.reply("GET", "/system/version", {"version": version})
    with pytest.raises(WatchStateError):
        ws_client.check_version()


def test_identity_list_and_empty_creation_response(ws_http, ws_client):
    ws_http.reply(
        "GET", "/identities", {"identities": [{"identity": "main", "backends": []}]}
    )
    ws_http.reply("POST", "/identities", b"", status=201)
    assert ws_client.identities() == ["main"]
    ws_client.create_identity("family_42")
    assert ws_http.requests[-1]["json"] == {"identity": "family_42"}


def test_empty_php_identity_map_is_an_empty_json_array(ws_http, ws_client):
    ws_http.reply("GET", "/identities/family_42", [])
    assert ws_client.identity("family_42") == {}


def test_nonempty_array_is_not_an_identity_map(ws_http, ws_client):
    ws_http.reply("GET", "/identities/family_42", [{"token": UPSTREAM_SECRET}])
    with pytest.raises(WatchStateError):
        ws_client.identity("family_42")


def test_backend_addition_has_explicit_identity_context(ws_http, ws_client):
    backend = {
        "name": "emby_target",
        "type": "emby",
        "url": "http://emby.invalid",
        "uuid": "emby-server-id",
        "user": "exact-local-user-id",
        "token": UPSTREAM_SECRET,
        "import": {"enabled": False},
        "export": {"enabled": False},
    }
    ws_http.reply("POST", "/backends", backend, status=201)
    ws_client.add_backend("family_42", backend)
    request = ws_http.requests[-1]
    assert request["headers"]["X-User"] == "family_42"
    assert request["json"] == backend
    assert request["path"] == "/v1/api/backends"


@pytest.mark.parametrize(
    "command",
    [
        "state:import --user family_42 --select-backend plex_source --force-full",
        "state:import --user family_42 --select-backend plex_source --select-backend emby_target --force-full -v",
    ],
)
def test_command_signature_covers_exact_wire_body(ws_http, ws_client, command):
    ws_http.reply(
        "POST",
        "/system/command",
        {
            "token": "a" * 64,
            "tracking": "/v1/api/system/command/" + "a" * 64,
            "expires": "2026-12-09T12:05:00+00:00",
        },
        status=201,
    )
    result = ws_client.start_command(command)
    request = ws_http.requests[-1]
    expected = hmac.new(API_KEY.encode(), request["raw"], hashlib.sha256).hexdigest()
    assert request["headers"]["X-Signature"] == "sha256=" + expected
    assert request["headers"].get("X-Sign-With", "api") == "api"
    assert result["token"] == "a" * 64
    assert len(ws_http.requests) == 1


def test_sync_configuration_uses_raw_patch_list_and_verifies_readback(
    ws_http, ws_client
):
    backend = {"import": {"enabled": True}, "export": {"enabled": True}}
    ws_http.reply("PATCH", "/backend/emby_target", backend)
    ws_http.reply("GET", "/identities/family_42", {"emby_target": backend})
    ws_client.update_sync(
        "family_42", "emby_target", import_enabled=True, export_enabled=True
    )
    request = ws_http.requests[0]
    assert request["headers"]["X-User"] == "family_42"
    assert request["json"] == [
        {"key": "import.enabled", "value": True},
        {"key": "export.enabled", "value": True},
    ]
    assert ws_http.requests[1]["path"] == "/v1/api/identities/family_42"


def test_successful_patch_without_matching_readback_is_not_success(ws_http, ws_client):
    ws_http.reply("PATCH", "/backend/emby_target", {})
    ws_http.reply(
        "GET",
        "/identities/family_42",
        {"emby_target": {"import": {"enabled": False}, "export": {"enabled": False}}},
    )
    with pytest.raises(WatchStateError):
        ws_client.update_sync(
            "family_42", "emby_target", import_enabled=True, export_enabled=True
        )


def test_failed_command_post_is_not_automatically_replayed(ws_http, ws_client):
    ws_http.reply(
        "POST", "/system/command", {"error": {"message": UPSTREAM_SECRET}}, status=503
    )
    with pytest.raises(WatchStateError):
        ws_client.start_command(
            "state:import --user family_42 --select-backend plex_source --force-full"
        )
    assert len(ws_http.requests) == 1


@pytest.mark.parametrize(
    "command",
    [
        "state:import",
        "state:import --user family_42 --select-backend plex_source --force-full -v --jsonl",
        "state:export --user family_42 --select-backend emby_target --force-full -v --jsonl --ignore-date",
        "state:export --user family_42 --select-backend emby_target --force-full -v --jsonl --jsonl",
        "state:export --user family_42 --force-full",
        "state:import --user family_42 --select-backend plex_source --force-full; env",
        "state:import --user family_42 --select-backend $(env) --force-full",
        "system:reset --user family_42 --select-backend plex_source --force-full",
    ],
)
def test_unscoped_or_arbitrary_commands_are_refused_before_http(
    ws_http, ws_client, command
):
    with pytest.raises(WatchStateError):
        ws_client.start_command(command)
    assert ws_http.requests == []


def test_command_list_keeps_job_outcome_separate_from_exit_code(ws_http, ws_client):
    items = [
        {
            "token": "b" * 64,
            "command": "state:export --user family_42 --select-backend emby_target",
            "status": "completed",
            "exit_code": 0,
            "outcome": "success",
            "failure_reason": None,
            "last_sequence": 42,
        }
    ]
    ws_http.reply("GET", "/system/command", {"items": items})
    assert ws_client.commands() == items


def test_scheduled_tasks_are_unwrapped_without_queuing_work(ws_http, ws_client):
    tasks = [
        {
            "name": "import",
            "enabled": True,
            "command": "state:import",
            "args": [],
            "queued": False,
        }
    ]
    ws_http.reply("GET", "/tasks", {"tasks": tasks, "queued": []})
    assert ws_client.tasks() == tasks
    assert all(request["method"] == "GET" for request in ws_http.requests)


def test_completed_command_sse_replay_returns_only_output_text(ws_http, ws_client):
    transcript = (
        'id: 1\nevent: cmd\ndata: "state:import"\n\n'
        'id: 2\nevent: data\ndata: {"data":"Imported 8 movies.\\n","type":"stdout"}\n\n'
        'id: 3\nevent: data\ndata: {"data":"0 failed.\\n","type":"stdout"}\n\n'
        "id: 4\nevent: exit_code\ndata: 0\n\n"
        "id: 5\nevent: close\ndata: null\n\n"
    )
    ws_http.reply(
        "GET",
        "/system/command/" + "a" * 64,
        transcript.encode(),
        headers={"Content-Type": "text/event-stream"},
    )
    assert ws_client.command_output("a" * 64) == "Imported 8 movies.\n0 failed.\n"
    assert ws_http.requests[-1]["headers"]["X-APIKEY"] == API_KEY


@pytest.mark.parametrize(
    "transcript",
    [
        'event: data\ndata: {"data":"still running","type":"stdout"}\n\n',
        "event: data\ndata: unreadable\n\nevent: close\ndata: null\n\n",
        "x" * 1_048_577,
    ],
)
def test_incomplete_malformed_or_oversized_transcripts_fail_closed(
    ws_http, ws_client, transcript, monkeypatch
):
    monkeypatch.setattr(
        "app.services.watchstate_client.MAX_COMMAND_OUTPUT_BYTES", 1_048_576
    )
    ws_http.reply(
        "GET",
        "/system/command/" + "a" * 64,
        transcript.encode(),
        headers={"Content-Type": "text/event-stream"},
    )
    with pytest.raises(WatchStateError):
        ws_client.command_output("a" * 64)


def test_invalid_sse_token_never_reaches_http(ws_http, ws_client):
    with pytest.raises(WatchStateError):
        ws_client.command_output("../system/reset")
    assert ws_http.requests == []


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 500, 503])
def test_upstream_errors_never_expose_response_secrets(
    ws_http, ws_client, caplog, status
):
    ws_http.reply(
        "GET",
        "/system/version",
        {"error": {"code": status, "message": UPSTREAM_SECRET}},
        status=status,
    )
    with pytest.raises(WatchStateError) as caught:
        ws_client.check_version()
    assert UPSTREAM_SECRET not in str(caught.value)
    assert UPSTREAM_SECRET not in caplog.text
    assert API_KEY not in str(caught.value)


def test_redirect_is_not_followed_or_given_integration_key(ws_http, ws_client):
    ws_http.reply(
        "GET",
        "/system/version",
        b"",
        status=302,
        headers={"Location": ws_http.url + "/stolen"},
    )
    with pytest.raises(WatchStateError):
        ws_client.check_version()
    assert len(ws_http.requests) == 1


def test_non_json_upstream_error_is_sanitized(ws_http, ws_client):
    ws_http.reply(
        "GET", "/system/version", ("<html>" + UPSTREAM_SECRET + "</html>").encode()
    )
    with pytest.raises(WatchStateError) as caught:
        ws_client.check_version()
    assert UPSTREAM_SECRET not in str(caught.value)


@pytest.mark.parametrize(
    "name", ["../main", "main/../../system/reset", "bad\nX-APIKEY: stolen", ""]
)
def test_invalid_identity_names_never_reach_http(ws_http, ws_client, name):
    with pytest.raises(WatchStateError):
        ws_client.identity(name)
    assert ws_http.requests == []


def _wire_event(sequence, event, data):
    return f"id: {sequence}\nevent: {event}\ndata: {data}\n\n"


def test_replay_deduplicates_events_but_not_actual_identical_update_records(
    ws_http, ws_client
):
    record = json.dumps({"data": "NOTICE Updated same title.\n", "type": "out"})
    first = _wire_event(2, "data", record)
    transcript = (
        _wire_event(1, "cmd", '"state:export"')
        + first
        + first
        + ": ping\n\n"
        + _wire_event(3, "data", record)
        + _wire_event(4, "exit_code", "0")
        + _wire_event(5, "close", "2026-12-09")
    )
    ws_http.reply(
        "GET",
        "/system/command/" + "a" * 64,
        transcript.encode(),
        headers={"Content-Type": "text/event-stream; charset=utf-8"},
    )
    assert ws_client.command_output("a" * 64) == "NOTICE Updated same title.\n" * 2
    assert "Last-Event-ID" not in ws_http.requests[-1]["headers"]


@pytest.mark.parametrize(
    "case",
    [
        "gap",
        "missing_id",
        "conflicting_duplicate",
        "malformed_object",
        "unknown_type",
        "close_without_exit",
        "output_after_exit",
        "event_after_close",
        "invalid_utf8",
        "wrong_content_type",
        "partial_replay",
        "unknown_event",
        "duplicate_exit",
        "nested_json",
    ],
)
def test_replay_count_evidence_fails_closed_without_sensitive_output(
    ws_http, ws_client, caplog, case
):
    cmd = _wire_event(1, "cmd", '"state:export"')
    record = json.dumps({"data": UPSTREAM_SECRET, "type": "out"})
    data = _wire_event(2, "data", record)
    end = _wire_event(3, "exit_code", "0") + _wire_event(4, "close", "done")
    transcript = cmd + data + end
    content_type = "text/event-stream"
    if case == "gap":
        transcript = cmd + end
    elif case == "missing_id":
        transcript = transcript.replace("id: 2\n", "")
    elif case == "conflicting_duplicate":
        transcript = (
            cmd
            + data
            + _wire_event(2, "data", record.replace(UPSTREAM_SECRET, "other"))
            + end
        )
    elif case == "malformed_object":
        transcript = (
            cmd + _wire_event(2, "data", json.dumps({"data": 123, "type": "out"})) + end
        )
    elif case == "unknown_type":
        transcript = transcript.replace('"type": "out"', '"type": "unknown"')
    elif case == "close_without_exit":
        transcript = cmd + data + _wire_event(3, "close", "done")
    elif case == "output_after_exit":
        transcript = (
            cmd
            + _wire_event(2, "exit_code", "0")
            + _wire_event(3, "data", record)
            + _wire_event(4, "close", "done")
        )
    elif case == "event_after_close":
        transcript += _wire_event(5, "data", record)
    elif case == "wrong_content_type":
        content_type = "application/json"
    elif case == "partial_replay":
        transcript = data + end
    elif case == "unknown_event":
        transcript = transcript.replace("event: data", "event: unexpected")
    elif case == "duplicate_exit":
        transcript = cmd + _wire_event(2, "exit_code", "0") + end
    elif case == "nested_json":
        transcript = cmd + _wire_event(2, "data", "[" * 2000 + "0" + "]" * 2000) + end
    payload = transcript.encode() + (b"\xff" if case == "invalid_utf8" else b"")
    ws_http.reply(
        "GET",
        "/system/command/" + "a" * 64,
        payload,
        headers={"Content-Type": content_type},
    )
    with pytest.raises(WatchStateError) as caught:
        ws_client.command_output("a" * 64)
    assert caught.value.code == "job_output"
    assert UPSTREAM_SECRET not in str(caught.value)
    assert UPSTREAM_SECRET not in caplog.text


def test_full_replay_reassembles_large_json_record_across_http_chunks(
    ws_http, ws_client
):
    text = "A" * 20_000 + "終\n"
    transcript = (
        _wire_event(1, "cmd", '"state:export"')
        + _wire_event(
            2, "data", json.dumps({"data": text, "type": "out"}, ensure_ascii=False)
        )
        + _wire_event(3, "exit_code", "0")
        + _wire_event(4, "close", "done")
    ).replace("\n", "\r\n")
    ws_http.reply(
        "GET",
        "/system/command/" + "a" * 64,
        transcript.encode(),
        headers={"Content-Type": "text/event-stream"},
    )
    assert ws_client.command_output("a" * 64) == text


def test_export_command_enables_jsonl_with_only_scoped_safe_flags(ws_http, ws_client):
    command = "state:export --user family_42 --select-backend emby_target --force-full -v --jsonl"
    ws_http.reply("POST", "/system/command", {"token": "a" * 64})
    assert ws_client.start_command(command) == {"token": "a" * 64}
    assert ws_http.requests[-1]["json"]["command"] == command
    assert ws_http.requests[-1]["json"]["force_color"] is False
    assert ws_http.requests[-1]["json"]["pty"] is False
