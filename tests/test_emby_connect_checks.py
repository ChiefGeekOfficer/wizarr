"""Read-only automatic status, exact-account evidence and safe failure records."""
# ruff: noqa: F811

from datetime import UTC, datetime, timedelta

import pytest
import requests

from app.extensions import db
from app.models import EmbyConnectOnboarding, MediaServer
from tests.test_emby_connect import PATH, UID, setup_connect, submit  # noqa: F401

STATUS = PATH + "/status"


def pending(client, setup_connect):
    inv, fake = setup_connect
    fake.result["IsPending"] = True
    submit(client)
    return inv, fake, EmbyConnectOnboarding.query.one()


def test_pending_checks_do_not_claim_confirmation_from_local_fields(
    client, setup_connect
):
    inv, fake, attempt = pending(client, setup_connect)
    before = len(fake.calls)
    response = client.post(STATUS)
    assert response.json["state"] == "pending"
    assert response.json["outcome"] == "waiting"
    assert response.json["checked_at"]
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["Retry-After"] == "15"
    assert not inv.used
    assert all(method == "GET" for method, _, _ in fake.calls[before:])
    assert fake.count("/Connect/Pending") == 0
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert attempt.link_is_pending is True


def test_confirmed_acknowledgement_completes_despite_unrelated_pending(
    client, setup_connect
):
    inv, fake, attempt = pending(client, setup_connect)
    # A trusted saved response was non-pending, but earlier read-back failed.
    attempt.state = "unverified"
    attempt.link_is_pending = False
    attempt.link_is_new_user_invitation = False
    db.session.commit()
    fake.pending = [{"Id": "other-guest-authorization"}]
    before = len(fake.calls)
    result = client.post(STATUS).json
    assert result["outcome"] == "complete"
    assert inv.used
    assert all(method == "GET" for method, _, _ in fake.calls[before:])
    assert fake.count("/Connect/Pending") == 0


@pytest.mark.parametrize(
    "pending_flag,new_flag",
    [(None, None), (None, False), (False, None), (True, False), (False, True)],
)
def test_unknown_or_pending_acknowledgement_never_completes(
    client, setup_connect, pending_flag, new_flag
):
    inv, _, attempt = pending(client, setup_connect)
    attempt.link_is_pending = pending_flag
    attempt.link_is_new_user_invitation = new_flag
    db.session.commit()
    assert client.post(STATUS).json["outcome"] != "complete"
    assert not inv.used


def test_automatic_check_requires_owner_and_csrf(app, client, setup_connect):
    _, fake, _ = pending(client, setup_connect)
    before = len(fake.calls)
    with app.test_client() as stranger:
        assert stranger.post(STATUS).status_code == 403
    original = app.config["WTF_CSRF_ENABLED"]
    app.config["WTF_CSRF_ENABLED"] = True
    try:
        assert client.post(STATUS).status_code == 400
    finally:
        app.config["WTF_CSRF_ENABLED"] = original
    assert len(fake.calls) == before
    assert client.get(STATUS).status_code == 405


def test_status_shared_throttle_and_provisioning_lease_prevent_overlapping_calls(
    client, setup_connect
):
    _, fake, attempt = pending(client, setup_connect)
    assert client.post(STATUS).json["outcome"] == "waiting"
    before = len(fake.calls)
    assert client.post(STATUS).json["outcome"] == "busy"
    assert len(fake.calls) == before
    attempt.last_checked_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(
        minutes=1
    )
    lease = datetime.now(UTC).replace(tzinfo=None)
    attempt.locked_at = lease
    db.session.commit()
    assert client.post(STATUS).json["outcome"] == "busy"
    assert attempt.locked_at == lease
    assert len(fake.calls) == before


def test_expired_invitation_stops_checks(client, setup_connect):
    inv, fake, _ = pending(client, setup_connect)
    inv.expires = datetime.now(UTC) - timedelta(days=1)
    db.session.commit()
    before = len(fake.calls)
    assert client.post(STATUS).json["outcome"] == "expired"
    assert len(fake.calls) == before


