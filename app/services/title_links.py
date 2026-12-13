"""Resolve a title on demand using the selected member's media library."""

import re
from urllib.parse import quote

from app.services import hub
from app.services.native_media_state import NativeStateError, open_account

_PLATFORMS = {"plex": "Plex", "emby": "Emby", "jellyfin": "Jellyfin"}


def choices(accounts, preferred):
    options = []
    seen = set()
    for account in accounts:
        server = account.server
        platform = server.server_type
        if platform not in _PLATFORMS or account.is_disabled or server.id in seen:
            continue
        base = hub.service_for(account)["url"]
        if not base:
            continue
        seen.add(server.id)
        options.append(
            {
                "account": account,
                "platform": platform,
                "base": base.rstrip("/"),
                "label": _PLATFORMS[platform],
            }
        )
    for option in options:
        if sum(o["platform"] == option["platform"] for o in options) > 1:
            option["label"] += " · " + option["account"].server.name
    return sorted(options, key=lambda o: o["platform"] != preferred)


def _rows(value):
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def _plex_id(reader, item):
    kind = "movie" if item["kind"] == "movie" else "show"

    def matches(row):
        return row.get("type") == kind and any(
            g.get("id") == f"tmdb://{item['id']}" for g in _rows(row.get("Guid"))
        )

    # A Seerr key is only a hint, and can belong to a different Plex server.
    key = str(item["plex_key"])
    if re.fullmatch(r"[1-9][0-9]{0,18}", key):
        try:
            if matches(reader._metadata(key)):
                return key
        except NativeStateError:
            pass
    data = reader._json(
        "GET",
        "/library/all",
        params={
            "type": 1 if kind == "movie" else 2,
            "title": item["title"],
            "includeGuids": 1,
            "X-Plex-Container-Size": 50,
        },
    )
    if not isinstance(data, dict) or not isinstance(data.get("MediaContainer"), dict):
        return None
    keys = {
        str(row.get("ratingKey"))
        for row in _rows(data["MediaContainer"].get("Metadata"))
        if matches(row)
    }
    if len(keys) == 1:
        key = keys.pop()
        if re.fullmatch(r"[1-9][0-9]{0,18}", key):
            return key
    return None


def _browser_id(reader, item, platform):
    kind = "Movie" if item["kind"] == "movie" else "Series"
    params = {
        "Recursive": "true",
        "IncludeItemTypes": kind,
        "Fields": "ProviderIds",
        "Limit": 100,
    }
    if platform == "emby":
        params["AnyProviderIdEquals"] = f"tmdb.{item['id']}"
    elif item["year"]:
        year = int(item["year"])
        params["Years"] = f"{year - 1},{year},{year + 1}"
    else:
        params["SearchTerm"] = item["title"]
    path = "/Users/" + quote(reader.ref["user_id"], safe="") + "/Items"
    # Some Jellyfin versions ignore provider filters. Verify returned IDs locally.
    keys = set()
    for start in range(0, 1000, 100):
        data = reader._json("GET", path, params={**params, "StartIndex": start})
        rows = _rows(data.get("Items")) if isinstance(data, dict) else []
        for row in rows:
            ids = row.get("ProviderIds")
            if (
                row.get("Type") != kind
                or not isinstance(ids, dict)
                or row.get("LocationType") == "Virtual"
            ):
                continue
            if any(
                k.lower() == "tmdb" and str(v) == str(item["id"])
                for k, v in ids.items()
            ):
                keys.add(str(row.get("Id") or ""))
        if len(rows) < 100 or start + 100 == data.get("TotalRecordCount"):
            break
    else:
        return None
    if len(keys) == 1:
        key = keys.pop()
        if re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", key):
            return key
    return None


def resolve(option, item):
    base = option["base"]
    platform = option["platform"]
    try:
        with open_account(option["account"]) as reader:
            server = reader.ref["server_id"]
            if platform == "plex":
                key = _plex_id(reader, item)
                if key:
                    if base == "https://app.plex.tv":
                        base += "/desktop"
                    elif not base.endswith(("/web", "/desktop", "/web/index.html")):
                        base += "/web"
                    return f"{base}#!/server/{server}/details?key=%2Flibrary%2Fmetadata%2F{key}"
            else:
                key = _browser_id(reader, item, platform)
                if key:
                    if not base.endswith("/web/index.html"):
                        base += (
                            "/index.html"
                            if base.endswith("/web")
                            else "/web/index.html"
                        )
                    page = "item" if platform == "emby" else "details"
                    return f"{base}#!/{page}?id={key}&context=home&serverId={server}"
    except NativeStateError:
        return None
    return None
