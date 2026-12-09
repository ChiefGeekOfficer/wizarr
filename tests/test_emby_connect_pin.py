"""PIN proof uses only fake HTTP; no credentials are sent to Emby Connect."""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
import requests
from flask import Flask

from app.services import emby_connect_pin as pin


class FakeHTTP:
    def __init__(self):
        self.calls = []
        self.confirmed = False
        self.expired = False
        self.fail = None
        self.fail_status = 500
        self.timeout = False
        self.wrong_server = False
        self.exchange_user = "local-user"
        self.me_user = "local-user"
        self.connect_name = "connect-family"
        self.profile_name = "connect-family"
        self.invalid = None
        self.pin_device_mismatch = False

    def request(self, method, url, **kwargs):
        path = urlsplit(url).path
        self.calls.append((method, url, kwargs))
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == (3, 10)
        assert "ADMIN-SECRET" not in str(kwargs)
        if path == self.fail and self.timeout:
            raise requests.Timeout("DO-NOT-EXPOSE-RESPONSE SECRET-TOKEN")
        response = requests.Response()
        response.status_code = self.fail_status if path == self.fail else 200
        if path == self.fail:
            result = {"error": "DO-NOT-EXPOSE-RESPONSE SECRET-TOKEN"}
        elif path == "/service/pin" and method == "POST":
            result = {
                "Pin": "123456",
                "DeviceId": "wrong"
                if self.pin_device_mismatch
                else kwargs["data"]["deviceId"],
            }
        elif path == "/service/pin":
            result = {"IsConfirmed": self.confirmed, "IsExpired": self.expired}
        elif path == "/service/pin/authenticate":
            result = {"AccessToken": "CENTRAL-TOKEN", "UserId": "central-user"}
        elif path == "/service/servers":
            assert kwargs["headers"]["X-Connect-UserToken"] == "CENTRAL-TOKEN"
            result = [
                {
                    "SystemId": "wrong" if self.wrong_server else "target-server",
                    "AccessKey": "EXCHANGE-TOKEN",
                    "Url": "https://attacker.invalid",
                    "LocalAddress": "http://169.254.169.254",
                }
            ]
        elif path == "/System/Info/Public":
            result = {"Id": "target-server"}
        elif path == "/Connect/Exchange":
            assert kwargs["headers"]["X-Emby-Token"] == "EXCHANGE-TOKEN"
            assert kwargs["params"] == {
                "format": "json",
                "ConnectUserId": "central-user",
            }
            result = {"LocalUserId": self.exchange_user, "AccessToken": "LOCAL-TOKEN"}
        elif path == "/Users/Me":
            assert kwargs["headers"]["X-Emby-Token"] == "LOCAL-TOKEN"
            result = {
                "Id": self.me_user,
                "ConnectUserName": self.connect_name,
                "ConnectLinkType": "LinkedUser",
            }
        elif path == "/service/user":
            result = {"Id": "central-user", "Name": self.profile_name}
        elif path == "/Sessions/Logout":
            assert method == "POST"
            assert kwargs["headers"]["X-Emby-Token"] == "LOCAL-TOKEN"
            result = {}
        else:
            raise AssertionError(f"Forbidden request: {method} {path}")
        response._content = json.dumps(
            None if path == self.invalid else result
        ).encode()
        return response

    def count(self, path):
        return sum(urlsplit(url).path == path for _, url, _ in self.calls)


@pytest.fixture
def harness(monkeypatch):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "pin-unit-test-secret"
    fake = FakeHTTP()
    monkeypatch.setattr(pin, "get_http_session", lambda: fake)
    commits = Mock()
    monkeypatch.setattr(
        pin,
        "db",
        SimpleNamespace(session=SimpleNamespace(commit=commits, rollback=Mock())),
    )
    attempt = SimpleNamespace(
        id=1,
        server_id=2,
        external_user_id="local-user",
        connect_name="connect-family",
        connect_pin_secret=None,
        connect_pin_created_at=None,
        connect_verified_at=None,
    )
    client = SimpleNamespace(
        server_id=2,
        url="https://configured-emby.invalid",
        _headers=lambda: {"X-Emby-Token": "ADMIN-SECRET"},
    )
    with app.app_context():
        yield attempt, client, fake, commits


