"""Invite an existing user elsewhere through the UI; external services are fake."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from app.extensions import db
from app.models import Invitation, Library, MediaServer, User
from app.services import invitation_email as mail
from app.services.user_details import AccountInfo
from tests.e2e.test_invitation_email_e2e import configure_mail
from tests.e2e.test_invite_delete_e2e import invite_admin  # noqa: F401
from tests.test_invitation_email import FakeSMTP


@pytest.fixture(autouse=True)
def no_external_services(monkeypatch):
    monkeypatch.setattr("app.services.media.service.get_all_server_health", dict)
    monkeypatch.setattr(
        "app.services.media.service.sync_users", lambda *args, **kwargs: False
    )
    monkeypatch.setattr("app.blueprints.admin.routes.get_now_playing_all_servers", list)
    monkeypatch.setattr(
        "app.blueprints.admin.routes.scan_libraries_for_server",
        lambda _server: ({}, False),
    )
    monkeypatch.setattr(
        "app.services.user_details.UserDetailsService._get_account_info",
        lambda _self, user: AccountInfo(
            server_type=user.server.server_type,
            server_name=user.server.name,
            username=user.username,
            libraries=["Family Movies"],
            is_admin=False,
            allow_downloads=False,
            allow_live_tv=False,
            allow_camera_upload=False,
            expires=user.expires,
        ),
    )
    FakeSMTP.messages = []
    FakeSMTP.connections = []
    FakeSMTP.failure = None
    FakeSMTP.nested = None
    monkeypatch.setattr(mail.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(mail.smtplib, "SMTP_SSL", FakeSMTP)


@pytest.fixture
def existing_user(invite_admin):  # noqa: F811
    jellyfin = MediaServer.query.filter_by(name="EMPTY").one()
    jellyfin.name = "Family Jellyfin"
    db.session.add(
        Library(name="Family Shows", external_id="shows", server=jellyfin, enabled=True)
    )
    plex = MediaServer(
        name="Family Plex",
        server_type="plex",
        url="http://unused.invalid",
        api_key="test",
    )
    emby = MediaServer(
        name="Family Emby",
        server_type="emby",
        url="http://unused.invalid",
        api_key="test",
    )
    user = User(
        username="Aunt Jane",
        email="jane@example.com",
        token="PRIVATE-PLEX-TOKEN",
        code="existing",
        server=plex,
        notes="PRIVATE-SOURCE-NOTE",
        allow_downloads=True,
    )
    movie = Library(
        name="Family Movies", external_id="movies", server=emby, enabled=True
    )
    tv = Library(name="Family TV", external_id="tv", server=emby, enabled=True)
    db.session.add_all([plex, emby, user, movie, tv])
    db.session.commit()
    return invite_admin, user.id, plex.id, emby.id, movie.id, tv.id


def capture(page, filename):
    if output := os.environ.get("WIZARR_USER_INVITE_SCREENSHOTS"):
        Path(output).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(output) / filename), animations="disabled")


def open_source_invite(page, user_id):
    page.get_by_role("button", name="Users", exact=True).click()
    card = page.locator(f'.user-card[data-user-id="{user_id}"]')
    expect(card).to_be_visible()
    card.get_by_title("Invite to another server", exact=True).click()
    expect(page.locator("#invite-dialog")).to_be_visible()


def choose_server(page, server_id):
    page.locator(f'label[for="srv{server_id}"]').click()
    expect(page.locator(f"#srv{server_id}")).to_be_checked()


def assert_source_unchanged(user_id, source_server):
    db.session.expire_all()
    user = db.session.get(User, user_id)
    assert user.username == "Aunt Jane"
    assert user.email == "jane@example.com"
    assert user.server_id == source_server
    assert user.token == "PRIVATE-PLEX-TOKEN"
    assert user.code == "existing"
    assert user.notes == "PRIVATE-SOURCE-NOTE"
    assert user.allow_downloads
    assert User.query.count() == 1


def test_existing_user_invite_email_and_duplicate_history(existing_user):
    page, user_id, plex_id, emby_id, movie_id, tv_id = existing_user
    page.set_viewport_size({"width": 1440, "height": 1100})
    configure_mail(page)
    open_source_invite(page, user_id)
    expect(page.locator("#recipient_name")).to_have_value("Aunt Jane")
    expect(page.locator("#recipient_email")).to_have_value("jane@example.com")
    expect(page.locator(f"#srv{plex_id}")).to_have_count(0)
    expect(page.locator('input[name="unlimited"]')).to_have_count(0)
    assert "PRIVATE-PLEX-TOKEN" not in page.locator("#invite-dialog").inner_text()
    assert "PRIVATE-SOURCE-NOTE" not in page.locator("#invite-dialog").inner_text()
    capture(page, "existing-user-invite-desktop.png")

    choose_server(page, emby_id)
    page.locator(f"#libBtn{emby_id}").click()
    expect(page.locator(f'input[name="libraries"][value="{movie_id}"]')).to_be_visible()
    page.locator(f'input[name="libraries"][value="{tv_id}"]').uncheck()
    page.locator("#emby_account_mode").scroll_into_view_if_needed()
    capture(page, "existing-user-destination-permissions.png")
    page.locator("#recipient_email").fill("corrected@example.com")
    page.locator("#code").fill("ADDJANE26")
    page.get_by_label("Email this invitation when created", exact=True).check()
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_have_value(
        "https://invite.example.com/wizarr/j/ADDJANE26"
    )
    assert_source_unchanged(user_id, plex_id)
    invite = Invitation.query.one()
    assert invite.source_user_id == user_id
    assert [server.id for server in invite.servers] == [emby_id]
    assert [lib.id for lib in invite.libraries] == [movie_id]
    assert len(FakeSMTP.messages) == 1
    assert FakeSMTP.messages[0][1]["to_addrs"] == ["corrected@example.com"]
    page.locator("#inviteModalContent").get_by_role(
        "button", name="Close", exact=True
    ).click()

    # A fresh action/token must reuse the pending invitation, without another email.
    open_source_invite(page, user_id)
    choose_server(page, emby_id)
    page.get_by_label("Email this invitation when created", exact=True).check()
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_have_value(
        "https://invite.example.com/wizarr/j/ADDJANE26"
    )
    assert Invitation.query.count() == 1
    assert len(FakeSMTP.messages) == 1
    page.locator("#inviteModalContent").get_by_role(
        "button", name="Close", exact=True
    ).click()

    card = page.locator(f'.user-card[data-user-id="{user_id}"]')
    card.get_by_title("View details", exact=True).click()
    expect(
        page.locator("#modal-user").get_by_text("ADDJANE26", exact=True)
    ).to_be_visible()
    expect(
        page.locator("#modal-user").get_by_text("— Pending", exact=True)
    ).to_be_visible()
    capture(page, "existing-user-invitation-history.png")
    page.locator("#modal-user").get_by_role(
        "button", name="Invite to another server", exact=True
    ).click()
    expect(page.locator("#modal")).to_be_hidden()
    expect(page.locator("#invite-dialog")).to_be_visible()
    expect(page.locator("#recipient_email")).to_have_value("jane@example.com")


def test_existing_user_invite_phone_can_submit_without_email(existing_user):
    page, user_id, plex_id, emby_id, _movie_id, _tv_id = existing_user
    page.set_viewport_size({"width": 390, "height": 844})
    open_source_invite(page, user_id)
    capture(page, "existing-user-invite-mobile.png")
    expect(page.locator("#recipient_email")).to_have_value("jane@example.com")
    page.locator("#recipient_email").fill("")
    choose_server(page, emby_id)
    page.locator("#code").fill("PHONE2026")
    submit = page.get_by_role("button", name="Create Invitation", exact=True)
    expect(submit).to_be_visible()
    box = submit.bounding_box()
    assert box and box["y"] >= 0 and box["y"] + box["height"] <= 844
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    submit.click()
    expect(page.locator("#link")).to_have_value(
        page.url.split("/admin")[0] + "/j/PHONE2026"
    )
    assert not FakeSMTP.messages
    assert_source_unchanged(user_id, plex_id)
    assert Invitation.query.one().recipient_email is None


def test_switch_destination_after_validation_preserves_draft_and_permissions(
    existing_user,
):
    page, user_id, plex_id, emby_id, _movie_id, _tv_id = existing_user
    jellyfin = MediaServer.query.filter_by(name="Family Jellyfin").one()
    jellyfin_id = jellyfin.id
    db.session.add(
        Invitation(code="DUPLICATE", servers=[db.session.get(MediaServer, emby_id)])
    )
    db.session.commit()
    open_source_invite(page, user_id)
    choose_server(page, emby_id)
    page.locator("#recipient_email").fill("corrected@example.com")
    page.locator("#private_note").fill("Keep this draft while changing the destination")
    page.locator("#code").fill("DUPLICATE")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#invite-form-errors")).to_contain_text(
        "Invalid or duplicate code"
    )
    expect(page.locator("#recipient_email")).to_have_value("corrected@example.com")
    expect(page.locator("#private_note")).to_have_value(
        "Keep this draft while changing the destination"
    )
    choose_server(page, jellyfin_id)
    expect(page.locator(f"#allow_downloads_{jellyfin_id}")).to_be_enabled()
    page.locator(f"#allow_downloads_{jellyfin_id}").locator("..").click()
    expect(page.locator(f"#allow_downloads_{jellyfin_id}")).to_be_checked()
    page.locator("#code").fill("SWITCH2026")
    page.get_by_role("button", name="Create Invitation", exact=True).click()
    expect(page.locator("#link")).to_have_value(
        page.url.split("/admin")[0] + "/j/SWITCH2026"
    )
    db.session.expire_all()
    invitation = Invitation.query.filter_by(code="SWITCH2026").one()
    assert [server.id for server in invitation.servers] == [jellyfin_id]
    assert invitation.allow_downloads
    assert invitation.private_note == "Keep this draft while changing the destination"
    assert_source_unchanged(user_id, plex_id)
    assert not FakeSMTP.messages
