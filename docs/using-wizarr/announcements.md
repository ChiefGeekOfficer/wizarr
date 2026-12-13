# Member announcements

Use **Dashboard → Announcements** to email service notices. The feature uses **Settings → Invitation email** and the background scheduler. Send a test message from those settings to verify SMTP before your first announcement.

1. Choose **All servers** or a single server. Wizarr uses active, unexpired media accounts, including accounts without portal approval. For Plex, a verified alternate Hub address on a current approval takes precedence over the profile email. Wizarr sends one private email per distinct address, even if multiple accounts share it.
2. Write a subject and plain-text message, or use the maintenance template. Include the date, time zone, expected downtime and affected services.
3. Optionally display the message in the signed-in account portal for 24 hours, 3 days or 7 days. A server-specific notice appears only to members with an approved account on that server.
4. Choose **Review announcement**. Expand **View recipients** to check the audience. Accounts with missing or invalid email addresses are listed separately. Use **Edit announcement** to make changes.
5. Choose **Send** to queue the emails and publish any portal notice. If the audience changes before confirmation, review it again.

## Delivery reports

Open a recent announcement and select **Refresh** to check progress. You can cancel queued messages and remove a portal notice independently. Emails already submitted or in progress cannot be recalled.

The scheduler processes up to ten emails every 15 seconds. Queued messages expire after 24 hours. Wizarr checks each address again before sending and skips accounts that no longer qualify. **Accepted** means the SMTP server accepted the message. **Unconfirmed** means the connection or worker stopped before Wizarr could confirm the outcome. Check with the recipient before resending.

The admin activity log records announcement actions. The daily cleanup uses the activity log retention period for announcement text and recipient reports too. The default is 90 days.
