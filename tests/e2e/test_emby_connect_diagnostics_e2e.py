"""Admin diagnostics expose safe history and perform a read-only API probe."""

import os
from datetime import UTC, datetime
from pathlib import Path

from playwright.sync_api import expect

from app.extensions import db
from app.models import EmbyConnectOnboarding, Invitation, MediaServer, User
from tests.e2e.test_emby_lan_visibility_e2e import no_external_services  # noqa: F401
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401


def test_saved_failure_and_connection_probe_keep_journal_unchanged(
    invite_admin,  # noqa: F811
    monkeypatch,
):
    page = invite_admin
    page.set_viewport_size({"width": 1440, "height": 1400})
    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="https://unused.invalid",
        api_key="PRIVATE-ADMIN-KEY",
    )
    invite = Invitation(
        code="FAMILYSETUP", servers=[server], emby_account_mode="optional"
    )
    db.session.add(invite)
    db.session.flush()
    attempt = EmbyConnectOnboarding(
        invitation_id=invite.id,
        server_id=server.id,
        slot="single",
        owner_hash="private-owner-hash",
        username="Family member",
        email="family@example.com",
        connect_email="family@example.com",
        state="new",
        diagnostic_stage="preflight",
        diagnostic_code="http",
        diagnostic_http_status=401,
        diagnostic_at=datetime.now(UTC).replace(tzinfo=None),
    )
    db.session.add(attempt)
    db.session.commit()
    attempt_id = attempt.id
    calls = []
    monkeypatch.setattr(
        "app.services.emby_diagnostics.EmbyClient", lambda **kwargs: object()
    )

    def read_users(_client, method, path):
        calls.append((method, path))
        return [{"Id": "PRIVATE-USER-ID", "Name": "PRIVATE-USER-NAME"}]

    monkeypatch.setattr("app.services.emby_diagnostics.connect_request", read_users)
    page.get_by_role("button", name="Invitations", exact=True).click()
    row = page.locator(f'.invite-row[data-invite-id="{invite.id}"]')
    row.locator("summary").click()
    row.get_by_role("button", name="Setup diagnostics", exact=True).click()
    panel = page.locator(f"#emby-diagnostics-{invite.id}")
    expect(
        panel.get_by_role("heading", name="Setup diagnostics", exact=True)
    ).to_be_visible()
    expect(panel.get_by_text(f"EC-{attempt_id}", exact=True)).to_be_visible()
    expect(panel.get_by_text("HTTP 401", exact=True)).to_be_visible()
    expect(panel).to_contain_text("Check the configured administrator API key")
    assert not calls
    panel.get_by_role("button", name="Check Emby connection", exact=True).click()
    expect(panel.get_by_role("status")).to_contain_text("Emby connection confirmed")
    expect(panel.get_by_text("HTTP 401", exact=True)).to_be_visible()
    assert calls == [("GET", "/Users")]
    assert "PRIVATE-" not in page.content()
    assert "private-owner-hash" not in page.content()
    db.session.expire_all()
    saved = db.session.get(EmbyConnectOnboarding, attempt_id)
    assert (
        saved.state,
        saved.diagnostic_stage,
        saved.diagnostic_code,
        saved.diagnostic_http_status,
    ) == (
        "new",
        "preflight",
        "http",
        401,
    )
    assert saved.external_user_id is None
    assert User.query.count() == 0
    assert not db.session.get(Invitation, invite.id).used
    panel.scroll_into_view_if_needed()
    if output := os.getenv("EMBY_SCREENSHOTS"):
        folder = Path(output)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(folder / "admin-setup-diagnostics.png"), animations="disabled"
        )


def test_invitation_progress_refresh_updates_saved_state_without_remote_calls(
    invite_admin,  # noqa: F811
    monkeypatch,
):
    page = invite_admin
    page.set_viewport_size({"width": 1440, "height": 1100})
    server = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="https://unused.invalid",
        api_key="PRIVATE-KEY",
    )
    invite = Invitation(
        code="FAMILYSIGNUP", servers=[server], emby_account_mode="optional"
    )
    db.session.add(invite)
    db.session.flush()
    attempt = EmbyConnectOnboarding(
        invitation_id=invite.id,
        server_id=server.id,
        slot="single",
        owner_hash="private-owner",
        username="Family member",
        email="family@example.com",
        connect_email="family@example.com",
        state="connect_waiting",
    )
    db.session.add(attempt)
    db.session.commit()

    def no_remote(*args, **kwargs):
        raise AssertionError("Refreshing saved status must not call Emby")

    monkeypatch.setattr("app.services.emby_diagnostics.connect_request", no_remote)
    monkeypatch.setattr("app.services.emby_connect.connect_request", no_remote)
    page.get_by_role("button", name="Invitations", exact=True).click()
    row = page.locator(f'.invite-row[data-invite-id="{invite.id}"]')
    badge = page.locator(f"#emby-setup-badge-{invite.id}")
    expect(badge).to_contain_text("Waiting for Connect signup")
    row.locator("summary").click()
    status = page.locator(f"#emby-setup-status-{invite.id}")
    expect(status).to_contain_text("cannot see whether central signup")
    if output := os.getenv("EMBY_SCREENSHOTS"):
        folder = Path(output)
        folder.mkdir(parents=True, exist_ok=True)
        page.screenshot(
            path=str(folder / "admin-connect-progress.png"), animations="disabled"
        )
    attempt.state = "complete"
    db.session.commit()
    status.get_by_role("button", name="Refresh status", exact=True).click()
    expect(status).to_contain_text("Connect verified")
    expect(badge).to_contain_text("Connect verified")
    assert User.query.count() == 0
