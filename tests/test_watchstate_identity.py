"""Exact-account matching and resumable, additive WatchState provisioning."""

import copy
from types import SimpleNamespace

import pytest

from app.services.watchstate_client import WatchStateError
from app.services.watchstate_identity import (
    BackendAccount,
    ensure_pair,
    inspect_pair,
    resolve_accounts,
)


@pytest.fixture
def accounts():
    return (
        BackendAccount(
            "plex", "plex-server-uuid", "42", "http://plex.invalid", "PLEX-CHILD-SECRET"
        ),
        BackendAccount(
            "emby",
            "emby-server-uuid",
            "local-emby-id",
            "http://emby.invalid",
            "EMBY-ADMIN-SECRET",
        ),
    )


class MemoryWatchState:
    """Persistent remote state; injected failures happen after writes persist."""

    def __init__(self, configs=None):
        self.configs = copy.deepcopy(configs or {})
        self.writes = []
        self.fail_after = None

    def identities(self):
        return list(self.configs)

    def identity(self, name):
        if name not in self.configs:
            raise WatchStateError("http_error", "Not found", 404)
        return copy.deepcopy(self.configs[name])

    def create_identity(self, name):
        self.writes.append(("identity", name))
        if name in self.configs:
            raise WatchStateError("http_error", "Conflict", 409)
        self.configs[name] = {}
        if self.fail_after == "identity":
            self.fail_after = None
            raise WatchStateError("connection", "Lost response")

    def add_backend(self, identity, payload):
        name = payload["name"]
        self.writes.append(("backend", identity, name))
        if name in self.configs[identity]:
            raise WatchStateError("http_error", "Conflict", 409)
        self.configs[identity][name] = copy.deepcopy(payload)
        if self.fail_after == payload["type"]:
            self.fail_after = None
            raise WatchStateError("connection", "Lost response")


def test_exact_pair_found_despite_different_backend_names(accounts):
    plex, emby = accounts
    client = MemoryWatchState(
        {"family": {"plex_sam": plex.payload(), "emby_samantha": emby.payload()}}
    )
    match = inspect_pair(client, plex, emby)
    assert (match.status, match.identity, match.plex_backend, match.emby_backend) == (
        "matched",
        "family",
        "plex_sam",
        "emby_samantha",
    )
    assert client.writes == []


def test_existing_pair_is_reused_without_changing_sync_policy(accounts):
    plex, emby = accounts
    source = plex.payload()
    source["import"]["enabled"] = True
    source["export"]["enabled"] = True
    before = {"family": {"source": source, "target": emby.payload()}}
    client = MemoryWatchState(before)
    match = ensure_pair(client, plex, emby, "new_identity")
    assert match.identity == "family"
    assert client.configs == before
    assert client.writes == []


@pytest.mark.parametrize("present", ["plex", "emby"])
def test_partial_identity_is_completed_without_creating_a_second_identity(
    accounts, present
):
    plex, emby = accounts
    existing, missing = (plex, emby) if present == "plex" else (emby, plex)
    client = MemoryWatchState({"family": {"existing": existing.payload()}})
    match = ensure_pair(client, plex, emby, "new_identity")
    assert match.status == "matched"
    assert match.identity == "family"
    assert client.writes == [("backend", "family", missing.backend_name)]
    assert client.configs["family"][missing.backend_name]["import"] == {
        "enabled": False
    }
    assert client.configs["family"][missing.backend_name]["export"] == {
        "enabled": False
    }


def test_new_pair_creates_only_the_selected_accounts_and_disabled_backends(accounts):
    plex, emby = accounts
    client = MemoryWatchState(
        {
            "unrelated": {
                "other": {"type": "plex", "uuid": "another-server", "user": "99"}
            }
        }
    )
    before = copy.deepcopy(client.configs["unrelated"])
    first = ensure_pair(client, plex, emby, "wizarr_42")
    writes = list(client.writes)
    second = ensure_pair(client, plex, emby, "wizarr_42")
    assert first == second
    assert len(writes) == 3
    assert client.writes == writes
    assert client.configs["unrelated"] == before
    for backend in client.configs["wizarr_42"].values():
        assert backend["import"]["enabled"] is False
        assert backend["export"]["enabled"] is False


