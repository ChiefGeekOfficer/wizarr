# Seerr requests in the Member Hub

Use a single Seerr instance when Plex, Emby and Jellyfin share a catalog and download services. Seerr keeps its current scanner, Radarr and Sonarr connections, approvals, quotas and history. Availability refers to the shared library. A member's actual playback access still depends on their media server permissions.

## Configure the main instance

1. Set up [portal access](account-portal.md) first. If a person uses multiple addresses, review shared sign-in before linking their Seerr account. A member should have one approved portal identity and one regular Seerr account.
2. Open **Settings → Seerr requests** in Wizarr or visit `/admin/seerr`. Enter the main Seerr base URL as reachable from Wizarr, including any reverse proxy prefix. Omit `/api/v1`. Use HTTPS or a trusted private network. Enter the API key from Seerr's **Settings → General**. Wizarr stores the key encrypted. Keep your Wizarr secret and database backed up together.
3. Save the connection. You can keep discovery hidden while linking existing accounts. **Check connection** verifies that Wizarr can read Seerr's settings.
4. Under **Portal members**, choose **Find in Seerr**. Search by another address or username if necessary. Verify who owns the matching account before selecting **Link account**. This preserves that member's existing Seerr history, permissions and quotas. Members with Seerr administration or management privileges need a separate regular account.
5. Optionally allow first-use creation. Review Seerr's default request permissions and quotas first. A member without a matching account can select **Activate requests** to create a local Seerr account using their primary contact. A possible match requires admin review. Opening the page alone creates nothing.
6. Enable **Show Discover & Request in the Hub**, save and use **Check link** on a regular member. Verify that their existing requests appear under **My requests**.

## Direct Seerr access

In **Settings → Seerr requests**, enter the **Public Seerr URL** that members can open in a browser, for example `https://requests.example.org`. This is independent of the internal base URL. Leave it empty to hide **Open Seerr**. When discovery is enabled, the shortcut opens a new tab and Seerr handles sign-in. No login token or API key is passed in the URL.

Plex members can continue signing in with Plex when enabled on the main Seerr instance. For email sign-in, enable **Local Sign-In** in Seerr and optionally allow members to reset their local Seerr password in Wizarr. Members can then open **Seerr sign-in & password** in the Hub. Newly provisioned members can activate requests there and set their own password.

This opt-in gives every approved shared sign-in reset access when the linked regular Seerr account's email matches one of the approved mailboxes. Review those addresses before enabling it. A remembered browser must verify again. Wizarr uses the Seerr administration API to replace only the linked local password. It does not store that password or change any media server credentials. Disabling resets or unlinking a user does not revoke direct access in Seerr.

## Using the Hub

Members sign in to Wizarr using their approved mailbox. They can browse trending titles, search by name, open a title for details and request a movie or selected seasons. The Hub shows remaining allowances when Seerr sets a limit. Requests use Seerr's standard quality profile. Seerr handles approval and fulfillment. If a submission times out, check **My requests** before trying again.

The Hub uses the Seerr v3 API. The browser loads artwork from TMDB and opens trailers on YouTube. The Seerr API key stays on the Wizarr server. Member requests require a verified, non-administrative Seerr identity. If a proxy drops the delegated user header, link verification will fail.

## Changes and recovery

- If account approvals, merges or contact addresses change, review shared sign-in first. Remove any stale mapping and link the same Seerr member again. Removing the mapping does not delete the Seerr user or requests.
- To change Seerr servers, remove existing links and provide the new server's API key. Numeric user IDs are specific to each instance.
- To restore the previous Hub shortcuts, turn off discovery and save. Existing per-server companion integrations, invitation steps and other Seerr instances remain unchanged. Review those separately if you stop using a server.
