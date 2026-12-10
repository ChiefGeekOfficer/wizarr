"""Admin WatchState controls in a real browser; no live sync or credentials."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import User, WatchStateLink
from app.services import watchstate, watchstate_discovery
from tests.e2e.test_user_server_invites_e2e import (  # noqa: F401
    existing_user,
    invite_admin,
    no_external_services,
)


def capture(page, filename):
    if output := os.environ.get("WIZARR_WATCHSTATE_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / filename), full_page=True)


def observe_streams(page):
    """Keep native networking while exposing stream lifecycle to assertions."""
    page.add_init_script("""(() => {
      window.watchstateStreams = [];
      const NativeEventSource = window.EventSource;
      window.EventSource = class extends NativeEventSource {
        constructor(...args) {
          super(...args);
          window.watchstateStreams.push(this);
        }
      };
    })();""")


def assert_streams_closed(page):
    page.wait_for_function(
        "window.watchstateStreams.length > 0 && "
        "window.watchstateStreams.every(stream => stream.readyState === 2)"
    )


@pytest.fixture
def watchstate_page(existing_user, monkeypatch):  # noqa: F811
    page, user_id, _plex_id, emby_id, *_ = existing_user
    emby = User(
        username="Aunt Jane on Emby",
        email="jane@example.com",
        token="emby-exact-user-id",
        code="accepted-invite",
        server_id=emby_id,
    )
    db.session.add(emby)
    db.session.commit()
    monkeypatch.setattr(
        "app.services.watchstate_client.WatchStateClient.check_version",
        lambda self: "1.11.1",
    )
    return page, page.url.split("/admin")[0], user_id, emby.id


def configure(page, base):
    page.goto(base + "/settings/watchstate")
    page.get_by_label("WatchState address", exact=True).fill(
        "http://watchstate.invalid:8080"
    )
    page.get_by_label("WatchState API key", exact=True).fill("PRIVATE-WATCHSTATE-KEY")
    page.get_by_label("Enable WatchState integration", exact=True).check()
    page.get_by_label("After Plex → Emby signup", exact=True).select_option("map")
    page.get_by_role("button", name="Save changes", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("settings saved")
    expect(page.get_by_label("WatchState API key", exact=True)).to_have_value("")
    assert "PRIVATE-WATCHSTATE-KEY" not in page.content()


def cached_discovery(user_id, state="missing"):
    user = db.session.get(User, user_id)
    row = watchstate_discovery.enqueue(user)
    row.state = state
    row.checked_at = datetime.now(UTC).replace(tzinfo=None)
    row.message = (
        "No saved watch-history match was found."
        if state == "missing"
        else "Existing WatchState match found automatically."
    )
    db.session.commit()


def test_watchstate_settings_saved_test_and_user_navigation(watchstate_page):
    page, base, user_id, _ = watchstate_page
    page.set_viewport_size({"width": 1440, "height": 1000})
    configure(page, base)
    cached_discovery(user_id)
    page.get_by_role("button", name="Test connection", exact=True).click()
    expect(page.get_by_role("status")).to_contain_text("The saved API key works")
    capture(page, "settings-desktop.png")
    page.goto(base + "/admin")
    page.get_by_role("button", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{user_id}"]')
    card.get_by_title("View details", exact=True).click()
    page.get_by_role("link", name="Watch history", exact=True).click()
    expect(page).to_have_url(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_text("Choose the other account", exact=True)).to_be_visible()


def test_watchstate_pair_actions_mobile_and_real_status_stream(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    observe_streams(page)
    configure(page, base)
    cached_discovery(user_id)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(base + f"/users/{user_id}/watchstate")
    page.locator("#watchstate-target-user").select_option(str(emby_id))
    page.get_by_role("button", name="Create watch-history match", exact=True).click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    expect(
        page.get_by_text("Work continues in the background.", exact=False)
    ).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "identity-check-mobile.png")
    page.evaluate("window.watchstateDocumentMarker = true")
    db.session.expire_all()
    link = WatchStateLink.query.one()
    link.identity = "jane"
    link.plex_backend = "plex"
    link.emby_backend = "emby"
    link.state = "ready"
    link.message = "Exact Plex and Emby accounts are connected in WatchState."
    db.session.commit()
    # A real SSE response updates the existing document, without navigation.
    expect(page.get_by_text("Matched", exact=True)).to_be_visible(timeout=20_000)
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert_streams_closed(page)
    expect(page.locator("#watchstate-live-status")).to_contain_text(
        "Status is up to date"
    )
    expect(
        page.get_by_role("button", name="Create watch-history match")
    ).not_to_be_visible()
    expect(page.get_by_role("button", name="Sync Plex → Emby once")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "mapped-account-mobile.png")
    page.get_by_label(
        "These accounts belong to the same person. Sync may change watched status and resume progress.",
        exact=True,
    ).check()
    page.get_by_role("button", name="Keep both in sync", exact=True).click()
    expect(page.get_by_text("Queued", exact=True)).to_be_visible()
    db.session.expire_all()
    assert WatchStateLink.query.one().action == "two_way"


def test_watchstate_disabled_integration_has_no_mutation_controls(watchstate_page):
    page, base, user_id, _ = watchstate_page
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_role("status")).to_contain_text("Enable and test WatchState")
    expect(
        page.get_by_role("button", name="Create watch-history match", exact=True)
    ).to_have_count(0)
    assert not watchstate.config()["enabled"]


def test_watchstate_interrupted_command_shows_recovery_controls(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id)
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="review",
        phase="uncertain",
        action="copy",
        command="state:import --user jane --select-backend plex --force-full",
        message="A command submission was interrupted. No duplicate was submitted.",
    )
    db.session.add(link)
    db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1000})
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_role("button", name="Sync Plex → Emby once")).to_have_count(0)
    expect(
        page.get_by_role("button", name="Resume tracking this command")
    ).to_be_visible()
    capture(page, "interrupted-command-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "interrupted-command-mobile.png")
    page.get_by_label("Existing WatchState command token", exact=True).fill("a" * 64)
    page.get_by_role("button", name="Resume tracking this command", exact=True).click()
    expect(page.get_by_text("Recovering", exact=True)).to_be_visible()
    db.session.expire_all()
    assert WatchStateLink.query.one().command_token == "a" * 64


def test_removed_account_keeps_recovery_without_new_sync_controls(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id)
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="review",
        phase="uncertain",
        action="copy",
        command="state:import --user jane --select-backend plex --force-full",
    )
    db.session.add(link)
    db.session.commit()
    db.session.delete(db.session.get(User, user_id))
    db.session.commit()
    page.goto(base + f"/users/{emby_id}/watchstate")
    expect(page.get_by_text("Account unavailable", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="Sync Plex → Emby once")).to_have_count(0)
    expect(
        page.get_by_role("button", name="Resume tracking this command")
    ).to_be_visible()


def test_copy_completion_streams_clear_result_and_counts(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    observe_streams(page)
    configure(page, base)
    cached_discovery(user_id, "matched")
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="exporting",
        phase="export",
        action="copy",
        command_token="PRIVATE-COMMAND-TOKEN",
        message="Updating Emby watch history.",
    )
    db.session.add(link)
    db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "exporting"
    )
    page.evaluate("window.watchstateDocumentMarker = true")
    page.get_by_text("Match details", exact=True).click()
    db.session.expire_all()
    link = db.session.get(WatchStateLink, link.id)
    link.state = "ready"
    link.phase = None
    link.message = (
        "One-time sync completed. Plex import and Emby export finished successfully. "
        "WatchState does not report an exported-item total; check a few watched "
        "items in Emby to confirm the result."
    )
    link.result_details = {
        "import": {
            "status": "completed",
            "finished_at": "2026-12-09T22:00:00+00:00",
            "exit_code": 0,
            "reason": None,
            "counts": {
                "movies_added": 120,
                "movies_updated": 3,
                "movies_failed": 0,
                "episodes_added": 750,
                "episodes_updated": 12,
                "episodes_failed": 0,
            },
        },
        "export": {
            "status": "completed",
            "finished_at": "2026-12-09T22:00:02+00:00",
            "exit_code": 0,
            "reason": None,
            "export_count_status": "confirmed",
            "export_counts": {
                "watched_updates": 32,
                "resume_updates": 5,
                "failed_updates": 0,
            },
        },
    }
    db.session.commit()
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "ready", timeout=10_000
    )
    expect(page.get_by_text("One-time sync completed.", exact=False)).to_be_visible()
    expect(page.get_by_text("Sync completed", exact=True)).to_be_visible()
    expect(page.get_by_text("Needs attention", exact=True)).to_have_count(0)
    expect(page.get_by_text("Could not finish", exact=True)).to_have_count(0)
    results = page.get_by_test_id("watchstate-results")
    expect(results).to_contain_text("Watched-state updates confirmed in Emby: 32")
    expect(results).to_contain_text("Resume-position updates confirmed in Emby: 5")
    expect(results).to_contain_text("Failed update requests reported: 0")
    expect(
        page.get_by_text(
            "WatchState does not report an exported-item total", exact=False
        )
    ).to_have_count(0)
    assert "120" in page.locator("#watchstate-content").inner_text()
    assert "750" in page.locator("#watchstate-content").inner_text()
    expect(
        page.locator("details").filter(
            has=page.get_by_text("Match details", exact=True)
        )
    ).to_have_attribute("open", "")
    assert "PRIVATE-COMMAND-TOKEN" not in page.content()
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert_streams_closed(page)
    capture(page, "sync-completed-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "sync-completed-mobile.png")
    acknowledgement = page.get_by_label(
        "These accounts belong to the same person. Sync may change watched status and resume progress.",
        exact=True,
    )
    acknowledgement.check()
    page.wait_for_timeout(1200)
    expect(acknowledgement).to_be_checked()


def test_sync_needing_attention_explains_phase_and_failure_counts(watchstate_page):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id, "matched")
    reason = "WatchState reported 2 movie and 1 episode import failures."
    db.session.add(
        WatchStateLink(
            plex_user_id=user_id,
            emby_user_id=emby_id,
            identity="jane",
            plex_backend="plex",
            emby_backend="emby",
            state="review",
            action="copy",
            phase=None,
            message=reason,
            result_details={
                "import": {
                    "status": "review",
                    "finished_at": "2026-12-09T22:00:00+00:00",
                    "exit_code": 0,
                    "reason": reason,
                    "counts": {
                        "movies_added": 120,
                        "movies_updated": 3,
                        "movies_failed": 2,
                        "episodes_added": 750,
                        "episodes_updated": 12,
                        "episodes_failed": 1,
                    },
                }
            },
        )
    )
    db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_text("Needs attention", exact=True)).to_be_visible()
    results = page.get_by_test_id("watchstate-results")
    expect(results).to_contain_text("Plex import — Needs review")
    expect(results).to_contain_text(reason)
    expect(results).to_contain_text("movies: 120 added, 3 updated, 2 failed")
    expect(results).to_contain_text("Episodes: 750 added, 12 updated, 1 failed")
    expect(results).not_to_contain_text("Emby export — Completed")
    capture(page, "sync-needs-attention-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "sync-needs-attention-mobile.png")


@pytest.fixture
def unresolved_plex_pair(watchstate_page, monkeypatch):
    from types import SimpleNamespace

    from tests.test_watchstate import FakeWatchState

    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id)
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        state="error",
        action="create",
        message="Select and confirm the exact Plex account; Wizarr could not verify it automatically.",
    )
    db.session.add(link)
    db.session.commit()
    api = FakeWatchState()
    monkeypatch.setattr(watchstate, "client", lambda: api)
    monkeypatch.setattr(
        "app.services.watchstate_identity._plex_members",
        lambda _source: [
            SimpleNamespace(
                id=42,
                username="actual_login",
                title="Aunt Jane",
                email="jane@example.com",
                token="PRIVATE-CANDIDATE-TOKEN",
            ),
            SimpleNamespace(
                id=67,
                username="other_login",
                title="Other Person",
                email="other@example.com",
                token="OTHER-PRIVATE-CANDIDATE-TOKEN",
            ),
        ],
    )
    return page, base, user_id, link.id, api


def test_unresolved_match_selects_redacted_plex_account_without_sync(
    unresolved_plex_pair,
):
    page, base, user_id, link_id, api = unresolved_plex_pair
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(
        page.get_by_text(
            "For the full warning, open WatchState’s Console command history.",
            exact=False,
        )
    ).to_have_count(0)
    page.locator('button[value="choose_plex"]').click()
    chooser = page.get_by_label("Plex account", exact=True)
    expect(chooser).to_be_visible()
    expect(chooser).to_contain_text("actual_login")
    expect(chooser).to_contain_text("Aunt Jane")
    expect(chooser).to_contain_text("jane@example.com")
    assert "PRIVATE-CANDIDATE-TOKEN" not in page.content()
    assert "PRIVATE-PLEX-TOKEN" not in page.content()
    assert api.writes == api.jobs == api.patch_calls == []
    db.session.expire_all()
    assert db.session.get(WatchStateLink, link_id).state == "error"
    capture(page, "plex-account-choice-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "plex-account-choice-mobile.png")
    chooser.select_option("42")
    page.get_by_role(
        "button", name="Confirm Plex account and create match", exact=True
    ).click()
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "queued"
    )
    db.session.expire_all()
    link = db.session.get(WatchStateLink, link_id)
    assert link.plex_remote_id == "42"
    assert link.action == "create"
    assert not link.command_token
    assert api.writes == api.jobs == api.patch_calls == []


@pytest.mark.parametrize("invalid_id", ["not-a-plex-id", "999"])
def test_unresolved_match_rejects_tampered_plex_selection(
    unresolved_plex_pair, invalid_id
):
    page, base, user_id, link_id, api = unresolved_plex_pair
    page.goto(base + f"/users/{user_id}/watchstate")
    page.locator('button[value="choose_plex"]').click()
    chooser = page.get_by_label("Plex account", exact=True)
    chooser.evaluate(
        "(select, value) => select.add(new Option('Invalid account', value))",
        invalid_id,
    )
    chooser.select_option(invalid_id)
    page.get_by_role(
        "button", name="Confirm Plex account and create match", exact=True
    ).click()
    expect(page.get_by_role("alert")).to_be_visible()
    expect(page.get_by_label("Plex account", exact=True)).to_be_visible()
    db.session.expire_all()
    link = db.session.get(WatchStateLink, link_id)
    assert link.state == "error"
    assert not link.plex_remote_id
    assert not link.command_token
    assert api.writes == api.jobs == api.patch_calls == []


@pytest.mark.parametrize("protected_home", [False, True])
def test_plex_access_failure_explains_next_step_without_command_history(
    unresolved_plex_pair, monkeypatch, app, protected_home
):
    page, base, user_id, link_id, api = unresolved_plex_pair
    link = db.session.get(WatchStateLink, link_id)
    emby_remote_id = link.emby_user.token
    monkeypatch.setattr(
        api, "server_uuid", lambda kind, *_: f"{kind}-uuid", raising=False
    )

    def server_users(kind, *_args, **_kwargs):
        if kind == "emby":
            return [{"id": emby_remote_id}]
        return [
            {
                "id": "42",
                "name": "actual_login",
                "token": "",
                "type": "H" if protected_home else "E",
                "protected": protected_home,
                "raw_response": "PRIVATE-RAW-RESPONSE-TOKEN",
            }
        ]

    monkeypatch.setattr(api, "server_users", server_users, raising=False)
    page.goto(base + f"/users/{user_id}/watchstate")
    page.locator('button[value="choose_plex"]').click()
    page.get_by_label("Plex account", exact=True).select_option("42")
    page.get_by_role(
        "button", name="Confirm Plex account and create match", exact=True
    ).click()
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "queued"
    )
    page.evaluate("window.watchstateDocumentMarker = true")
    watchstate.process_pending(app)
    expect(page.get_by_test_id("watchstate-pair")).to_have_attribute(
        "data-state", "error", timeout=10_000
    )
    expect(page.get_by_text("No sync was started.", exact=True)).to_be_visible()
    if protected_home:
        expect(
            page.get_by_text(
                "Configure this exact user's access and PIN in WatchState", exact=False
            )
        ).to_be_visible()
        expect(
            page.get_by_text("Wizarr does not collect the PIN.", exact=False)
        ).to_be_visible()
    else:
        expect(
            page.get_by_text(
                "Check this user's server sharing and configure their access in WatchState",
                exact=False,
            )
        ).to_be_visible()
    expect(
        page.get_by_text(
            "For the full warning, open WatchState’s Console command history.",
            exact=False,
        )
    ).to_have_count(0)
    expect(
        page.get_by_text(
            "Confirm the Plex account below, then create the match.", exact=False
        )
    ).to_have_count(0)
    assert "PRIVATE-RAW-RESPONSE-TOKEN" not in page.content()
    assert "PRIVATE-CANDIDATE-TOKEN" not in page.content()
    assert "PRIVATE-PLEX-TOKEN" not in page.content()
    assert page.evaluate("window.watchstateDocumentMarker === true")
    assert api.writes == api.jobs == api.patch_calls == []
    db.session.expire_all()
    assert not db.session.get(WatchStateLink, link_id).command_token
    page.set_viewport_size({"width": 1440, "height": 1100})
    capture(
        page, f"plex-access-{'protected' if protected_home else 'sharing'}-desktop.png"
    )
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(
        page, f"plex-access-{'protected' if protected_home else 'sharing'}-mobile.png"
    )
    page.locator('button[value="choose_plex"]').click()
    expect(page.get_by_label("Plex account", exact=True)).to_be_visible()


@pytest.mark.parametrize(
    "scenario", ["zero", "legacy", "incomplete", "partial_failure", "partial_zero"]
)
def test_export_count_states_are_explicit_and_never_invent_success(
    watchstate_page, scenario
):
    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id, "matched")
    is_review = scenario in {"incomplete", "partial_failure", "partial_zero"}
    export = {
        "status": "review" if is_review else "completed",
        "finished_at": "2026-12-09T22:00:02+00:00",
        "exit_code": 0,
        "reason": None,
    }
    if scenario == "zero":
        export.update(
            export_count_status="confirmed",
            export_counts={
                "watched_updates": 0,
                "resume_updates": 0,
                "failed_updates": 0,
            },
        )
    elif scenario == "incomplete":
        export.update(
            export_count_status="unavailable",
            export_count_reason="A complete export summary was not recorded.",
        )
    elif scenario == "partial_zero":
        export.update(
            export_count_status="partial",
            export_counts={
                "watched_updates": 0,
                "resume_updates": 0,
                "failed_updates": 0,
            },
            export_count_reason="The export log contains an unsupported record.",
        )
    elif scenario == "partial_failure":
        export.update(
            export_count_status="partial",
            export_counts={
                "watched_updates": 2,
                "resume_updates": 1,
                "failed_updates": 3,
            },
            export_count_reason="WatchState reported failed export update requests.",
        )
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="jane",
        plex_backend="plex",
        emby_backend="emby",
        state="review" if is_review else "ready",
        phase=None,
        action="copy",
        message=(
            "WatchState export needs review."
            if is_review
            else watchstate.COPY_COMPLETED_MESSAGE
        ),
        result_details={
            "import": {
                "status": "completed",
                "finished_at": "2026-12-09T22:00:00+00:00",
                "exit_code": 0,
                "reason": None,
            },
            "export": export,
        },
    )
    db.session.add(link)
    db.session.commit()
    page.set_viewport_size({"width": 1440, "height": 1100})
    page.goto(base + f"/users/{user_id}/watchstate")
    results = page.get_by_test_id("watchstate-results")
    if scenario == "zero":
        expect(results).to_contain_text("Watched-state updates confirmed in Emby: 0")
        expect(results).to_contain_text("Resume-position updates confirmed in Emby: 0")
        expect(results).to_contain_text("Failed update requests reported: 0")
        expect(results).not_to_contain_text("Export counts unavailable")
        expect(page.get_by_text("Sync completed", exact=True)).to_be_visible()
    elif scenario in {"legacy", "incomplete"}:
        expect(results).to_contain_text("Export counts unavailable for this run.")
        expect(results).not_to_contain_text(
            "Watched-state updates confirmed in Emby: 0"
        )
        expect(results).not_to_contain_text(
            "Resume-position updates confirmed in Emby: 0"
        )
        if scenario == "incomplete":
            expect(results).to_contain_text(
                "A complete export summary was not recorded."
            )
    elif scenario == "partial_zero":
        expect(results).to_contain_text("Watched-state updates confirmed in Emby: 0")
        expect(results).to_contain_text(
            "The export needs review. Counts cover only reported operations."
        )
        expect(results).not_to_contain_text("Some updates were confirmed")
    else:
        expect(results).to_contain_text("Watched-state updates confirmed in Emby: 2")
        expect(results).to_contain_text("Resume-position updates confirmed in Emby: 1")
        expect(results).to_contain_text("Failed update requests reported: 3")
        expect(results).to_contain_text(
            "The export needs review. Counts cover only reported operations."
        )
    if is_review:
        expect(page.get_by_text("Needs attention", exact=True)).to_be_visible()
        expect(page.get_by_text("Sync completed", exact=True)).to_have_count(0)
    expect(
        page.get_by_text(
            "WatchState does not report an exported-item total", exact=False
        )
    ).to_have_count(0)
    capture(page, f"export-{scenario}-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, f"export-{scenario}-mobile.png")


def test_saved_export_counts_refresh_without_starting_another_sync(
    watchstate_page, monkeypatch
):
    from tests.test_watchstate import FakeWatchState
    from tests.test_watchstate_output import (
        PUSH_TEMPLATE,
        WATCHED_TEMPLATE,
        callback_fields,
        callback_record,
        export_jsonl,
    )

    page, base, user_id, emby_id = watchstate_page
    configure(page, base)
    cached_discovery(user_id, "matched")
    api = FakeWatchState()
    token = "a" * 64
    command = "state:export --user family --select-backend emby_target --force-full -v --jsonl"
    link = WatchStateLink(
        plex_user_id=user_id,
        emby_user_id=emby_id,
        identity="family",
        plex_backend="plex_source",
        emby_backend="emby_target",
        instance_url=watchstate.config()["url"],
        state="ready",
        action="copy",
        phase=None,
        command=command,
        command_token=token,
        message=watchstate.COPY_COMPLETED_MESSAGE,
        result_details={
            "import": {
                "status": "completed",
                "exit_code": 0,
                "finished_at": "2026-12-09T22:00:00Z",
            },
            "export": {
                "status": "completed",
                "finished_at": "2026-12-09T22:00:02Z",
                "exit_code": 0,
                "export_count_status": "unavailable",
            },
        },
    )
    db.session.add(link)
    db.session.commit()
    api.jobs = [
        {
            "token": token,
            "command": command,
            "status": "completed",
            "exit_code": 0,
            "outcome": "success",
        }
    ]
    records = []
    for number in range(2):
        fields = callback_fields(f"movie-{number}")
        records.extend(
            [
                callback_record(WATCHED_TEMPLATE, fields),
                callback_record(PUSH_TEMPLATE, {**fields, "response.status_code": 200}),
            ]
        )
    api.outputs[token] = export_jsonl(records, no_changes=False)
    monkeypatch.setattr(watchstate, "client", lambda: api)
    page.goto(base + f"/users/{user_id}/watchstate")
    expect(page.get_by_test_id("export-counts")).to_contain_text(
        "Export counts unavailable"
    )
    page.get_by_role("button", name="Refresh export result", exact=True).click()
    expect(page.get_by_test_id("export-counts")).to_contain_text(
        "Watched-state updates confirmed in Emby: 2"
    )
    assert len(api.jobs) == 1 and api.writes == api.patch_calls == []
    assert token not in page.content()
    assert "Synthetic Film" not in page.content()
    db.session.expire_all()
    assert db.session.get(WatchStateLink, link.id).command_token == token
    page.set_viewport_size({"width": 1440, "height": 1100})
    capture(page, "saved-export-refreshed-desktop.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    capture(page, "saved-export-refreshed-mobile.png")
    api.jobs = []
    page.get_by_role("button", name="Refresh export result", exact=True).click()
    expect(page.get_by_role("alert")).to_contain_text(
        "Saved export history is no longer available"
    )
    expect(page.get_by_test_id("export-counts")).to_contain_text(
        "Watched-state updates confirmed in Emby: 2"
    )
    assert api.writes == api.jobs == api.patch_calls == []
