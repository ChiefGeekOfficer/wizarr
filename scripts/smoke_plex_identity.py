"""Check the real image's startup identity without contacting Plex."""

# ruff: noqa: I001
# Import order below deliberately tests app configuration before PlexAPI.

import json
import os
import sys
from pathlib import Path

if os.getenv("WIZARR_IMAGE_SMOKE") != "true":
    raise RuntimeError("Only run this check in a disposable CI container.")

# Exercise the application import order, not a direct call to its identity helper.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import DATABASE_DIR

import plexapi
from plexapi.myplex import MyPlexAccount
from plexapi.server import PlexServer

record = json.loads((DATABASE_DIR / "plex-identity.json").read_text())
identifier = record["identifier"]
assert plexapi.BASE_HEADERS["X-Plex-Client-Identifier"] == identifier
assert plexapi.BASE_HEADERS["X-Plex-Product"] == "Wizarr"
assert plexapi.BASE_HEADERS["X-Plex-Device-Name"] == os.getenv(
    "PLEXAPI_HEADER_DEVICE_NAME", "Wizarr"
)
for client_type in (PlexServer, MyPlexAccount):
    # Constructors would contact Plex. Header methods need only the token field.
    client = object.__new__(client_type)
    client._token = None
    assert client._headers()["X-Plex-Client-Identifier"] == identifier
print(identifier)
