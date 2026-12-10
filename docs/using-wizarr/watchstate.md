# WatchState account matching and synchronization

Wizarr can connect an existing Plex account to an Emby account in WatchState,
run a one-time Plex-to-Emby sync, and enable ongoing two-way synchronization.
WatchState owns media matching, history, conflict handling, and scheduled sync.
Wizarr owns the account-pair selection and a persistent record of requested work.

The integration is **off by default**. Updating Wizarr does not connect to
WatchState, change existing mappings, or start copying history. Existing
invitations do not gain automatic synchronization during an upgrade.

## Configure the connection

1. Run **WatchState v1.11.1**, the release tested by this integration. Other
   versions are refused until their API contract is validated. The integration
   uses WatchState's documented `/v1/api` routes.
2. In Wizarr, open **Settings → WatchState**. Enter the address reachable from
   the Wizarr container and the WatchState `WS_API_KEY`. A reverse-proxy subpath
   is supported. Use the actual destination address rather than a redirect.
3. Enable the integration, save, and select **Test connection**. This
   checks an authenticated version endpoint; it does not start a sync.
4. Initially leave automatic invitation matching off and test a disposable
   account pair from the Users page.

The WatchState API key is an installation-wide administrative credential. It
stays server-side, is encrypted using Wizarr's persistent `SECRET_KEY`, and is
not returned in forms. Leaving the key field empty keeps the saved key. Preserve
both Wizarr's database and secret when updating; if the secret changes, re-enter
the WatchState key. Neither Wizarr nor this integration requests an Emby Connect
password.

No additional container is installed by enabling this feature. Point Wizarr at
your existing WatchState instance. Keep development and production Wizarr data
separate, and use a separate WatchState test instance or disposable account pair
for development: separate Wizarr containers do not isolate writes sent to the
same WatchState/media-server accounts.

## Existing users

Open a Plex or Emby user's details in **Users**, then choose **Watch history**.
Wizarr automatically looks for that account's existing WatchState match. When
it finds the exact Plex and Emby accounts, the sync actions appear without
selecting the other account or pressing a check button.

Opening the page only checks existing configuration; it does not create a remote
match or start synchronization. Results are cached for five minutes, with a
**Refresh match** action when you need a fresh check. The status page receives live updates while background work is pending, without
reloading the page or showing a countdown. Changing the account or
connection invalidates the cached check.

If no match exists, select the other account and choose **Create watch-history
match**. If the result is ambiguous, correct the imported users or the conflicting
WatchState configuration before creating a match. Account names/emails alone
never establish a cross-server match.

- **Existing pair:** Wizarr reuses it without changing its import/export settings.
- **One side already mapped:** **Create watch-history match** adds only the missing
  account to that identity. It does not create a duplicate identity.
- **Neither mapped:** **Create watch-history match** creates a dedicated identity
  with both import and export initially disabled.
- **Conflicting or duplicate mappings:** Wizarr stops for administrator review.
  It never replaces another user's backend or invokes bulk identity provisioning.

Account matching uses the actual server UUIDs and remote user IDs. For a Plex
account without a saved remote ID, automatic resolution requires a unique match
of its Plex username or Plex display name together with its Plex email. The
Plex and Emby accounts may use different email addresses. When that cannot be established,
choose **Choose Plex account** on the saved pair. Wizarr loads the current
Plex account list with display names, usernames, emails, and numeric IDs. Select
the correct person and choose **Confirm Plex account and create match**. Loading
the choices does not change WatchState; confirming creates/reuses the match
without starting a sync. An administrator can also supply the exact numeric
Plex account ID in the advanced field when first selecting the pair. This is not the Wizarr database user ID. The remote account is validated
again before use. Plex Home accounts that require a PIN may need access configured
in WatchState first.

WatchState can list a Plex Home member twice: once as a Home user and once as a
shared user. Wizarr recognizes one Home/shared pair with the same exact numeric
account ID and no conflicting user UUIDs, and uses the Home record's access.
Different display names or access tokens do not by themselves mean different
accounts. Other duplicate or conflicting records require review. If access
cannot be obtained, the page identifies the failed check; choosing the same
account again does not repair a missing token. Matching failures do not start a
history sync or require deleting either media-server account.

Once the pair exists, the page offers:

