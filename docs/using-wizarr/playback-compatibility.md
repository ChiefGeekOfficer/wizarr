# Playback sync compatibility

Refresh users on every participating server before pairing accounts. Each account needs a stable remote user ID, and each new connection must resolve to the same server installation on later runs. Check the pairing after moving a library or reinstalling a server. Keep other history writers paused for the same accounts, including any independent WatchState installation.

## Server access

- **Plex** requires a working server owner connection for sharing lookups and active-session checks. Wizarr resolves a separate credential for the selected shared user. An unprotected Plex Home member can also be selected if Plex allows switching to that exact account. A PIN-protected member requires a directly available sharing credential. Wizarr never requests a PIN. The owner cannot participate in continuous sync, and playback changes never fall back to the owner token.
- **Emby and Jellyfin** require a server API key permitted to read server identity, users, libraries and sessions and update the selected user's playback data. Wizarr checks the exact server-side user ID and requires an enabled, non-administrator profile. The local Emby profile is used even when linked to Emby Connect.

## What transfers

A watched or unwatched update changes the item's playback flag. Servers can adjust their own play counts and dates. Wizarr does not reconstruct viewing events, ratings, favorites or historical timestamps. For example, [Plex's scrobble operation](https://developer.plex.tv/pms/) marks an item watched without adding a history event.

Resume writes require a positive position inside a known runtime. Plex reports duration and offset in milliseconds. Emby and Jellyfin report runtime and position in 100-nanosecond ticks, which Wizarr converts to milliseconds. Sub-millisecond positions round up to preserve evidence of progress. Wizarr does not erase partial progress to copy a zero position or overwrite a partial rewatch.

- **Plex** relies on the legacy progress endpoint used by [Python PlexAPI](https://python-plexapi.readthedocs.io/en/latest/). Check that the server and reverse proxy allow this operation and the PUT requests for watched and unwatched changes.
- **Jellyfin** uses the [user item data endpoint](https://github.com/jellyfin/jellyfin/blob/v10.10.7/Jellyfin.Api/Controllers/ItemsController.cs) to change the position alone. Older servers without this endpoint cannot receive resume updates.
- **Emby** accepts a [user data object](https://dev.emby.media/reference/RestAPI/PlaystateService/postUsersByUseridItemsByItemidUserdata.html). Wizarr keeps the destination user's other values and skips resume writes when the play count or favorite flag is unavailable.

## Verification

Try a small set of non-admin accounts first. Stop playback, preview the matches and check the resulting watched flags and resume points in each app. Plex protects an item even if another viewer on that server is playing it. Emby and Jellyfin check the selected user, including additional session users.

Playback checks and writes are separate server requests. A player can start in between them, and a timeout may occur after a server has accepted a change. Wizarr reads the item again to verify the resulting position and watched state. If verification fails, inspect the item on the server before retrying. Server-specific thresholds can discard short positions or treat near-end playback as complete.
