"""Member guides share reviewed content with the wizard, never invitation state."""

from types import SimpleNamespace

import pytest

from app.blueprints.wizard.routes import _steps
from app.models import WizardStep
from app.services.hub_guides import guides_for
from app.services.wizard_export_import import WizardExportImportService


@pytest.fixture
def member():
    return SimpleNamespace(
        server=SimpleNamespace(
            server_type="plex",
            name="Family",
            url="http://private.lan",
            api_key="do-not-show",
        )
    )


def test_visibility_admin_form_and_steps(session, admin_client, member):
    form = {
        "server_type": "plex",
        "category": "post_invite",
        "markdown": "# Get the app",
        "title": "Install",
        "visibility": "both",
    }
    assert admin_client.post("/settings/wizard/create", data=form).status_code == 302
    step = WizardStep.query.one()
    edit = f"/settings/wizard/{step.id}/edit"
    for headers in ({}, {"HX-Request": "true"}):
        assert "Onboarding and portal" in admin_client.get(edit, headers=headers).text
    assert len(_steps("plex", {})) == 1
    assert guides_for(member, None)[0][0] == "Install"
    assert (
        admin_client.post(edit, data={**form, "visibility": "portal"}).status_code
        == 302
    )
    assert guides_for(member, None)
    assert not _steps("plex", {})  # never fall back to shipped wizard files
    assert (
        admin_client.post(edit, data={**form, "visibility": "onboarding"}).status_code
        == 302
    )
    assert _steps("plex", {})
    assert not guides_for(member, None)


def test_guides_are_read_only_and_platform_scoped(app, session, member, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Live widgets should never run")

    monkeypatch.setattr("app.services.wizard_widgets.get_media_client", forbidden)
    session.add_all(
        [
            WizardStep(
                server_type="emby",
                position=0,
                visibility="both",
                markdown="Other server",
            ),
            WizardStep(server_type="plex", position=0, markdown="Private step"),
            WizardStep(
                server_type="plex",
                position=1,
                visibility="both",
                title="{{ _('My guide') }}",
                markdown="""
## {{ server_name }}

{% if external_url %}
{{ widget:button url="external_url" text="Watch now" }}
{% endif %}

{{ widget:recently_added_media limit=6 }}

[Get the app](https://plex.tv/downloads){target=_blank rel=noopener}

{{ widget:button url="/account" text="My account" }}

{{ settings.password }} {{ invite_code }} {{ api_key }}

<script>unwanted</script>
<form><button>Accept invite</button></form>
<img src="never" onerror="never">
<a href="javascript:never">Bad</a>
<a href="https://media.example.org/j/never">Invitation</a>
<a href="https://internal.lan">Internal</a>
<a href="https://plex.tv/?token=never">Secret</a>
<a href="https://plex.tv/" onclick="never">Open</a>
""",
            ),
            WizardStep(
                server_type="plex",
                position=2,
                visibility="portal",
                markdown="{% if broken",
            ),
            WizardStep(
                server_type="plex",
                position=3,
                visibility="portal",
                markdown="More help",
                title="Help",
            ),
        ]
    )
    session.commit()
    with app.test_request_context():
        guides = guides_for(member, "https://public.example.org")
        assert [title for title, _ in guides] == ["My guide", "Help"]
        html = guides[0][1]
        for allowed in (
            "Family",
            "https://public.example.org",
            "https://plex.tv/downloads",
            "/account",
            "noopener noreferrer",
        ):
            assert allowed in html
        for denied in (
            "unwanted",
            "never",
            ".lan",
            "do-not-show",
            "widget:",
            "<form",
            "<script",
            "<img",
            "onclick",
            "Accept invite",
        ):
            assert denied not in html
        assert "Watch now" not in guides_for(member, None)[0][1]


def test_visibility_json_roundtrip(session, member):
    service = WizardExportImportService(session)
    data = {
        "steps": [
            {
                "server_type": "plex",
                "category": "pre_invite",
                "position": 0,
                "markdown": "Rules",
            },
            {
                "server_type": "plex",
                "category": "post_invite",
                "position": 0,
                "markdown": "Setup",
                "visibility": "both",
            },
            {
                "server_type": "plex",
                "category": "post_invite",
                "position": 1,
                "markdown": "Help",
                "visibility": "portal",
            },
        ]
    }
    assert service.import_data(data).success
    export = service.export_steps_by_server_type("plex").to_dict()
    assert {step["markdown"]: step["visibility"] for step in export["steps"]} == {
        "Rules": "onboarding",
        "Setup": "both",
        "Help": "portal",
    }
    session.query(WizardStep).delete()
    session.commit()
    assert service.import_data(export, replace_existing=True).success
    assert len(guides_for(member, None)) == 2
    assert [s.content for s in _steps("plex", {})] == ["Setup"]
    data["steps"][2]["visibility"] = "invalid"
    assert not service.import_data(data).success
