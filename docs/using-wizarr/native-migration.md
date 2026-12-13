# Local people and native watch-history migration

Wizarr can keep one local person associated with their Plex, Emby and Jellyfin accounts, even when usernames and email addresses differ. Each media account retains its own server identity, permissions and credentials. The local person ID is management metadata: **Wizarr is not an authentication proxy or a login dependency**. Stopping Wizarr pauses migration jobs; it does not prevent people signing into or using their media servers.

For recurring synchronization in either direction, see [Native playback sync](playback-sync.md).

## Associate existing accounts

Refresh server users first, especially Plex users imported before this update. In Users, select the accounts belonging to one person and use **Review selected accounts**, verify the full group and confirm with **Merge accounts**. Explicit associations survive email changes. A person can have one account per configured server, with additional accounts on other servers. Conflicting groups are rejected rather than silently split.

Existing email-based groups remain visible after updating, but are not treated as confirmed migration identities. Preparing a native migration asks the administrator to confirm the exact account pair. It preserves other accounts already in those groups. An email match alone cannot authorize a native copy.

**Invite to another server** records the selected source account. When that single-use invitation creates the destination account, Wizarr associates the exact new account with the source person. The recipient may use a different email, including a different Emby Connect email. Plex, Emby and Jellyfin accounts can participate in these local associations. An ordinary unlimited invitation does not establish a shared person for everyone who uses it.

## Copy watched states from Plex

This initial native feature supports **Plex → Emby** and **Plex → Jellyfin**. It does not require WatchState, and does not change Plex history.

1. Open a user's details and choose **Copy watch history**.
2. Select their account on the other server and confirm that both accounts belong to the same person.
3. Choose **Prepare preview**. Wizarr verifies exact server and account IDs, reads the libraries, and shows eligible items and reasons for skipping others. This does not change watched states.
4. Pause other sync tools for these accounts and ask the person to pause playback during the copy. Review the preview, then choose **Copy eligible watched states**.
5. Leave the page open for live results, or return later. The background worker continues without the page. The latest five jobs are shown; item details show up to 100 entries with items needing review first, while counts cover the whole job.

A migration marks eligible destination movies and episodes watched. It does not copy resume positions, play counts, ratings or watched dates; it never marks an item unwatched. Already-watched destination items are not written again. Existing resume progress, active playback, editions, alternate versions and multi-episode files are skipped. The server APIs cannot atomically combine a playback check with a watched-state update, so pausing playback avoids a change between the final check and the write.

Matching requires unique, compatible movie or episode provider IDs (IMDb, TMDB or TVDB). Titles and filenames are never used to guess a match. Conflicting provider IDs on an item or its parent series are flagged for review without stopping the entire preview. All observed provider IDs still participate in ambiguity checks, so a conflicted item cannot make another match appear uniquely safe. Contradictory series/season/episode metadata is skipped. Older Plex agents that expose only series IDs plus episode numbers may therefore leave episodes unmatched. Unmatched and ambiguous items are visible in the result instead of silently mapping them to another title.

## Results and recovery

If a preview fails, its message identifies the failing step and a credential-free reason. A failed preview changes no watched states. Close the failed result and prepare a fresh preview after resolving the cause; old saved errors are not rerun automatically.

- **Ready to copy:** eligible in the preview; nothing written yet.
- **Updated and verified:** Wizarr read the exact target account/item back as watched after its saved write attempt. This confirms the resulting state, not which client caused a concurrent change.
- **Already watched:** no update needed.
- **Playback progress preserved:** active playback or a resume position prevented an update.
- **Changed since preview:** account/item metadata changed; prepare a new preview after reviewing it.
- **Uncertain update:** a saved write attempt could not be confirmed. **Check uncertain updates again** only reads the destination; it never blindly repeats the write.

If copying pauses after a successful preview, **Resume remaining copy** queues only untouched eligible items. It retains verified results and requires confirmation that other sync tools and playback are paused. The saved account bindings must still match and the preview must be less than 24 hours old. Verify any interrupted or uncertain updates first; resuming never repeats them. A connection error identifies the configured server or Plex account-service step without exposing its address or credentials. Idempotent media GET requests retry once for connection/read timeouts or interrupted transfers; HTTP error responses, DNS/TLS/proxy/policy failures and all update requests are not automatically retried. Checking an uncertain destination update does not require a live Plex connection.

The worker processes small batches and persists write intentions before sending requests. Container restarts resume pending work; interrupted writes are reconciled by reading the exact target item. An unresolved write retains the target lock, so a second job cannot bypass that uncertainty. Results with no unresolved writes can be closed and previewed again; items already watched will then be skipped. Previews expire after 24 hours.

The browser uses server-sent events for updates, with periodic status requests if streaming is unavailable. Those requests read saved job progress; the background worker performs media API calls. Losing browser connectivity or signing out does not create a second migration.

## Access and boundaries

Plex reads require access to the selected account's library, obtained using its exact Plex account ID. Wizarr does not fall back to the owner's history. Unprotected Plex Home accounts are supported when Plex provides exact-account access; protected Home profiles may require separate access setup. Wizarr does not collect profile PINs for migration.

Emby/Jellyfin writes use the configured server-side administrator API credential and the provisioned/imported user's exact ID. API credentials and raw responses are not included in status pages, migration journals or application error messages. The local database stores person associations, media IDs/titles, preview fingerprints and progress; treat its backup as private application data.

WatchState integration has been retired from Wizarr. Its settings, user actions, invitation options, HTTP endpoints and scheduled worker are no longer active. Legacy database records are retained for rollback but do not block native previews or trigger work. Wizarr does not contact or reconfigure your standalone WatchState server.

Previously submitted WatchState commands, its own schedules and webhooks may continue outside Wizarr. Before copying, pause those writers and any other sync tools for both accounts, including duplicate server connections or another Wizarr instance. The confirmation before copying records your acknowledgment; Wizarr does not verify that external tools have stopped. Native continuous two-way sync and resume-position migration are not part of this implementation.

## Update, pilot and rollback

1. Stop Wizarr and back up its entire persistent database directory and configuration. Record the exact current image digest. Keep development and production data directories separate.
2. Start the new image against the intended data directory. Normal startup applies `20261212_person_links` and `20261213_native_migration`: nullable provenance/remote-ID columns and new migration journal tables. Existing users, invitations and identity associations are retained. No media-server accounts or watch states are changed by these database migrations.
3. Refresh server users, confirm a test person's accounts, and review a preview before any copy. Run one controlled migration against Emby or Jellyfin and check several watched and skipped items in the destination application.
4. If rolling back, stop the new container and restore the pre-update database/configuration backup with the recorded old image. Do not attach old code to a partially upgraded database or share the same database between dev and production.

A database/image rollback does **not** undo watched-state changes already sent to a media server. Stop pending jobs by stopping Wizarr before rollback; retain a private copy of the migration journal for reviewing any changes already made. Alembic downgrade removes the new journal tables and nullable identity metadata, but restoring the complete pre-update backup is the recommended production rollback.