@pytest.mark.parametrize("endpoint", [STATUS, PATH])
def test_changed_invitation_target_never_queries_another_server(
    client, setup_connect, endpoint
):
    inv, fake, attempt = pending(client, setup_connect)
    other = MediaServer(
        name="Other",
        server_type="emby",
        url="https://other.invalid",
        api_key="OTHER-SECRET",
    )
    db.session.add(other)
    inv.servers = [other]
    db.session.commit()
    before = len(fake.calls)
    client.post(endpoint)
    assert attempt.state == "support"
    assert len(fake.calls) == before
    assert not inv.used


@pytest.mark.parametrize(
    "exception,code",
    [
        (requests.ConnectionError("PRIVATE-TOKEN"), "connection"),
        (requests.Timeout("PRIVATE-TOKEN"), "timeout"),
        (requests.exceptions.SSLError("PRIVATE-TOKEN"), "tls"),
    ],
)
def test_preflight_failures_have_safe_admin_diagnostics(
    client, setup_connect, monkeypatch, caplog, exception, code
):
    inv, fake = setup_connect

    def fail(*args, **kwargs):
        raise exception

    monkeypatch.setattr(fake, "request", fail)
    response = submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "new"
    assert attempt.diagnostic_stage == "preflight"
    assert attempt.diagnostic_code == code
    assert attempt.diagnostic_at
    assert not inv.used
    assert "PRIVATE-TOKEN" not in response.text + caplog.text
    assert "ADMIN-SECRET" not in response.text + caplog.text


def test_link_api_failure_keeps_status_and_stage_without_response_body(
    client, setup_connect
):
    _, fake = setup_connect
    fake.fail_path = f"/Users/{UID}/Connect/Link"
    fake.status = 403
    submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.diagnostic_stage == "link_account"
    assert attempt.diagnostic_code == "http"
    assert attempt.diagnostic_http_status == 403
    assert attempt.state == "link_error"


def test_password_failure_diagnostics_do_not_log_exception_secrets(
    client, setup_connect, monkeypatch, caplog
):
    _, fake = setup_connect
    original = fake.request

    def fail_password(method, url, **kwargs):
        if url.endswith("/Password"):
            raise requests.ConnectionError("PASSWORD-AND-TOKEN-SECRET")
        return original(method, url, **kwargs)

    monkeypatch.setattr(fake, "request", fail_password)
    response = submit(client)
    attempt = EmbyConnectOnboarding.query.one()
    assert attempt.state == "password"
    assert attempt.diagnostic_stage == "set_password"
    assert attempt.diagnostic_code == "connection"
    assert "PASSWORD-AND-TOKEN-SECRET" not in response.text + caplog.text
    assert fake.count("/Users/New") == 1


def test_poll_failure_preserves_progress_records_safe_error_and_backs_off(
    client, setup_connect
):
    inv, fake, attempt = pending(client, setup_connect)
    fake.fail_path = f"/Users/{UID}"
    fake.status = 503
    result = client.post(STATUS).json
    assert result["outcome"] == "error"
    assert result["retry_after"] == 30
    assert attempt.state == "pending"
    assert attempt.diagnostic_stage == "verify_link"
    assert attempt.diagnostic_http_status == 503
    assert not inv.used
    assert not attempt.locked_at
    assert "ADMIN-SECRET" not in str(result)
    assert "DO-NOT-EXPOSE" not in str(result)


def test_signup_checks_never_link_or_create_again(client, setup_connect):
    inv, fake = setup_connect
    fake.result["IsNewUserInvitation"] = True
    submit(client)
    before = len(fake.calls)
    assert client.post(STATUS).json["outcome"] == "retry_required"
    assert all(method == "GET" for method, _, _ in fake.calls[before:])
    assert fake.count("/Users/New") == 1
    assert fake.count(f"/Users/{UID}/Connect/Link") == 1
    assert not inv.used
