"""The short code and single-use link authorize one browser, once."""

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from app.services import portal_auth as auth
from tests import test_portal_auth as fixtures

EMAIL = fixtures.EMAIL
approved = fixtures.approved
mailbox = fixtures.mailbox


@pytest.fixture(autouse=True)
def clean_portal_tokens(session):
    auth.PortalToken.query.delete()
    session.commit()
    yield
    session.rollback()
    auth.PortalToken.query.delete()
    session.commit()


def _challenge(client, messages, **fields):
    result = client.post("/account", data=fields or {"email": EMAIL})
    assert result.status_code == 200
    body = messages[-1].get_content()
    code = re.search(r"\b[0-9]{6}\b", body)[0]
    token = re.search(r"confirm\?token=([\w-]+)", body)[1]
    return code, token


def _verify(client, code):
    return client.post("/account/code", data={"code": code})


def test_code_bound_to_original_browser_and_spends_link(
    app, client, mailbox, approved, monkeypatch
):
    monkeypatch.setattr("app.services.portal_login.secrets.randbelow", lambda _: 17)
    code, token = _challenge(client, mailbox)
    assert code == "000017"
    row = auth.PortalToken.query.one()
    assert code not in row.payload and token not in row.payload
    expires = row.expires_at.replace(tzinfo=UTC)
    assert timedelta(minutes=9) < expires - datetime.now(UTC) <= timedelta(minutes=10)
    phone = app.test_client()
    assert phone.get(f"/account/confirm?token={token}").status_code == 200
    assert _verify(phone, code).status_code == 400
    assert _verify(client, "000 017").status_code == 303
    assert _verify(client, code).status_code == 400
    assert phone.post("/account/confirm", data={"token": token}).status_code == 400
    assert auth.PortalToken.query.count() == 0
    with client.session_transaction() as state:
        assert state["portal"]["email"] == approved.email
        assert "portal_challenge" not in state
        assert "proof" not in state["portal"]
        assert "_user_id" not in state


def test_phone_confirmation_spends_code_without_signing_in_desktop(
    app, client, mailbox, approved
):
    code, token = _challenge(client, mailbox)
    phone = app.test_client()
    assert phone.post("/account/confirm", data={"token": token}).status_code == 303
    assert _verify(client, code).status_code == 400
    with client.session_transaction() as state:
        assert "portal" not in state
    with phone.session_transaction() as state:
        assert state["portal"]["email"] == approved.email


def test_wrong_guesses_exhaust_both_proofs(client, mailbox, approved):
    code, token = _challenge(client, mailbox)
    wrong = str((int(code) + 1) % 1_000_000).zfill(6)
    for _ in range(4):
        assert _verify(client, wrong).status_code == 400
    assert json.loads(auth.PortalToken.query.one().payload)["attempts"] == 1
    assert _verify(client, wrong).status_code == 400
    assert auth.PortalToken.query.count() == 0
    assert _verify(client, code).status_code == 400
    assert client.post("/account/confirm", data={"token": token}).status_code == 400


def test_code_expires_and_grants_are_checked_again(
    app, session, client, mailbox, approved
):
    code, _ = _challenge(client, mailbox)
    auth.PortalToken.query.one().expires_at = datetime.now(UTC) - timedelta(seconds=1)
    session.commit()
    assert _verify(client, code).status_code == 400
    other = app.test_client()
    code, _ = _challenge(other, mailbox)
    auth.grant_portal([approved], False)
    session.commit()
    assert _verify(other, code).status_code == 400


def test_resend_cooldown_and_replacement(client, mailbox, approved, monkeypatch):
    codes = iter((123456, 654321))
    monkeypatch.setattr(
        "app.services.portal_login.secrets.randbelow", lambda _: next(codes)
    )
    first_code, first_token = _challenge(client, mailbox)
    assert _challenge(client, mailbox, resend="1") == (first_code, first_token)
    assert len(mailbox) == 1
    with client.session_transaction() as state:
        state["portal_challenge"] = {
            **state["portal_challenge"],
            "issued": state["portal_challenge"]["issued"] - 61,
        }
    new_code, new_token = _challenge(
        client, mailbox, resend="1", email="other@example.org"
    )
    assert new_token != first_token
    assert len(mailbox) == 2 and mailbox[-1]["To"] == approved.email
    assert (
        client.post("/account/confirm", data={"token": first_token}).status_code == 400
    )
    assert _verify(client, first_code).status_code == 400
    assert _verify(client, new_code).status_code == 303


def test_code_requires_csrf_before_consuming(
    app, client, mailbox, approved, monkeypatch
):
    code, _ = _challenge(client, mailbox)
    monkeypatch.setitem(app.config, "WTF_CSRF_ENABLED", True)
    assert _verify(client, code).status_code == 400
    assert json.loads(auth.PortalToken.query.one().payload)["attempts"] == 5
