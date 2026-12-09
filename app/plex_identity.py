"""Configure PlexAPI before its first import, using an installation identity."""

import configparser
import fcntl
import json
import os
import tempfile
import uuid
from pathlib import Path


def _header(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 255
        or value != value.strip()
        or any(not 32 <= ord(char) < 127 for char in value)
    ):
        raise ValueError("Invalid Plex client header configuration")
    return value


def _persistent_identifier(directory: Path) -> str:
    path = directory / "plex-identity.json"
    directory.mkdir(parents=True, exist_ok=True)
    # Keep the lock inode separate from the atomically replaced JSON file.
    descriptor = os.open(
        directory / ".plex-identity.lock", os.O_CREAT | os.O_RDWR, 0o600
    )
    with os.fdopen(descriptor, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            record = json.loads(path.read_text())
            if (
                not isinstance(record, dict)
                or type(record.get("version")) is not int
                or record["version"] != 1
            ):
                raise ValueError("Invalid Plex identity record")
            identifier = _header(record.get("identifier"))
            if str(uuid.UUID(identifier)) != identifier:
                raise ValueError("Invalid Plex identity record")
            return identifier

        identifier = str(uuid.uuid4())
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=directory, prefix=".plex-identity-", delete=False
            ) as stream:
                temporary = Path(stream.name)
                json.dump({"version": 1, "identifier": identifier}, stream)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(path)
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return identifier


def configure_plex_identity(database_dir: Path) -> str:
    """Preserve explicit PlexAPI settings; otherwise reuse this appdata's UUID.

    Do not import plexapi here: it snapshots its headers during import. Config
    parsing mirrors its environment-over-INI precedence without reading tokens.
    A failed identity read/write stops startup instead of advertising a new device.
    """
    try:
        config = configparser.RawConfigParser()
        config_path = Path(
            os.environ.get("PLEXAPI_CONFIG_PATH", "~/.config/plexapi/config.ini")
        ).expanduser()
        if config_path.exists():
            with config_path.open() as stream:
                config.read_file(stream)

        # Match PlexConfig._asDict: case-insensitive section names, raw values,
        # and only explicitly declared options (not ConfigParser DEFAULT values).
        headers = {}
        for section, options in config._sections.items():
            if section.lower() == "header":
                headers.update(options)

        values = {}
        for key in ("identifier", "product", "device_name"):
            env_key = f"PLEXAPI_HEADER_{key.upper()}"
            value = os.environ.get(env_key)
            if value is None:
                value = headers.get(key)
            if value is not None:
                values[env_key] = _header(value)
        values.setdefault("PLEXAPI_HEADER_PRODUCT", "Wizarr")
        values.setdefault("PLEXAPI_HEADER_DEVICE_NAME", "Wizarr")
        if "PLEXAPI_HEADER_IDENTIFIER" not in values:
            values["PLEXAPI_HEADER_IDENTIFIER"] = _persistent_identifier(database_dir)
        os.environ.update(values)
        return values["PLEXAPI_HEADER_IDENTIFIER"]
    except (OSError, ValueError, TypeError, configparser.Error):
        raise RuntimeError(
            "Cannot initialize the persistent Plex client identity. Check appdata "
            "permissions, plex-identity.json and explicit PlexAPI header settings. "
            "Restore a damaged identity file from backup; it was not regenerated."
        ) from None