@pytest.mark.parametrize("fail_after", ["identity", "plex", "emby"])
def test_lost_write_response_is_reconciled_without_duplicate_resources(
    accounts, fail_after
):
    plex, emby = accounts
    client = MemoryWatchState()
    client.fail_after = fail_after
    result = ensure_pair(client, plex, emby, "wizarr_42")
    assert result.status == "matched"
    assert list(client.configs) == ["wizarr_42"]
    assert len(client.writes) == 3
    assert len(client.configs["wizarr_42"]) == 2


@pytest.mark.parametrize(
    "conflict",
    ["different_counterpart", "split", "duplicate_identity", "duplicate_backend"],
)
def test_ambiguous_or_conflicting_pair_is_never_overwritten(accounts, conflict):
    plex, emby = accounts
    if conflict == "different_counterpart":
        other = {**emby.payload(), "user": "someone-else"}
        configs = {"family": {"plex": plex.payload(), "emby": other}}
    elif conflict == "split":
        configs = {
            "first": {"plex": plex.payload()},
            "second": {"emby": emby.payload()},
        }
    elif conflict == "duplicate_identity":
        configs = {
            "first": {"plex": plex.payload()},
            "second": {"plex": plex.payload(), "emby": emby.payload()},
        }
    else:
        configs = {
            "first": {
                "plex": plex.payload(),
                "plex_duplicate": plex.payload(),
                "emby": emby.payload(),
            }
        }
    client = MemoryWatchState(configs)
    assert inspect_pair(client, plex, emby).status == "conflict"
    with pytest.raises(WatchStateError) as caught:
        ensure_pair(client, plex, emby, "wizarr_42")
    assert caught.value.code == "mapping_conflict"
    assert client.configs == configs
    assert client.writes == []


def test_same_username_or_email_without_matching_server_ids_is_not_a_match(accounts):
    plex, emby = accounts
    wrong = {
        **plex.payload(),
        "uuid": "other-server",
        "email": "same@example.com",
        "username": "same",
    }
    client = MemoryWatchState({"family": {"plex": wrong}})
    assert inspect_pair(client, plex, emby).status == "missing"


def test_reserved_identity_with_unrelated_accounts_is_not_adopted(accounts):
    plex, emby = accounts
    client = MemoryWatchState(
        {
            "wizarr_42": {
                "private": {
                    "type": "emby",
                    "uuid": "other-server",
                    "user": "other-user",
                }
            }
        }
    )
    with pytest.raises(WatchStateError) as caught:
        ensure_pair(client, plex, emby, "wizarr_42")
    assert caught.value.code == "mapping_conflict"
    assert client.writes == []


def test_account_representation_never_contains_tokens(accounts):
    assert "PLEX-CHILD-SECRET" not in repr(accounts)
    assert "EMBY-ADMIN-SECRET" not in repr(accounts)


@pytest.fixture
def local_pair(monkeypatch):
    source = SimpleNamespace(
        username="Family",
        email="family@example.com",
        server=SimpleNamespace(
            server_type="plex", url="http://plex.invalid", api_key="PLEX-ADMIN"
        ),
    )
    destination = SimpleNamespace(
        token="exact-emby-id",
        server=SimpleNamespace(
            server_type="emby", url="http://emby.invalid", api_key="EMBY-ADMIN"
        ),
    )
    members = [SimpleNamespace(id=42, username="Family", email="family@example.com")]
    monkeypatch.setattr(
        "app.services.watchstate_identity._plex_members", lambda _source: members
    )
    return source, destination, members


class DiscoveryClient:
    def __init__(self):
        self.saved = {}
        self.calls = []
        self.plex = [
            {"id": "99", "uuid": "other-uuid", "token": "OTHER-PERSON-TOKEN"},
            {"id": "42", "uuid": "correct-uuid", "token": "CORRECT-PERSON-TOKEN"},
        ]
        self.emby = [{"id": "exact-emby-id"}]

    def server_uuid(self, server_type, *_args):
        return server_type + "-uuid"

    def server_users(self, server_type, *_args, **_kwargs):
        self.calls.append(server_type)
        return self.plex if server_type == "plex" else self.emby

    def identities(self):
        return list(self.saved)

    def identity(self, name):
        return copy.deepcopy(self.saved[name])


