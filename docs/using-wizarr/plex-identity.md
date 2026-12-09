# Persistent Plex device identity

Wizarr now keeps its server-side Plex client identifier in
`/data/database/plex-identity.json`. It generates this UUID once, before loading
PlexAPI, and reuses it after restarts, container replacement and image updates.
The default product and device name are **Wizarr**. Custom library/sharing API
requests use the same identity as the PlexAPI client. Browser OAuth keeps its
separate per-sign-in identifier.

The file is beside the database so both supported Unraid mappings preserve it:

- Production: `/mnt/user/appdata/wizarr/database:/data/database`.
- Dev stack: `/mnt/user/appdata/wizarr-connect-dev:/data`.

Each independently initialized appdata directory gets a different ID. The dev
Compose stack also sets `PLEXAPI_HEADER_DEVICE_NAME: Wizarr Dev` for a readable
device name. Existing dev stacks can add that environment variable; their
separate appdata already gives them a separate ID. Never mount the production
database into the running dev container.

## Update and backups

Back up appdata and update the image normally. No database migration or manual
ID configuration is required. Plex may report one new device when Wizarr first
adopts the permanent identity. Later container updates reuse that identity;
unrelated sign-ins or Plex security events can still produce notifications.

Keep `plex-identity.json` in production backups. If cloning production data for
dev, preserve dev's existing identity file instead of overwriting it. On a first
dev clone, exclude production's `plex-identity.json` so dev generates its own.
Do not remove or replace the production identity as part of that operation.
Do not copy an explicit production identifier into dev's environment/config.

The identity is runtime data, excluded from Docker build contexts. It is not
derived from a release tag, container hostname/MAC, Plex account ID or API token.
Concurrent workers share a separate file lock; creation uses an atomic write.
An unreadable, invalid or unwritable identity causes a clear startup failure
instead of silently registering a different device. Fix permissions or restore
the original file from backup. No credentials or identity file contents are
included in the failure message.

## Explicit PlexAPI settings

Existing `PLEXAPI_HEADER_IDENTIFIER` overrides are honored. An identifier in
`[header]` of `PLEXAPI_CONFIG_PATH` (or `~/.config/plexapi/config.ini`) is also
honored; environment settings take precedence. These explicit identifiers are
managed by that configuration, so no generated identity file is required while
they are present. Removing an override changes which identity is selected.

Explicit product/device names are preserved through
`PLEXAPI_HEADER_PRODUCT` / `PLEXAPI_HEADER_DEVICE_NAME` or their corresponding INI
keys. Identifiers are client labels, not authentication tokens; continue using
the existing Plex credential configuration.

## Validation and rollback

Tests exercise fresh processes, repeated startup, concurrent workers, separate
appdata directories, config precedence/compatibility, corrupted/unwritable files,
interrupted writes and actual request headers with fake HTTP transport. The image
workflow also checks application import order, restarts, replacement with a new
hostname and a second dev volume without contacting Plex.

Rollback needs no schema downgrade. Keep the identity file: older images ignore
it and may resume device churn; returning to this version reuses the saved ID.
An explicit `PLEXAPI_HEADER_IDENTIFIER` can keep the same identity on an older
image that supports PlexAPI environment configuration. Rollback does not remove
device entries that Plex has already recorded.