def test_create_encrypts_binds_and_reuses_pin(harness):
    attempt, client, fake, commits = harness
    assert pin.create_pin(attempt, client) == "123456"
    assert "123456" not in attempt.connect_pin_secret
    assert pin.display_pin(attempt) == "123456"
    assert pin.create_pin(attempt, client) == "123456"
    assert fake.count("/service/pin") == 1
    assert commits.call_count == 1
    saved = json.loads(pin._cipher().decrypt(attempt.connect_pin_secret.encode()))
    assert len(saved["DeviceId"]) == 64
    assert saved["attempt_id"] == attempt.id
    assert saved["server_id"] == attempt.server_id
    assert saved["local_user_id"] == attempt.external_user_id
    assert "AccessToken" not in saved


@pytest.mark.parametrize(
    "field,value",
    [
        ("id", 9),
        ("server_id", 9),
        ("external_user_id", "other"),
        ("connect_pin_secret", "tampered"),
    ],
)
def test_pin_cannot_be_transplanted_or_tampered(harness, field, value):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    setattr(attempt, field, value)
    assert pin.display_pin(attempt) is None
    assert pin.check_pin(attempt, client) == "expired"
    assert fake.count("/service/pin") == 1
    assert attempt.connect_pin_secret is None


@pytest.mark.parametrize(
    "delta", [timedelta(minutes=10), timedelta(minutes=11), timedelta(seconds=-1)]
)
def test_pin_has_local_ten_minute_deadline(harness, monkeypatch, delta):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    created = attempt.connect_pin_created_at
    monkeypatch.setattr(pin, "_now", lambda: created + delta)
    assert pin.display_pin(attempt) is None
    assert pin.check_pin(attempt, client) == "expired"
    assert fake.count("/service/pin") == 1


def test_unconfirmed_pin_never_exchanges(harness):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    assert pin.check_pin(attempt, client) == "waiting"
    assert pin.display_pin(attempt) == "123456"
    assert fake.count("/service/pin/authenticate") == 0
    assert attempt.connect_verified_at is None


def test_expired_pin_never_exchanges_even_if_confirmed(harness):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.expired = fake.confirmed = True
    assert pin.check_pin(attempt, client) == "expired"
    assert fake.count("/service/pin/authenticate") == 0
    assert attempt.connect_pin_secret is None


def test_full_exact_account_proof_uses_no_admin_and_revokes_local_session(harness):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.confirmed = True
    assert pin.check_pin(attempt, client) == "verified"
    assert attempt.connect_verified_at is not None
    assert attempt.connect_pin_secret is None
    assert fake.count("/Sessions/Logout") == 1
    assert {urlsplit(url).hostname for _, url, _ in fake.calls} == {
        "connect.emby.media",
        "configured-emby.invalid",
    }
    # A consumed challenge cannot exchange again.
    assert pin.check_pin(attempt, client) == "expired"
    assert fake.count("/service/pin/authenticate") == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("wrong_server", True),
        ("exchange_user", "another-user"),
        ("me_user", "another-user"),
        ("connect_name", "changed-link"),
    ],
)
def test_wrong_account_or_server_never_completes(harness, field, value):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.confirmed = True
    setattr(fake, field, value)
    assert pin.check_pin(attempt, client) == "wrong_account"
    assert attempt.connect_verified_at is None
    assert attempt.connect_name == "connect-family"
    assert attempt.connect_pin_secret is None
    if field != "wrong_server":
        assert fake.count("/Sessions/Logout") == 1


def test_unknown_checkpoint_requires_authenticated_profile_match(harness):
    attempt, client, fake, _ = harness
    attempt.connect_name = None
    pin.create_pin(attempt, client)
    fake.confirmed = True
    assert pin.check_pin(attempt, client) == "verified"
    assert attempt.connect_name == "connect-family"
    assert fake.count("/service/user") == 1


