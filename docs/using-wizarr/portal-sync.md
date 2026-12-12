# Sync access from Emby to Jellyfin

The account portal can add matching library access, downloads and live TV to an existing Jellyfin account. A user starts each sync and reviews the proposed changes. Emby stays unchanged. There is no scheduled sync, account creation, deletion or automatic removal of previously granted access.

## Enable a server pair

1. In Wizarr, refresh both servers’ users and libraries. Check that the same library name means the same content on both servers. Leave sensitive Jellyfin libraries disabled in Wizarr.
2. Explicitly link the person's accounts in Wizarr, or use accounts already linked by invitation. Both accounts must have the same email address and portal approval. Link them before approving portal access. Changing an account's identity requires fresh approval.
3. Find each numeric **Server ID** under **Users → User Details → Self-service portal**.
4. Set the `PORTAL_SYNC_PAIRS` environment variable and restart Wizarr. Put the Emby server ID first and the Jellyfin server ID second. For Emby server 1 and Jellyfin server 2, the Compose setting is:

   ```yaml
   environment:
     PORTAL_SYNC_PAIRS: "1:2"
   ```

   For separate pairs use a comma-separated value such as `1:2,3:4`. Leave the variable empty to turn off access sync. If multiple pairs match one person's approved accounts, the portal hides sync to avoid updating the wrong server.

**Review the scope before enabling a pair.** Every eligible user on that pair can add access from Emby even if a Jellyfin administrator previously withheld it. Enable this feature only where Emby is an appropriate source of access decisions. To withdraw access, disable sync for the pair or remove the source permission, then revoke the grant in Jellyfin.

## What gets copied

- An Emby library must have a unique, exact name match on Jellyfin. The Jellyfin library must also be enabled in Wizarr with its current ID and name. Ambiguous names and unmatched libraries are skipped. Even when Emby allows all libraries, the portal adds only individual matches.
- Downloads and live TV require permission on Emby and the corresponding setting enabled for the Jellyfin server in Wizarr.
- The portal preserves existing Jellyfin grants, parental controls, remote access and other policy settings. It skips administrators, disabled and expired users, LDAP accounts and Emby Connect guests.

## Review and apply

Open `/account/` and sign in with the emailed link. Under **Sync access**, choose **Preview changes**. Review the server names and proposed additions, then choose **Apply changes to Jellyfin**. A preview expires after five minutes. Wizarr rechecks live access before applying. If the policy changes or either server is unavailable, request a new preview. The portal's library list reflects the last Wizarr user refresh.

## Set local passwords

Password changes work independently of `PORTAL_SYNC_PAIRS`. Under **Media password**, select **Change password**, choose one or more eligible accounts and enter a new password of 12 to 128 characters. The portal sends the password separately to each selected server without saving it. Use HTTPS or a trusted private connection between Wizarr and each server.

Check each result. If one update fails, a successful change on another server remains in effect. Retry only the affected server. Your Emby Connect login stays unchanged. Changing a password directly in a media app does not update the other server.
