"""Mobile UI against the real Flask app with all Emby HTTP calls mocked."""

import os
import threading
from pathlib import Path

import pytest
from playwright.sync_api import expect
from werkzeug.serving import make_server

from app.extensions import db
from app.models import Invitation
from tests.test_emby_connect import setup_connect  # noqa: F401 - shared fixture


@pytest.fixture
def connect_server(app, setup_connect):  # noqa: F811 - imported pytest fixture
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    yield f"http://127.0.0.1:{server.server_port}", setup_connect
    server.shutdown()
    worker.join(timeout=5)


def _screenshot(page, name):
    if output := os.getenv("EMBY_SCREENSHOTS"):
        folder = Path(output)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(folder / f"{name}.png"), full_page=True)


def test_phone_connect_prefill_pending_confirmation_and_each_tv(page, connect_server):
    url, (_inv, fake) = connect_server
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}/emby/connect/CONNECT1")
    expect(page.get_by_role("heading", name="Set up your accounts")).to_be_visible()
    _screenshot(page, "emby-connect-mobile")
    page.get_by_label("Username", exact=True).fill("family")
    page.get_by_label("Email", exact=True).fill("family@example.com")
    expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
        "family@example.com"
    )
    page.get_by_label("Emby Connect email", exact=True).fill("connect@example.com")
    page.get_by_label("Email", exact=True).fill("contact@example.com")
    expect(page.get_by_label("Emby Connect email", exact=True)).to_have_value(
        "connect@example.com"
    )
    page.get_by_label("Local server password", exact=True).fill("LocalPassword1")
    page.get_by_label("Confirm local password", exact=True).fill("LocalPassword1")
    page.get_by_role("checkbox").check()
    fake.result["IsPending"] = True
    fake.pending = [{"UnknownPendingEntry": True}]
    page.get_by_role("button", name="Create local account and link Connect").click()
    expect(page.get_by_role("heading", name="Check your email")).to_be_visible()
    _screenshot(page, "emby-connect-pending-mobile")
    fake.pending = []
    page.get_by_role("button", name="I've confirmed the email — check link").click()
    expect(page.get_by_role("heading", name="Connect link verified")).to_be_visible()
    _screenshot(page, "emby-connect-verified-mobile")
    assert fake.count("/Users/New") == 1
    assert "ADMIN-SECRET" not in page.content()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")


def test_phone_local_only_keeps_normal_form(page, connect_server):
    url, (inv, _fake) = connect_server
    local = Invitation(
        code="LOCAL123", emby_account_mode="local", servers=list(inv.servers)
    )
    db.session.add(local)
    db.session.commit()
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{url}/j/LOCAL123")
    page.locator("#accept-invite-btn").click()
    expect(page.locator("#welcome-screen")).to_be_hidden()
    expect(page.locator("#form-screen")).to_have_css("opacity", "1")
    for field in page.locator("#form-screen .form-field").all():
        expect(field).to_have_css("opacity", "1")
    expect(page.locator("#form-screen")).to_be_visible()
    expect(
        page.get_by_text(
            "Local only — create a username and password for this Emby server."
        )
    ).to_be_visible()
    assert page.locator('input[name="connect_email"]').count() == 0
    _screenshot(page, "emby-local-only-mobile")