def test_unknown_checkpoint_rejects_profile_mismatch(harness):
    attempt, client, fake, _ = harness
    attempt.connect_name = None
    pin.create_pin(attempt, client)
    fake.confirmed = True
    fake.profile_name = "wrong-account"
    assert pin.check_pin(attempt, client) == "wrong_account"
    assert attempt.connect_name is None
    assert attempt.connect_verified_at is None


@pytest.mark.parametrize(
    "path",
    [
        "/service/pin",
        "/service/pin/authenticate",
        "/service/servers",
        "/System/Info/Public",
        "/Connect/Exchange",
        "/Users/Me",
    ],
)
@pytest.mark.parametrize("failure", ["http", "timeout", "redirect", "invalid"])
def test_failure_is_sanitized_and_never_marks_verified(harness, path, failure, caplog):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.confirmed = True
    if failure == "invalid":
        fake.invalid = path
    else:
        fake.fail = path
        fake.timeout = failure == "timeout"
        fake.fail_status = 302 if failure == "redirect" else 500
    assert pin.check_pin(attempt, client) == "error"
    assert attempt.connect_verified_at is None
    if path == "/service/pin":
        assert pin.display_pin(attempt) == "123456"
    else:
        assert attempt.connect_pin_secret is None
    assert "DO-NOT-EXPOSE" not in caplog.text
    assert "TOKEN" not in caplog.text


def test_create_rejects_mismatched_device_and_sanitizes_exception(harness):
    attempt, client, fake, _ = harness
    fake.pin_device_mismatch = True
    with pytest.raises(pin.PinVerificationError) as exc:
        pin.create_pin(attempt, client)
    assert "TOKEN" not in str(exc.value)
    assert attempt.connect_pin_secret is None


def test_logout_failure_does_not_destroy_successful_proof(harness):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.confirmed = True
    fake.fail = "/Sessions/Logout"
    assert pin.check_pin(attempt, client) == "verified"
    assert attempt.connect_verified_at is not None


def test_exchange_challenge_is_consumed_before_http(harness, monkeypatch):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.confirmed = True
    original = fake.request

    def request(method, url, **kwargs):
        if urlsplit(url).path == "/service/pin/authenticate":
            assert attempt.connect_pin_secret is None
            assert attempt.connect_pin_created_at is None
        return original(method, url, **kwargs)

    monkeypatch.setattr(fake, "request", request)
    assert pin.check_pin(attempt, client) == "verified"


def test_create_commit_failure_is_sanitized(harness):
    attempt, client, _, commits = harness
    commits.side_effect = RuntimeError("DATABASE SECRET-TOKEN")
    with pytest.raises(pin.PinVerificationError) as exc:
        pin.create_pin(attempt, client)
    assert "TOKEN" not in str(exc.value)
    pin.db.session.rollback.assert_called_once()


def test_poll_can_retry_same_challenge_after_transient_error(harness):
    attempt, client, fake, _ = harness
    pin.create_pin(attempt, client)
    fake.fail = "/service/pin"
    fake.timeout = True
    assert pin.check_pin(attempt, client) == "error"
    assert pin.display_pin(attempt) == "123456"
    fake.fail = None
    fake.confirmed = True
    assert pin.check_pin(attempt, client) == "verified"


def test_existing_setup_pin_cannot_be_used_as_invitation_proof(harness):
    attempt, client, _fake, _commits = harness
    attempt.pin_purpose = "existing-user"
    pin.create_pin(attempt, client)
    assert pin.display_pin(attempt) == "123456"
    attempt.pin_purpose = "invitation"
    assert pin.display_pin(attempt) is None


@pytest.mark.parametrize(
    "purpose,expected", [("invitation", "123456"), ("existing-user", None)]
)
def test_legacy_pin_payload_is_invitation_only(harness, purpose, expected):
    attempt, client, _fake, _commits = harness
    pin.create_pin(attempt, client)
    data = json.loads(pin._cipher().decrypt(attempt.connect_pin_secret.encode()))
    data.pop("purpose")
    attempt.connect_pin_secret = (
        pin._cipher().encrypt(json.dumps(data).encode()).decode()
    )
    attempt.pin_purpose = purpose
    assert pin.display_pin(attempt) == expected
