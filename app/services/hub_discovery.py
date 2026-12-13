"""Read public link suggestions from the configured server, never from the browser."""

import re

import requests

from app.services import hub, outbound
from app.services.media.auth_headers import media_browser_auth_headers


def _emby(config):
    host = config.get("WanDdns")
    if not isinstance(host, str) or not re.fullmatch(r"[\w.-]+", host.strip()):
        return None
    port = config.get("PublicHttpsPort", 443)
    if type(port) is not int or not 1 <= port <= 65535:
        return None
    path = config.get("BaseUrl") or ""
    if not isinstance(path, str):
        return None
    suffix = f":{port}" if port != 443 else ""
    if path.strip("/"):
        suffix += "/" + path.strip("/")
    return hub.public_url(f"https://{host.strip()}{suffix}")


def _jellyfin(config):
    entries = config.get("PublishedServerUriBySubnet")
    if not isinstance(entries, list):
        return None
    # Never substitute an internal or subnet-specific address for the WAN one.
    for scope in ("external", "all"):
        matches = set()
        for entry in entries:
            if isinstance(entry, str):
                prefix, sep, value = entry.partition("=")
                if sep and prefix.strip().lower() == scope:
                    matches.add(value.strip())
        if matches:
            return hub.public_url(matches.pop()) if len(matches) == 1 else None
    return None


def discover(server):
    """Only return a validated destination. Configuration can include secrets."""
    path = {
        "emby": "/System/Configuration",
        "jellyfin": "/System/Configuration/network",
    }.get(server.server_type)
    if not path or not server.api_key:
        return None
    try:
        response = outbound.get(
            server.url.rstrip("/") + path,
            headers=media_browser_auth_headers(server.api_key),
            timeout=(3, 5),
            allow_redirects=False,
        )
        if response.status_code != 200:
            return None
        data = response.json()
    except (requests.RequestException, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return _emby(data) if server.server_type == "emby" else _jellyfin(data)
