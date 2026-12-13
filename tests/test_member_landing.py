"""Public and administrative entry points remain independent."""

from urllib.parse import urlsplit


def test_first_visit(client):
    assert urlsplit(client.get("/").location).path.rstrip("/") == "/setup"


def test_member_landing(client, admin_user):
    assert client.get("/").location == "/account"
    landing = client.get("/account")
    assert landing.status_code == 200
    assert b'href="/admin"' in landing.data
    assert b'href="/join"' in landing.data
    assert client.get("/join").status_code == 200
    assert urlsplit(client.get("/admin").location).path == "/admin/login"
    for url in ("/login", "/admin/login"):
        assert b"administrator login" in client.get(url).data


def test_member_landing_with_admin_session(admin_client):
    assert admin_client.get("/").location == "/account"
    assert admin_client.get("/admin").status_code == 200