def test_plex_discovery_joins_exact_remote_id_even_when_other_tokens_are_returned(
    local_pair,
):
    source, destination, _members = local_pair
    plex, emby = resolve_accounts(source, destination, DiscoveryClient())
    assert plex.user_id == "42"
    assert plex.token == "CORRECT-PERSON-TOKEN"
    assert plex.options["plex_user_uuid"] == "correct-uuid"
    assert emby.user_id == "exact-emby-id"


@pytest.mark.parametrize(
    "problem",
    ["email_only", "duplicate", "wrong_emby_id", "no_token", "duplicate_remote_id"],
)
def test_discovery_requires_unique_authoritative_accounts(local_pair, problem):
    source, destination, members = local_pair
    client = DiscoveryClient()
    if problem == "email_only":
        members[0].username = "DifferentPerson"
    elif problem == "duplicate":
        members.append(
            SimpleNamespace(id=99, username="Family", email="family@example.com")
        )
    elif problem == "wrong_emby_id":
        client.emby = [{"id": "other-emby-id"}]
    elif problem == "no_token":
        client.plex[1]["token"] = ""
    else:
        client.plex.append(dict(client.plex[1]))
    with pytest.raises(WatchStateError):
        resolve_accounts(source, destination, client)


def test_existing_exact_plex_access_is_reused_without_regenerating_protected_home_token(
    local_pair,
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    saved = {
        "type": "plex",
        "uuid": "plex-uuid",
        "user": "42",
        "url": source.server.url,
        "token": "EXISTING-PROTECTED-USER-TOKEN",
        "options": {"plex_user_uuid": "home-user-uuid", "plex_pin": "1234"},
    }
    client.saved = {"existing": {"plex_home": saved}}
    client.plex = []
    plex, _emby = resolve_accounts(source, destination, client)
    assert plex.token == "EXISTING-PROTECTED-USER-TOKEN"
    assert "plex" not in client.calls
    assert client.saved == {"existing": {"plex_home": saved}}


def test_duplicate_existing_plex_access_is_not_arbitrarily_chosen(local_pair):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    saved = {
        "type": "plex",
        "uuid": "plex-uuid",
        "user": "42",
        "token": "TOKEN",
        "options": {"plex_user_uuid": "user-uuid"},
    }
    client.saved = {"one": {"plex": saved}, "two": {"plex": saved}}
    with pytest.raises(WatchStateError):
        resolve_accounts(source, destination, client)
    assert "plex" not in client.calls


def test_plex_title_with_same_email_resolves_when_login_name_differs(local_pair):
    source, destination, members = local_pair
    source.username = "  Family Display  "
    source.email = "FAMILY@EXAMPLE.COM"
    members[0].title = "family display"
    members[0].username = "actual_login"
    plex, _ = resolve_accounts(source, destination, DiscoveryClient())
    assert plex.user_id == "42"


@pytest.mark.parametrize(
    "problem", ["no_email", "wrong_email", "duplicate", "email_only"]
)
def test_title_match_still_requires_unique_nonempty_same_plex_email(
    local_pair, problem
):
    source, destination, members = local_pair
    source.username = "Display"
    members[0].title = "Display"
    members[0].username = "login"
    if problem == "no_email":
        source.email = members[0].email = ""
    elif problem == "wrong_email":
        members[0].email = "other@example.com"
    elif problem == "email_only":
        members[0].title = "Other"
    else:
        members.append(
            SimpleNamespace(
                id=99, username="another", title="Display", email=source.email
            )
        )
    with pytest.raises(WatchStateError) as exc:
        resolve_accounts(source, destination, DiscoveryClient())
    assert exc.value.code == "choose_plex_user"


def test_explicit_plex_id_is_validated_uniquely_in_authoritative_list(local_pair):
    source, destination, members = local_pair
    source.username = "Changed locally"
    source.email = ""
    plex, _ = resolve_accounts(
        source, destination, DiscoveryClient(), plex_user_id="42"
    )
    assert plex.user_id == "42"
    for bad_id in ("999", "not-numeric", True):
        with pytest.raises(WatchStateError):
            resolve_accounts(
                source, destination, DiscoveryClient(), plex_user_id=bad_id
            )
    members.append(SimpleNamespace(id=42, username="other", email="other@example.com"))
    with pytest.raises(WatchStateError):
        resolve_accounts(source, destination, DiscoveryClient(), plex_user_id="42")


def test_plex_candidate_title_is_redacted_with_other_public_choice_fields(local_pair):
    from app.services.watchstate_identity import list_plex_candidates

    source, _destination, members = local_pair
    members[0].title = "Display Name"
    members[0].token = "PRIVATE-TOKEN"
    assert list_plex_candidates(source) == [
        {
            "id": "42",
            "name": "Family",
            "email": "family@example.com",
            "title": "Display Name",
        }
    ]


@pytest.mark.parametrize("kind,guest", [("H", False), ("H", True), ("E", True)])
@pytest.mark.parametrize("uuid", [None, ""])
def test_realistic_plex_access_accepts_missing_user_uuid_and_preserves_options(
    local_pair, kind, guest, uuid
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    client.plex = [
        {
            "id": 42,
            "type": kind,
            "name": "Family",
            "uuid": uuid,
            "guest": guest,
            "protected": False,
            "token": "EXACT-USER-TOKEN",
            "token_error": "PRIVATE-RESPONSE-MUST-NOT-LEAK",
        }
    ]
    plex, _ = resolve_accounts(source, destination, client)
    assert plex.user_id == "42"
    assert plex.token == "EXACT-USER-TOKEN"
    assert plex.options["plex_user_uuid"] == ""
    assert plex.options["plex_user_name"] == "Family"
    assert plex.options["ADMIN_TOKEN"] == "PLEX-ADMIN"
    assert plex.options.get("plex_external_user", False) is guest
    assert "PRIVATE-RESPONSE" not in str(plex.options)
    assert "EXACT-USER-TOKEN" not in repr(plex)


@pytest.mark.parametrize(
    "options",
    [
        None,
        {},
        {"plex_user_uuid": "", "PLEX_USER_PIN": "1234", "plex_external_user": True},
    ],
)
def test_existing_exact_plex_token_is_reused_without_optional_uuid(local_pair, options):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    saved = {"type": "plex", "uuid": "plex-uuid", "user": "42", "token": "SAVED-SECRET"}
    if options is not None:
        saved["options"] = options
    client.saved = {"family": {"plex": saved}}
    client.plex = []
    plex, _ = resolve_accounts(source, destination, client)
    assert plex.token == "SAVED-SECRET"
    assert plex.options == (options or {})
    assert "plex" not in client.calls
    assert "SAVED-SECRET" not in repr(plex)


@pytest.mark.parametrize(
    "rows,code,action",
    [
        ([], "plex_user_missing", "Refresh"),
        (
            [{"id": 42, "token": "SECRET"}, {"id": "42", "token": "OTHER-SECRET"}],
            "plex_user_ambiguous",
            "duplicate",
        ),
        (
            [{"id": 42, "type": "H", "protected": True, "token": None}],
            "plex_home_pin_required",
            "PIN",
        ),
        (
            [{"id": 42, "type": "H", "pinRequired": True, "token": ""}],
            "plex_home_pin_required",
            "PIN",
        ),
        (
            [{"id": 42, "type": "E", "guest": True, "token": ""}],
            "plex_token_unavailable",
            "server sharing",
        ),
        (
            [{"id": 42, "type": "H", "protected": False, "token": 123}],
            "plex_token_unavailable",
            "server sharing",
        ),
        (
            [{"id": 42, "type": "E", "token": "   "}],
            "plex_token_unavailable",
            "server sharing",
        ),
    ],
)
def test_plex_access_failures_have_specific_safe_diagnostics(
    local_pair, rows, code, action
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    client.plex = [{**row, "token_error": "SECRET-RAW-TOKEN-ERROR"} for row in rows]
    with pytest.raises(WatchStateError) as caught:
        resolve_accounts(source, destination, client)
    assert caught.value.code == code
    assert action in str(caught.value)
    assert "SECRET" not in str(caught.value)


def test_authoritative_plex_id_must_be_numeric_even_with_valid_token(local_pair):
    source, destination, members = local_pair
    members[0].id = "not-numeric"
    client = DiscoveryClient()
    client.plex = [{"id": "not-numeric", "token": "SECRET"}]
    with pytest.raises(WatchStateError) as caught:
        resolve_accounts(source, destination, client, plex_user_id="not-numeric")
    assert caught.value.code == "choose_plex_user"
    assert client.calls == []


def plex_home_external_rows(home_uuid="same-uuid", external_uuid="same-uuid"):
    """Real v1.11.1 shape: a shared Home member survives upstream name dedup."""
    return [
        {
            "id": 42,
            "type": "H",
            "uuid": home_uuid,
            "name": "Family Display",
            "protected": False,
            "pinRequired": False,
            "guest": False,
            "token": "HOME-USER-SECRET",
        },
        {
            "id": "42",
            "type": "E",
            "uuid": external_uuid,
            "name": "family_login",
            "protected": False,
            "guest": True,
            "token": "EXTERNAL-USER-SECRET",
        },
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "uuids",
    [("same-uuid", "same-uuid"), (None, "same-uuid"), ("same-uuid", ""), (None, None)],
)
def test_home_external_duplicate_prefers_home_for_exact_id_regardless_of_order(
    local_pair, reverse, uuids
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    client.plex = plex_home_external_rows(*uuids)
    if reverse:
        client.plex.reverse()
    plex, _ = resolve_accounts(source, destination, client)
    assert plex.user_id == "42"
    assert plex.token == "HOME-USER-SECRET"
    assert plex.options["plex_user_name"] == "Family Display"
    assert plex.options["plex_user_uuid"] == (uuids[0] or "")
    assert "plex_external_user" not in plex.options
    assert "SECRET" not in repr(plex)


@pytest.mark.parametrize(
    "problem",
    [
        "conflicting_uuid",
        "home_twice",
        "external_twice",
        "unknown_type",
        "third_row",
        "invalid_uuid",
    ],
)
def test_duplicate_plex_records_fail_closed_except_consistent_home_external_pair(
    local_pair, problem
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    rows = plex_home_external_rows()
    if problem == "conflicting_uuid":
        rows[1]["uuid"] = "different-uuid"
    elif problem == "home_twice":
        rows[1]["type"] = "H"
    elif problem == "external_twice":
        rows[0]["type"] = "E"
    elif problem == "unknown_type":
        rows[1]["type"] = "unknown"
    elif problem == "third_row":
        rows.append(dict(rows[1]))
    else:
        rows[1]["uuid"] = {"untrusted": "SECRET"}
    client.plex = rows
    with pytest.raises(WatchStateError) as caught:
        resolve_accounts(source, destination, client)
    assert caught.value.code == "plex_user_ambiguous"
    assert "SECRET" not in str(caught.value)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "protection,code",
    [
        ({}, "plex_token_unavailable"),
        ({"protected": True}, "plex_home_pin_required"),
        ({"pinRequired": True}, "plex_home_pin_required"),
    ],
)
def test_home_external_duplicate_never_uses_external_token_when_home_access_fails(
    local_pair, reverse, protection, code
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    rows = plex_home_external_rows()
    rows[0].update(token=None, token_error="SECRET-RAW-FAILURE", **protection)
    client.plex = list(reversed(rows)) if reverse else rows
    with pytest.raises(WatchStateError) as caught:
        resolve_accounts(source, destination, client)
    assert caught.value.code == code
    assert "SECRET" not in str(caught.value)


def test_home_external_duplicate_does_not_require_external_token_when_home_is_usable(
    local_pair,
):
    source, destination, _members = local_pair
    client = DiscoveryClient()
    client.plex = plex_home_external_rows()
    client.plex[1]["token"] = None
    plex, _ = resolve_accounts(source, destination, client)
    assert plex.token == "HOME-USER-SECRET"
    assert plex.options["plex_user_name"] == "Family Display"
