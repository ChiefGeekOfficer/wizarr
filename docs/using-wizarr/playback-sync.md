# Native playback sync

Use **Settings → Playback sync** to keep one person's movies and episodes in sync across any two of Plex, Emby and Jellyfin, or all three. Each platform can originate changes. Wizarr stores the last agreed state and a journal of updates in its local database. It needs no external WatchState service.

For a single additive copy from Plex, use [Copy watch history](native-migration.md). Leave independent sync tools off for these accounts. Two separate tools can undo one another's changes.

## Set up the first group

1. Refresh users on each server. Check the [server requirements](playback-compatibility.md), especially Plex sharing and local administrator restrictions.
2. In **Users**, select the same person's accounts and choose **Review selected accounts**, verify the full group and confirm with **Merge accounts**. Accounts explicitly linked by invitation also work. If accounts already appear together because of a shared email, open **User Details → Manage playback sync**. Review the selected accounts and confirm they belong to the same person. Only the accounts you select are confirmed when you prepare the preview. You can leave other matches unchecked.
3. In **Settings → Playback sync**, choose the person and select one account per platform. Use **Refresh accounts** to recheck the linked servers directly from this page if any server user IDs are missing. Start with a small test library and stop playback during the first run.
4. Choose the options and interval. The default adds watched marks only. Syncing resume positions and propagating unwatched resets each require a separate opt-in.
5. Select **Prepare preview**. Check the proposed destinations and changes. Preparing a preview never changes a media server. Approve only if the listed accounts and changes are correct. If playback has changed, review the replacement preview.
6. Check the verified results. Choose **Enable automatic sync** for recurring checks. The interval defaults to five minutes and can range from five minutes to one day. The scheduler must be running. Checks can take longer than the selected interval on large libraries.

Wizarr reads the participating libraries for each check. It serializes recurring sync with one-time migrations using its existing background worker. A scheduled check is due after the previous run finishes. **Sync now** requests an earlier check. Stopping automatic sync leaves the group and its journal in place.

## Check progress

The group list refreshes automatically while work is pending. Open a group for its current stage. If another copy is running for this person, wait for it to finish. If the scheduler is disabled, the page identifies which setting to check. You can cancel a queued job until the worker claims it. A cancelled job requires a new preview.

## How changes are chosen

| Situation | Result |
| --- | --- |
| One account has watched a movie, the others have no progress | The first merge proposes marking the others watched. |
| One account has a resume position, the others are untouched | With resume enabled and compatible runtimes, Wizarr proposes copying that position. |
| One account changes after all have agreed | An allowed change can flow to the other accounts. A watched reset requires the unwatched option. |
| Two viewers move to different positions between checks | Wizarr defers the conflict. Set the intended position in the media apps and check again. |
| A title is playing, ambiguous, missing from a participating library or has conflicting provider IDs | Wizarr skips or defers that item. Missing data does not mean unwatched. |
| A server is unavailable | The complete group must be readable before sync can start. Check the group's status and server connections. |
| An automatic check proposes more than 100 writes | Automatic sync stops for a new review. |

Matches use provider IDs on movies and individual episodes. Titles alone never authorize writes. A last-played timestamp may mean something different from the time a person changed a watched flag, so a newer timestamp alone does not resolve conflicts.

## Review and recovery

Wizarr rechecks playback before writing and reads the result back. The three servers cannot commit a change together. If a write times out, check the server and the journal before approving another preview. A partially completed sync can leave verified changes on some servers.

**Undo change** appears only for eligible verified changes. It checks the current item against the recorded result and refuses stale changes. Undo pauses automatic sync. It cannot restore historical play counts or timestamps. Removing a sync group deletes its local history and baseline and leaves media accounts untouched.

People who have [portal access](account-portal.md) for every Emby and Jellyfin account in an approved group can request a check or pause automatic sync at **My account → Watch history sync**. Only an administrator can approve a group or enable automatic sync.

## Optional webhook

Periodic checks work without a webhook. To request earlier checks after a playback event, set `PLAYBACK_SYNC_WEBHOOK_KEY` to a dedicated random secret of at least 32 characters and restart Wizarr. Send an HTTPS POST to `/api/playback-sync/notify` with that secret in the `X-Wizarr-Playback-Key` header. Use a trusted relay if the event source cannot set headers. Keep the secret out of URLs.

The endpoint ignores the body. A successful request returns HTTP 202 and brings forward eligible checks for **all** enabled, approved, idle groups whose last successful check was at least a minute ago. It does not bypass a pause or start a failed check early. The scheduled worker reads the actual playback state. Use scheduled checks alone if scanning all groups after an event is too costly.
