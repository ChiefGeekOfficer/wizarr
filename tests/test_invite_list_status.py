"""Status/search are applied before pagination, using redemption semantics."""

import re
from datetime import UTC, datetime, timedelta
from html import unescape

import pytest

from app.models import (
    EmbyConnectOnboarding,
    Invitation,
    MediaServer,
    User,
    invitation_servers,
)


def table(client, **values):
    response = client.post("/invite/table", data=values)
    assert response.status_code == 200
    return response.data.decode()


def codes(html):
    return {
        unescape(code.strip())
        for code in re.findall(r"<h2[^>]*>(.*?)</h2>", html, re.S)
    }


def count(html, status):
    return re.search(
        r'id="invite_status_' + status + r'".*?<span[^>]*>([0-9]+)</span>', html, re.S
    ).group(1)


@pytest.fixture
def records(session):
    server = MediaServer(
        name="Emby Family",
        server_type="emby",
        url="http://unused.invalid",
        api_key="test",
    )
    other = MediaServer(
        name="Other", server_type="plex", url="http://unused.invalid", api_key="test"
    )
    past = datetime.now(UTC) - timedelta(days=1)
    invites = [
        Invitation(code="READY", servers=[server]),
        Invitation(code="REUSABLE", used=True, unlimited=True, servers=[server]),
        Invitation(code="USED", used=True, unlimited=None, server=server),
        Invitation(code="EXPIRED", expires=past, servers=[server]),
        Invitation(code="USEDOLD", used=True, expires=past, servers=[server]),
        Invitation(
            code="REUSEOLD", used=True, unlimited=True, expires=past, servers=[server]
        ),
        Invitation(code="PARTIAL", servers=[server, other]),
    ]
    session.add_all(invites)
    session.flush()
    session.execute(
        invitation_servers.update()
        .where(
            invitation_servers.c.invite_id == invites[-1].id,
            invitation_servers.c.server_id == server.id,
        )
        .values(used=True)
    )
    session.commit()
    return server, invites


def test_default_status_counts_and_redemption_rules(admin_client, records):
    html = table(admin_client)
    assert codes(html) == {"READY", "REUSABLE", "PARTIAL"}
    for status, expected in [("active", 3), ("used", 1), ("expired", 3), ("all", 7)]:
        assert count(html, status) == str(expected)
    assert codes(table(admin_client, status="used")) == {"USED"}
    assert codes(table(admin_client, status="expired")) == {
        "EXPIRED",
        "USEDOLD",
        "REUSEOLD",
    }
    assert len(codes(table(admin_client, status="all"))) == 7
    assert codes(table(admin_client, status="invalid")) == codes(html)


def test_literal_search_recipients_legacy_and_scoped_counts(
    admin_client, session, records
):
    server, invites = records
    for inv, username, legacy in [
        (invites[0], "Alex_100%", False),
        (invites[2], "Legacy Alex", True),
    ]:
        user = User(username=username, token="test", code=inv.code, server=server)
        session.add(user)
        if legacy:
            inv.used_by = user
        else:
            inv.users.append(user)
    session.commit()
    assert codes(table(admin_client, q="alex", status="all")) == {"READY", "USED"}
    html = table(admin_client, q="alex", status="used", server=str(server.id))
    assert codes(html) == {"USED"}
    assert count(html, "all") == "2"
    assert codes(table(admin_client, q="%", status="all")) == {"READY"}
    assert codes(table(admin_client, q="_", status="all")) == {"READY"}
    assert codes(table(admin_client, q="reus", status="active")) == {"REUSABLE"}
    assert not codes(table(admin_client, q="alex", status="all", server="99999"))


@pytest.mark.parametrize("terminal", ["complete", "local_complete"])
def test_pending_journal_search_and_terminal_states(
    admin_client, session, records, terminal
):
    server, invites = records
    for inv, state in zip(invites[:3], ["pending", "support", terminal], strict=True):
        session.add(
            EmbyConnectOnboarding(
                invitation_id=inv.id,
                server_id=server.id,
                slot="single",
                owner_hash="not-a-secret",
                username="Setup-" + inv.code,
                email="private@example.invalid",
                connect_email="private@example.invalid",
                state=state,
            )
        )
    session.commit()
    html = table(admin_client, status="all", q="setup")
    assert codes(html) == {"READY", "REUSABLE", "USED"}
    assert "Awaiting Connect verification" in html
    assert "Administrator review" in html
    used = re.search(
        r'data-invite-id="' + str(invites[2].id) + r'">(.*?)</article>', html, re.S
    ).group(1)
    assert "Awaiting Connect verification" not in used
    assert ("Connect verified" if terminal == "complete" else "Local only") in used
    assert "private@example.invalid" not in str(html)
    # Rendering must not overwrite persisted legacy usage or shared server data.
    session.expire_all()
    assert session.get(Invitation, invites[2].id).used is True


def test_filtered_pagination_and_delete_clamp(
    admin_client, monkeypatch, session, records
):
    monkeypatch.setattr("app.blueprints.admin.routes.INVITES_PAGE_SIZE", 2)
    server, invites = records
    html = table(admin_client, status="expired", page=2, server=server.id)
    assert codes(html) == {"EXPIRED"}
    response = admin_client.post(
        f"/invite/table?delete_id={invites[3].id}",
        data={"status": "expired", "page": 2, "server": server.id, "q": "OLD"},
    )
    html = response.data.decode()
    assert re.search(r'id="invite_page"[^>]*value="1"', html)
    assert re.search(r'id="invite_status"[^>]*value="expired"', html)
    assert codes(html) == {"USEDOLD", "REUSEOLD"}
    assert count(html, "all") == "2"
