# Unraid: production and Emby Connect development

## Existing production container

Use this short **Repository** value in the existing Unraid container template:

```text
ghcr.io/chiefgeekofficer/wizarr:stable
```

`stable` points to a deliberately selected, already tested image. Normal development
pushes update only `emby-connect-dev` and the corresponding commit tag. Production
promotion requires changing [`../production/image.json`](../production/image.json)
to select a successful development workflow run, its source commit and image digest.
The promotion workflow checks that run and the image revision, then tags the same
image without rebuilding it. It never connects to or updates Unraid.

For an existing **v2026.12.0** installation:

1. Stop Wizarr and back up `/mnt/user/appdata/wizarr`, including the database,
   secrets and any custom files. Save the current container settings and image
   reference for rollback.
2. Change only **Repository** to the value above. Keep the existing mappings:
   `/mnt/user/appdata/wizarr/database:/data/database`, the optional wizard-config
   mapping, port `5690:5690`, `PUID=99`, `PGID=100`, and your authentication settings.
3. Apply the container update. Startup runs the additive migration automatically.
   Check administrator sign-in, server/library settings and existing invitations.
   Existing invitations retain their saved behavior. New dedicated Emby invitations
   default to invitee choice; `EMBY_ACCOUNT_MODE_DEFAULT` can be `optional`, `local`
   or `connect`.

The upgrade/downgrade regression test covers the v2026.12.0 database head and
preserves existing invitation/server/library associations. It does not replace a
backup or validation against your own production data.

