"""Member-facing addresses. Never fall back to a media server's API URL."""

import json
import re
from ipaddress import ip_address
from urllib.parse import unquote, urlsplit

from app.models import Settings
from app.services.branding import member_name

# Excluded from the wizard's generic settings context by its private-key filter.
KEY = "member_hub_private"
PLATFORMS = ("plex", "emby", "jellyfin")
REQUEST_TYPES = ("overseerr", "seerr", "jellyseerr", "ombi")
_LOCAL = (
    ".local",
    ".lan",
    ".internal",
    ".home",
    ".home.arpa",
    ".localhost",
    ".localdomain",
    ".intranet",
    ".private",
    ".svc",
    ".onion",
)


def public_url(value):
    """Validate a browser link without looking up hosts or contacting services."""
    if not isinstance(value, str) or not value or len(value) > 2048:
        return None
    if (
        any(char in value for char in ("?", "#", "\\", "@"))
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.port == 0
            or "%" in parsed.netloc
        ):
            return None
        host = parsed.hostname.encode("idna").decode().lower().rstrip(".")
    except ValueError:
        return None
    try:
        address = ip_address(host)
    except ValueError:
        # Exclude single-label names, LAN domains and abbreviated IPv4 forms.
        if host.endswith(_LOCAL) or not re.fullmatch(
            r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}", host
        ):
            return None
    else:
        if not address.is_global or address.is_multicast:
            return None
    path = unquote(parsed.path)
    if not path.isprintable() or any(c in path for c in ("\\", "?", "#", "%")):
        return None
    return value


def config():
    row = Settings.query.filter_by(key=KEY).first()
    try:
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def hub_name():
    return config().get("name") or f"{member_name()} Hub"


def resources():
    return [
        {"name": item["name"], "url": item["url"]}
        for item in config().get("resources", [])
        if item.get("name") and public_url(item.get("url"))
    ]


def _request_url(connection):
    # Only auto-discover simple public web origins. Reverse proxies with a
    # path prefix need an explicit browser link to avoid publishing API paths.
    url = public_url(connection.url)
    if url and urlsplit(url).path in ("", "/"):
        return url
    return None


def destinations(server, *, overrides=None):
    """The same scoped configuration drives the editor and member buttons."""
    if overrides is None:
        overrides = config().get("links", {})
    default = public_url(server.external_url)
    if not default and server.server_type == "plex":
        default = "https://app.plex.tv"
    yield _destination(server, default, overrides)
    for connection in sorted(server.connections, key=lambda c: c.id):
        if connection.connection_type in REQUEST_TYPES:
            yield _destination(connection, _request_url(connection), overrides)


def _destination(item, default, overrides):
    connection = hasattr(item, "media_server_id")
    kind = "request" if connection else "server"
    # Guard against a deleted server ID being reused or a service being moved.
    identity = f"{kind}-{item.id}-{item.created_at.replace(tzinfo=None).isoformat()}"
    if connection:
        identity += f"-{item.media_server_id}-{item.connection_type}"
    saved = overrides.get(identity, {})
    return {
        "name": item.name,
        "key": identity,
        "default": default,
        "url": saved.get("url", ""),
        "hidden": saved.get("hidden", False),
    }


def service_for(account):
    """Call only for an approved account in the current member session."""
    links = destinations(account.server)
    main = next(links)
    result = {"url": None, "requests": []}
    if not main["hidden"]:
        result["url"] = public_url(main["url"] or main["default"])
    seen = set()
    for link in links:
        url = public_url(link["url"] or link["default"])
        if url and not link["hidden"] and url.rstrip("/") not in seen:
            result["requests"].append({"name": link["name"], "url": url})
            seen.add(url.rstrip("/"))
    return result