| Action | Effect |
| --- | --- |
| Refresh match | Recheck existing WatchState matches and their current sync configuration. |
| Sync Plex → Emby once | Import Plex state, then run a scoped export to Emby. Temporary import settings are restored afterward. |
| Keep both in sync | Import both histories before enabling import/export on both backends. WatchState's existing schedules control subsequent synchronization. |
| Pause scheduled sync | Disable scheduled import/export flags for both accounts in this pair. Already-applied changes remain; running commands and webhook configuration require separate attention in WatchState. |

Changing sync behavior requires the administrator to acknowledge that it can
change watched and resume state. If the WatchState identity contains additional
backends, manage its synchronization in WatchState; Wizarr will not alter their
shared history or synchronization policy indirectly.

## Automatic matching for new invitations

In **Settings → WatchState**, use the single **After Plex → Emby signup**
selector:

- **Do nothing automatically**: invitations do not initiate WatchState setup.
- **Create watch-history match only**: create or reuse the pair; new backends
  start with sync disabled.
- **Match accounts and enable two-way sync**: match the pair, import both
  histories, and enable synchronization using WatchState's schedules.

The integration must be enabled for these defaults to apply. This replaces the
old separate automatic-matching checkbox and default dropdown; existing settings
retain their effective behavior. WatchState history matching is separate from
Emby Connect TV sign-in.

The invitation form also allows an explicit choice. The selected behavior is
saved on the invitation so later default changes do not change it.

Automatic matching applies to an **existing Plex user invited to one Emby
server**, using a single-use invitation that records the selected source
account. New invitations preserve that explicit person association even when
the recipient uses a different email. Generic invitations, unlimited invitations, other media platforms, and
Emby-to-Plex invitations do not automatically establish a watch-history match.
Use the Users action for those accounts once both exist.

After the local Emby account has been successfully provisioned, the background
worker discovers its exact saved Emby user ID and queues matching. Emby Connect
signup or PIN verification is not required for WatchState. A failed media-account
creation does not queue synchronization. The exact provisioned account must belong
to the explicitly selected source person. Older invitations without this saved
provenance retain their original email checks. Missing or conflicting associations
need administrator review; the invitee's Emby account remains usable.

Native Plex → Emby/Jellyfin watched-state copying is also available separately
without WatchState; see [native migration](native-migration.md).

Existing complete WatchState mappings retain their settings during automatic
matching, even if the new-pair default is two-way sync. Explicitly change the pair
from Users if you want a different policy.

## Sync semantics and status

This is **normal WatchState synchronization**, not an additive-only merge.
WatchState may mark an Emby item unwatched when its conflict rules select an
unwatched source state. Exports may also clear resume progress. Wizarr does not
enable WatchState's optional resume-position transfer flag, but that does not
guarantee existing resume positions remain untouched. Test existing-account merge
behavior before applying it to a household's real history.

Wizarr's background leader checks WatchState work every 15 seconds. An open
active status page receives saved changes through server-sent events (SSE),
usually within a second of Wizarr recording them. This removes browser reloads
and countdowns; it does not stream WatchState's raw command output or shorten
its background check interval. Work continues after the browser closes.

The live connection renews periodically and closes when work finishes or the tab
is hidden. If SSE is unavailable, the page says so and checks saved status every
five seconds, with a reconnect button. Both paths are authenticated, read-only,
and never resubmit a sync. Proxy buffering is disabled by response headers;
proxies must allow streaming for live updates. Streams reserve at least two
Gunicorn threads for normal requests; configurations with two or fewer threads
use the status-check fallback. A queued status describes durable requested work, not proof that WatchState
has started executing it. A reachable WatchState worker is required.

Wizarr scopes commands to one identity and exact, unambiguous backend names. It
does not enable, disable, or replace WatchState's global scheduled tasks. For
ongoing two-way sync, make sure WatchState's appropriate import/export schedules
are already enabled and cover this identity. Review its Tasks page for cadence.
Wizarr checks both schedules and reports when they are disabled, restricted to
other accounts, or cannot be confirmed. WatchState defaults these schedules to
disabled: its `WS_CRON_IMPORT` and `WS_CRON_EXPORT` settings control enablement,
and their `_AT`/`_ARGS` settings control timing and scope. Configure them in
WatchState deliberately, since global schedules can also affect your other
existing mappings. Once corrected, use **Refresh match** to refresh the status.

WatchState command completion is not an authoritative per-item success report.
Wizarr checks command state, log severity, and account-specific completion records
for failures or skipped work. Media titles containing words such as “Failure”
or “Error” are not treated as errors. Import requires a completed summary with
zero failures and evidence that every selected backend was processed; export
requires the selected Emby backend’s completion record. Status messages distinguish
an import stopped before export from an export that may have changed some items. It
does not label every movie or episode as independently verified. A completed
one-time sync is labeled **Sync completed**, not **Needs attention**. The visible
**Latest sync result** shows each phase's outcome, finish time, and the movie and
episode added/updated/failed counters supplied by the import summary. These are
imports into WatchState, not a count of items copied to Emby.