For rollback, stop the fork, restore the pre-upgrade appdata backup, restore the
original image reference and start Wizarr. Do not run the old image against the
migrated database. A backup restore loses subsequent Wizarr changes and does not
undo users or links already created in Emby; reconcile those separately. See the
[detailed rollback guide](../../docs/using-wizarr/emby-connect.md#rollback).

Keep the development stack below on its own data directory and port. Pulling a new
`stable` image is a deliberate production update; restarting alone does not pull it.

### Optional WatchState integration

After updating, **Settings → WatchState** can connect this fork to an existing
WatchState **v1.11.1** installation. Enter its container-reachable address and
`WS_API_KEY`, save, and test the connection. The feature is off by default and
needs no additional Unraid container or port mapping for Wizarr. The encrypted
API key depends on Wizarr's persistent secret, so keep the secret with database
backups. Start with a disposable account pair from Users before enabling automatic
matching for new Plex-to-Emby invitations or two-way synchronization. Development
Wizarr should use separate WatchState test data; a different Wizarr appdata folder
does not isolate remote account changes. See the [WatchState setup and rollback
guide](../../docs/using-wizarr/watchstate.md).

## Separate development stack

GitHub Actions builds the image; Unraid only downloads and runs it. This stack
uses its own container, port and persistent data folder alongside existing Wizarr.
It requires a successful **Emby Connect development image** workflow run first.

## Install with the Compose Manager UI

1. In Unraid's Docker tab, choose **Add New Stack**, enter `wizarr-connect-dev`,
   and click **OK**. Leave the advanced project location at its default.
2. Open the new stack's **Edit Stack** / Compose-file editor. Paste the contents of
   [`compose.yaml`](compose.yaml), replacing any placeholder example, and save.
3. Confirm port `5691` is unused. The only data mapping must be
   `/mnt/user/appdata/wizarr-connect-dev:/data`, not your live Wizarr folder.
4. After the GitHub build has published successfully, use **Compose Up**. Open
   `http://YOUR-UNRAID-IP:5691` and create a new administrator account.
5. Add a test Emby server and create an invitation with **Let the invitee choose**
   selected. New dedicated Emby invitations default to this mode. The invitee
   sees the original animated acceptance screen, creates a local account, then
   chooses Connect or local sign-in. **Local only** and required **Emby Connect**
   remain available per invitation.

For an existing test stack, change `EMBY_ACCOUNT_MODE_DEFAULT: local` to
`EMBY_ACCOUNT_MODE_DEFAULT: optional` if you want this new default, pull the new
image and use **Compose Up**. Saved invitations retain their modes; create a fresh
invitation for this test. The application has no automatic Emby status polling;
confirmation checks run when the invitee presses the button, with visible progress.
Before rolling back to an older image, revoke all `optional` invitations because
older code does not recognize that mode. Keep the current appdata backup.

The image's entrypoint runs migrations automatically. Do not reuse or copy your
production data for the initial test. A separate Wizarr database does not isolate
Emby: redeeming invitations against production Emby still creates real users there.

The stack does not need an API key or GitHub token in its YAML. Enter the test
Emby administrator API key through Wizarr's server configuration. There is no
Docker socket mount, privileged mode, local build, or connection to live services
until you configure one.

## GitHub build and package setup

Workflow: [Emby Connect development image](https://github.com/ChiefGeekOfficer/wizarr/actions/workflows/emby-connect-image.yml)

- Runs on pushes to `codex/emby-connect-onboarding`; restricted to this fork and
  branch. Does not publish `latest`, upstream releases or deploy to Unraid.
- Runs the full regression/browser suite, lint and Compose validation, builds
  `linux/amd64`, and tests the real image's first boot, migration, administrator
  signup/CSRF/dashboard redirect and restart with a temporary volume before publishing.
- Uses Wizarr's supported `APP_VERSION=dev` label. The exact source commit remains
  available in the image's `org.opencontainers.image.revision` label and commit tag.
- Uses GitHub's automatically supplied `GITHUB_TOKEN` with `packages: write`.
  No personal token or Unraid credentials are needed for the build.
- Publishes `ghcr.io/chiefgeekofficer/wizarr:emby-connect-dev` and a full-commit tag.
  Each successful run provides an **unraid-stack** artifact with the exact image
  digest in `compose.yaml`; use that file when you want a fixed pilot version.
- New forks start with Actions disabled. Enabling Actions is a separate repository
  setting that also enables inherited workflows; review that choice first.
  If enabling after this commit, push a subsequent change to the feature branch to
  trigger its build. The manual Run workflow UI requires the workflow on the
  default branch; no merge to main is necessary for push-triggered builds.
- New GHCR packages may initially be private even when the repository is public.
  For a token-free pull, make the **wizarr** container package public in its package
  settings, then verify an anonymous pull. The image contains public source code,
  not your Wizarr data. If keeping it private, configure registry authentication
  on Unraid separately; never paste a token into a public stack or repository.

## Update and roll back the test stack

After a successful new build, use the stack's pull/update action, then Compose Up.
From the stack directory the equivalent commands are:

```sh
docker compose pull
docker compose up -d
docker compose logs --tail=100 wizarr
```

Restart alone does not replace an image. A digest-pinned stack stays on that exact
build until its `image:` is changed. Record the current digest and back up the
test appdata before updating. To roll back, restore the previous image reference
and use Compose Up, subject to the database compatibility rules in the
[migration/rollback guide](https://github.com/ChiefGeekOfficer/wizarr/blob/codex/emby-connect-onboarding/docs/using-wizarr/emby-connect.md#rollback).
Do not automatically downgrade a migrated database or revert Connect invitations
to older code. Stopping this separate test stack leaves existing Wizarr running.

If you installed the initial `d4c3d006` image and hit a 500 after creating the
administrator, pull the updated development image and recreate the container.
The account was saved; keep the existing appdata and sign in normally. The original
image supplied a custom version label that the update checker could not parse.
As a temporary workaround on that image, set `APP_VERSION: dev` under the stack's
`environment` section and use Compose Up. No database reset or migration is needed
for this fix.

Source references: [GitHub container registry](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry),
[Compose Manager](https://github.com/mstrhakr/compose_plugin).

## Reviewing the compact invitation list

The development image opens Invitations on **Active**. **Used**, **Expired** and
**All** retain invitation history without deleting anything. Expiration takes
precedence over usage; reusable links stay Active after use until they expire.

Search matches invitation codes and recipient usernames (including unfinished
Emby setups). Counts reflect the current search and server selection. Pagination,
creation and deletion preserve those filters. **Details** expands libraries,
recipients, creation date, access duration and Emby account mode within a row.
Unfinished Emby setups show **Setup pending** or **Setup needs help**.

This display change needs no database migration. Review it in the development
stack before deliberately promoting its tested image to `stable`.

### Layout and support banner

Invitations use two columns on desktop, three on wide screens and one on phones.
A single invitation occupies one column; expanding details does not stretch its
neighbors. The status/search filters are unchanged.

To reclaim the footer space, open **Settings → General → Display**, check
**Hide support banner**, and choose **Save Settings**. The page refreshes to apply
the choice, which persists in Wizarr's existing database. Uncheck it to restore
the banner. This is a fork setting; no container variable or data migration is
needed. Existing installations keep the banner until this option is selected.

## Optional invitation email

The development image includes private recipient labels/notes and targeted SMTP
invitation delivery. After updating the dev stack, configure **Settings →
Invitation email**, including your externally reachable Wizarr URL. Email remains
disabled until configured; no SMTP credentials belong in the Compose file. See
[recipient notes, delivery states and rollback](../../docs/using-wizarr/invitation-email.md).
The image migration adds nullable fields and a consumed-send-key table. Back up
appdata and secrets before updating; restoring only an older image is not the
recommended rollback. This development update does not promote `stable`.

## Library selection on newly added servers

The development build also fixes unchecked libraries being enabled again after
adding a server and rescanning. The complete scanned inventory is now saved,
including disabled rows. Select at least one library before saving a scanned
server; an empty Plex permission set fails before making a Plex invitation.

If a server was added with the affected version, edit it after updating, scan,
reselect the intended libraries, and save. Previously lost checkbox choices cannot
be recovered automatically. Check older invitations separately: explicit saved
invitation grants and permissions already applied to media users are not rewritten.

## Plex device identity across updates

The image now persists its Plex client ID beside the database, so replacing the
container retains it. Production and dev must keep separate appdata. The dev
stack names its device `Wizarr Dev`; existing stacks can add
`PLEXAPI_HEADER_DEVICE_NAME: Wizarr Dev` for that label. When cloning production
data, preserve/exclude the identity file so dev does not inherit production's ID.
See [Plex identity, backups and rollback](../../docs/using-wizarr/plex-identity.md).
