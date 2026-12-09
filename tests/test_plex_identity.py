"""Persistent Plex headers across fresh processes, without contacting Plex."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

import pytest

IDENTITY_MODULE = Path(__file__).resolve().parents[1] / "app" / "plex_identity.py"

# Loading the standalone bootstrap by path deliberately avoids importing app or
# PlexAPI first. Every run models a new worker/container with an unchanged volume.
PROBE = r"""
import importlib.util
import json
import pathlib
import socket
import sys
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location("identity_bootstrap", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert "plexapi" not in sys.modules
chosen = module.configure_plex_identity(pathlib.Path(sys.argv[2]))
assert "plexapi" not in sys.modules

# A network escape is a test failure, even if PlexAPI changes its internals.
def no_network(*args, **kwargs):
    raise AssertionError("Plex identity tests must not use the network")
socket.create_connection = no_network
socket.socket.connect = no_network
from plexapi.server import PlexServer
import plexapi
assert plexapi.X_PLEX_IDENTIFIER == chosen
captured = []
class Transport:
    def get(self, url, **kwargs):
        captured.append(kwargs["headers"])
        return SimpleNamespace(status_code=200, text='<MediaContainer machineIdentifier="test-server"/>')
server = PlexServer("https://plex.invalid", token="test-only-token", session=Transport())
server.query("/identity")
keys = ("X-Plex-Client-Identifier", "X-Plex-Product", "X-Plex-Device-Name")
print(json.dumps([{key: headers[key] for key in keys} for headers in captured]))
"""


def probe(data_dir, *, overrides=None, config=None, check=True):
    data_dir = Path(data_dir)
    # No identity inherited from the pytest app bootstrap, host Plex config,
    # or previously running test is allowed to contaminate a fresh process.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("PLEXAPI_")
    }
    env["PLEXAPI_CONFIG_PATH"] = str(
        config or data_dir.parent / "absent-plex-config.ini"
    )
    env.update(overrides or {})
    result = subprocess.run(  # noqa: S603 - fixed test script, interpreter and temp paths
        [sys.executable, "-c", PROBE, str(IDENTITY_MODULE), str(data_dir)],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    if check:
        assert result.returncode == 0, result.stderr
        requests = json.loads(result.stdout)
        assert len(requests) == 2
        assert requests[0] == requests[1]
        return requests[0]
    return result


def test_restart_uses_saved_identifier_and_actual_plex_request_headers(tmp_path):
    data_dir = tmp_path / "production-appdata"
    first = probe(data_dir)
    identity_file = data_dir / "plex-identity.json"
    before = identity_file.read_bytes()
    second = probe(data_dir)
    assert first == second
    assert identity_file.read_bytes() == before
    identity = first["X-Plex-Client-Identifier"]
    assert UUID(identity).version == 4
    assert json.loads(before) == {"version": 1, "identifier": identity}
    assert first["X-Plex-Product"] == "Wizarr"
    assert first["X-Plex-Device-Name"] == "Wizarr"


def test_separate_dev_volume_has_own_identity_and_name(tmp_path):
    production = probe(tmp_path / "production")
    dev = probe(
        tmp_path / "development", overrides={"PLEXAPI_HEADER_DEVICE_NAME": "Wizarr Dev"}
    )
    assert production["X-Plex-Client-Identifier"] != dev["X-Plex-Client-Identifier"]
    assert dev["X-Plex-Device-Name"] == "Wizarr Dev"
    assert dev["X-Plex-Product"] == "Wizarr"
    assert (
        probe(
            tmp_path / "development",
            overrides={"PLEXAPI_HEADER_DEVICE_NAME": "Wizarr Dev"},
        )
        == dev
    )


def test_concurrent_first_workers_converge_on_single_persisted_identity(tmp_path):
    data_dir = tmp_path / "concurrent-appdata"
    with ThreadPoolExecutor(max_workers=6) as pool:
        headers = list(pool.map(lambda _: probe(data_dir), range(6)))
    assert len({item["X-Plex-Client-Identifier"] for item in headers}) == 1
    assert probe(data_dir) == headers[0]
    assert json.loads((data_dir / "plex-identity.json").read_text())


@pytest.mark.parametrize(
    "invalid",
    [
        "{truncated",
        "null",
        "[]",
        '{"identifier":"not-a-uuid"}',
        '{"version":1,"identifier":"not-a-uuid"}',
        '{"version":2,"identifier":"ae58ae3f-980e-4421-b63b-92e272ca8291"}',
        '{"version":true,"identifier":"ae58ae3f-980e-4421-b63b-92e272ca8291"}',
    ],
)
def test_corrupt_persistence_fails_without_rotating_or_overwriting(tmp_path, invalid):
    data_dir = tmp_path / "broken"
    data_dir.mkdir()
    identity_file = data_dir / "plex-identity.json"
    identity_file.write_text(invalid)
    result = probe(data_dir, check=False)
    assert result.returncode != 0
    assert not result.stdout
    assert identity_file.read_text() == invalid


def test_unwritable_persistence_fails_instead_of_using_ephemeral_identity(tmp_path):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("Root bypasses filesystem write permission checks")
    data_dir = tmp_path / "readonly"
    data_dir.mkdir()
    data_dir.chmod(0o500)
    try:
        result = probe(data_dir, check=False)
        assert result.returncode != 0
        assert not result.stdout
        assert not (data_dir / "plex-identity.json").exists()
    finally:
        data_dir.chmod(0o700)


def test_explicit_environment_identity_and_names_are_preserved(tmp_path):
    data_dir = tmp_path / "environment"
    expected = {
        "PLEXAPI_HEADER_IDENTIFIER": "existing-client-identity",
        "PLEXAPI_HEADER_PRODUCT": "Family Invitations",
        "PLEXAPI_HEADER_DEVICE_NAME": "Home Wizarr",
    }
    headers = probe(data_dir, overrides=expected)
    assert not (data_dir / "plex-identity.json").exists()
    assert headers == {
        "X-Plex-Client-Identifier": "existing-client-identity",
        "X-Plex-Product": "Family Invitations",
        "X-Plex-Device-Name": "Home Wizarr",
    }


def test_existing_plex_config_identity_and_names_remain_authoritative(tmp_path):
    config = tmp_path / "plex-config.ini"
    config.write_text(
        "[header]\nidentifier = existing-config-client\nproduct = Existing App\ndevice_name = Existing Device\n"
    )
    headers = probe(tmp_path / "config-appdata", config=config)
    assert not (tmp_path / "config-appdata" / "plex-identity.json").exists()
    assert headers == {
        "X-Plex-Client-Identifier": "existing-config-client",
        "X-Plex-Product": "Existing App",
        "X-Plex-Device-Name": "Existing Device",
    }
    overridden = probe(
        tmp_path / "config-appdata",
        config=config,
        overrides={"PLEXAPI_HEADER_IDENTIFIER": "env-client"},
    )
    assert overridden["X-Plex-Client-Identifier"] == "env-client"
    assert overridden["X-Plex-Product"] == "Existing App"


def test_custom_plex_calls_use_client_identity_instead_of_account_uuid(monkeypatch):
    from types import SimpleNamespace

    import plexapi

    from app.services.media.plex import PlexClient
    from app.services.media.plex_custom import accept_invite_v2, update_shared_server

    monkeypatch.setattr(plexapi, "X_PLEX_IDENTIFIER", "persistent-wizarr-client")
    monkeypatch.setattr(plexapi, "X_PLEX_PRODUCT", "Wizarr")
    monkeypatch.setattr(plexapi, "X_PLEX_DEVICE_NAME", "Wizarr Dev")
    requests = []

    def response(data):
        return SimpleNamespace(
            json=lambda: data,
            raise_for_status=lambda: None,
            status_code=200,
            text="",
        )

    class Transport:
        def get(self, url, **kwargs):
            requests.append(("GET", url, kwargs))
            if url.endswith("/pending"):
                return response(
                    [{"owner": {"username": "owner"}, "sharedServers": [{"id": 77}]}]
                )
            if "/api/v2/servers/" in url:
                return response({"librarySections": [{"title": "Movies", "id": 12}]})
            return response([])

        def post(self, url, **kwargs):
            requests.append(("POST", url, kwargs))
            return response({})

    account = SimpleNamespace(
        uuid="account-is-not-the-app", authToken="test-token", _session=Transport()
    )
    client = PlexClient.__new__(PlexClient)
    client._admin = account
    client._server = SimpleNamespace(machineIdentifier="test-server")
    assert client._get_all_library_global_ids() == {"Movies": 12}
    assert client._fetch_owned_shares() == []
    accept_invite_v2(account, "owner")
    assert update_shared_server(account, 77, {"allowSync": False}, [12])
    assert len(requests) == 5  # Accepting uses a list request, then an accept request.
    for _method, _url, kwargs in requests:
        assert (
            kwargs["params"]["X-Plex-Client-Identifier"] == "persistent-wizarr-client"
        )
        assert kwargs["params"]["X-Plex-Product"] == "Wizarr"
        if "X-Plex-Device-Name" in kwargs["params"]:
            assert kwargs["params"]["X-Plex-Device-Name"] == "Wizarr Dev"


@pytest.mark.parametrize(
    "value", ["", "  ", "identifier\nInjected", "bad\tvalue", "x" * 256]
)
def test_invalid_explicit_header_fails_without_persistence_or_leaking_value(
    tmp_path, value
):
    data_dir = tmp_path / "invalid-header"
    result = probe(
        data_dir, overrides={"PLEXAPI_HEADER_IDENTIFIER": value}, check=False
    )
    assert result.returncode != 0
    assert "RuntimeError: Cannot initialize" in result.stderr
    assert not result.stdout
    assert not (data_dir / "plex-identity.json").exists()
    if len(value) > 2:
        assert value not in result.stderr


def test_plex_config_case_and_literal_percent_match_plexapi_behavior(tmp_path):
    config = tmp_path / "case-config.ini"
    config.write_text(
        "[Header]\nIdentifier=existing-case-id\nProduct=Family 100% Media\nDevice_Name=Family device\n"
    )
    headers = probe(tmp_path / "appdata", config=config)
    assert headers == {
        "X-Plex-Client-Identifier": "existing-case-id",
        "X-Plex-Product": "Family 100% Media",
        "X-Plex-Device-Name": "Family device",
    }


def test_config_defaults_do_not_override_identity_unlike_explicit_header_options(
    tmp_path,
):
    config = tmp_path / "defaults.ini"
    config.write_text(
        "[DEFAULT]\nidentifier=not-an-explicit-header\nproduct=Wrong product\n[header]\ndevice_name=Configured device\n"
    )
    headers = probe(tmp_path / "appdata", config=config)
    assert UUID(headers["X-Plex-Client-Identifier"]).version == 4
    assert headers["X-Plex-Product"] == "Wizarr"
    assert headers["X-Plex-Device-Name"] == "Configured device"


def test_failed_atomic_save_never_advertises_unpersisted_identifier(
    tmp_path, monkeypatch
):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "identity_fault_test", IDENTITY_MODULE
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    data_dir = tmp_path / "failed-write"
    for key in os.environ:
        if key.startswith("PLEXAPI_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("PLEXAPI_CONFIG_PATH", str(tmp_path / "missing.ini"))

    def fail_replace(*_args):
        raise OSError("Private filesystem details must not leak")

    with monkeypatch.context() as fault:
        fault.setattr(module.os, "replace", fail_replace)
        with pytest.raises(RuntimeError, match="Cannot initialize") as error:
            module.configure_plex_identity(data_dir)
    assert "Private filesystem" not in str(error.value)
    assert "PLEXAPI_HEADER_IDENTIFIER" not in os.environ
    assert not (data_dir / "plex-identity.json").exists()
    assert not list(data_dir.glob(".plex-identity-*"))
    assert UUID(probe(data_dir)["X-Plex-Client-Identifier"]).version == 4
