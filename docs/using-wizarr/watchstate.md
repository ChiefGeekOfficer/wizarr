# WatchState integration retired

WatchState is no longer an active integration in this Wizarr fork. Settings, user actions, invitation options, HTTP routes and the background worker have been removed. New invitations cannot start WatchState matching or synchronization, even if an older installation saved an enabled integration or automatic invitation default.

Use [native playback sync](playback-sync.md) for recurring changes across Plex, Emby and Jellyfin. Use [native watch-history migration](native-migration.md) to preview and copy watched states from Plex to Emby or Jellyfin. Native migration does not need a WatchState API key or identity.

## Your existing WatchState installation

This update does not contact, stop, delete or reconfigure your standalone WatchState server. Existing identities, scheduled sync, webhooks and previously submitted commands there may continue independently. Pause those writers for the affected accounts before approving a native copy. Removing Wizarr's integration does not stop remote work already submitted.

## Data and rollback

Legacy settings, encrypted credentials, invitation metadata, mapping records and operation journals remain in Wizarr's private database for rollback and audit. They are inactive and do not block native previews. No remote data is deleted by this retirement.

Back up the persistent database and configuration before updating. To roll back, stop Wizarr and restore the matching previous image and pre-update database/configuration backup. Older code may resume WatchState work if that backup has its integration enabled or pending operations. Review those settings before running it alongside native migrations. Restoring Wizarr's database does not undo media-server watched-state changes.
