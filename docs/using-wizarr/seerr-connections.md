# Seerr connections

In **Settings → Connections**, choose **Seerr (Overseerr/Jellyseerr)** and the media server whose invitations should create Seerr accounts. Enter the Seerr service URL.

**Test Connection** checks the service even when account creation is off. It does not create or change accounts. Changing a form selection does not save the connection; use **Create Connection** or **Update Connection**.

## Jellyfin and Emby

Enter the API key from **Seerr → Settings → General → API Key**, then enable **Create Seerr accounts for invited users**. Seerr must already be configured for the same media platform and server installation selected in Wizarr. A test with the API key verifies that binding.

After a new media account is created, Wizarr queues a background import of that exact account into Seerr. Existing Seerr accounts with that media-account ID are reused. Wizarr does not send the user's password to Seerr, match accounts by email, or import the whole server's user list. Users sign in to Seerr with their Jellyfin or Emby account.

This option starts off for existing connections. It applies to future invitations; enabling it does not import all existing users. If Seerr is unavailable, the media account remains usable and the user can sign in to Seerr normally. Optional import failures are recorded in Wizarr's logs. Imports are best effort; a restart or a full background queue can interrupt them. Normal Seerr sign-in remains available.

Plex watchlist requests do not apply to Jellyfin or Emby accounts and are hidden for these connections.

## Plex

Enable **Create Seerr accounts for invited Plex users** and allow **Enable New Plex Sign-In** in Seerr's user settings. This uses the invited user's Plex sign-in, so no Seerr API key is needed.

**Enable Plex watchlist requests for new accounts** becomes available after account creation is enabled. Seerr's own permissions still control automatic requests. Existing Plex connection settings are preserved during upgrade.

## API behavior

The Jellyfin/Emby integration uses Seerr's exact-account lookup and selected-user import routes. It verifies the configured media-server ID before importing and reads the account back afterward. An interrupted import is checked without automatically repeating the write. See the [official Seerr API specification](https://github.com/seerr-team/seerr/blob/v3.5.2/seerr-api.yml) and [user routes](https://github.com/seerr-team/seerr/blob/v3.5.2/server/routes/user/index.ts).