New one-time exports request WatchState's structured JSONL output. Wizarr counts
acknowledged watched-state and resume-position update operations for the exact
Emby account, and separately shows recognized failed requests. These are
operations recorded in the command output, not unique titles or an independent
read-back of Emby's state. Repeated operations count separately; unlogged progress
resets and suppressed records are not included. Queued/sent request totals are
never presented as confirmed updates. WatchState can emit both an item-specific
and a generic acknowledgement for one full-export request. Wizarr correlates
those callbacks by account, backend, item ID and state, counting the operation
once; unresolved or contradictory acknowledgements remain unavailable.

An export that reports failures still shows its recorded counts with a review
status; confirmed updates do not turn a failed command into a successful sync.
An explicit zero requires a complete recognized run, not merely missing update
records. Old runs, unrecognized output, or incomplete replay show **Export counts
unavailable for this run**, never an assumed zero. Existing completed runs are
not rerun to collect counts. **Refresh export result** re-reads a retained,
completed export command and recalculates its result without starting a sync or
changing WatchState settings. This can recover counts after a parser update; it
cannot recover a transcript that WatchState has expired, or add structured
records to older text-only runs. The original finish time is preserved. Check a
few watched items in Emby when you need to confirm the end result.

When work needs review, the page shows the affected phase and a safe reason,
including whether export was started. Raw warning/error text can contain tokens
or sensitive response details, so it stays in WatchState's command history;
use the displayed phase, identity (under Match details), and finish time to find
the corresponding command there. Existing successful copies mislabeled by an
older Wizarr release display as complete without rerunning them. Old operations
may have import counters but no export counts; only new structured export runs collect export counts. Media that cannot be matched between libraries cannot be copied merely
because the accounts are matched.

Command submissions are journaled before the HTTP request. If a connection or
process interruption makes submission uncertain, Wizarr does not automatically
submit a duplicate. Review WatchState's command history, then use the recovery
controls to attach the matching command token or confirm abandonment after
verifying no command remains active. WatchState retains completed command replay
for approximately 24 hours; Wizarr keeps its own operation record. Credentials,
raw command output, and full sensitive API responses are not shown in diagnostics.

Turning the Wizarr integration off stops Wizarr from starting additional work;
it does **not** stop already-running commands or synchronization already configured
in WatchState. Pause that pair's import/export settings in WatchState when you
need remote synchronization stopped, and review any configured webhooks.

## Updating and rollback

1. Stop Wizarr and back up its full appdata, including the database and persistent
   secret, and record the currently running image digest.
2. Pull the tested stable fork image and keep the existing data/port mappings.
   Startup applies the additive WatchState migrations, including nullable result
   summaries on existing match rows. The integration remains off
   until configured.
3. Test administrator access and existing invitations, then configure WatchState
   and test one disposable Plex/Emby account pair. Automated API-contract tests do
   not replace validation against your WatchState version, tokens, library matching,
   and server scheduling.

To roll back, first stop any intended ongoing synchronization in WatchState and
let active commands finish or cancel them there. Stop Wizarr, restore the complete
pre-update database/appdata and matching secret, then run the previous image.
Do not point an older image at the upgraded database. Restoring Wizarr does not
delete identities created in WatchState or undo watch-state writes to Plex/Emby.
Review those separately; an appdata rollback cannot restore media-server history.

## Upstream references

- [WatchState v1.11.1 API](https://github.com/arabcoders/watchstate/blob/v1.11.1/API.md)
- [One-way synchronization](https://github.com/arabcoders/watchstate/blob/v1.11.1/guides/one-way-sync.md)
- [Identity configuration](https://github.com/arabcoders/watchstate/blob/v1.11.1/guides/identities.md)
- [Backend limitations](https://github.com/arabcoders/watchstate/blob/v1.11.1/guides/backend-limitations.md)

### Pausing Wizarr's integration

Disabling the integration pauses Wizarr's worker, status checks, and recovery.
Already-submitted WatchState commands and its existing schedules may continue.
Re-enable the integration to finish pending work and restore temporary settings.
Removing a Wizarr user preserves the operation journal; tracked pending commands
are stopped before restoring settings when their account is no longer available.
