"""Optional update metadata must never break the administrator dashboard."""

import json

import pytest

from app.models import AdminAccount, Settings
from app.services.update_check import check_update_available, get_sponsors


def cache_manifest(session, value):
    session.add(Settings(key="cached_manifest", value=json.dumps(value)))
    session.commit()


@pytest.mark.parametrize(
    ("current", "latest", "expected"),
    [
        ("2026.11.0", "2026.12.0", True),
        ("2026.12.0", "2026.12.0", False),
        ("2026.12.0", "2026.11.0", False),
        ("v2026.11.0", "v2026.12.0", True),
        ("dev", "2026.12.0", False),
        ("emby-connect-d4c3d00662ad40e8431d156f662db9c2db112393", "2026.12.0", False),
        ("", "2026.12.0", False),
        ("2026.12.0", "invalid-release", False),
        ("2026.12.0", {"version": "2026.12.0"}, False),
        ("2026.12.0", None, False),
    ],
)
def test_update_comparison_fails_closed_for_unversioned_builds_and_bad_metadata(
    session, current, latest, expected
):
    cache_manifest(session, {"latest_version": latest})
    assert check_update_available(current) is expected


@pytest.mark.parametrize("manifest", [[], ["2026.12.0"], None, "2026.12.0"])
def test_non_object_manifest_is_ignored(session, manifest):
    cache_manifest(session, manifest)
    assert not check_update_available("2026.12.0")
    assert get_sponsors() == []


def test_first_admin_signup_reaches_dashboard_with_custom_image_version(
    client, session, monkeypatch
):
    monkeypatch.setenv(
        "APP_VERSION", "emby-connect-d4c3d00662ad40e8431d156f662db9c2db112393"
    )
    cache_manifest(session, {"latest_version": "2026.12.0", "sponsors": []})
    response = client.post(
        "/setup/",
        data={
            "username": "firstadmin",
            "password": "FirstAdmin123!",
            "confirm": "FirstAdmin123!",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert response.request.path == "/admin"
    assert AdminAccount.query.count() == 1
    assert client.get("/admin").status_code == 200
