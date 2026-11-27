# Email notifications: open questions for the user

These go with `docs/design/email-notification-design.md`. Each question has a recommended default (used if you do not answer) and what
that default means for you.

1. **Microsoft 365 transport.** Should Microsoft 365 / Exchange Online use **Microsoft Graph with an app registration** only, or
   also SMTP with OAuth2 (XOAUTH2)?
   *Default:* Graph only. Plain SMTP covers on-prem Exchange and any other server.
   *Consequence:* someone with Entra admin rights must register an app, grant the Mail.Send application permission and scope it to
   one sender mailbox. Basic SMTP login to Microsoft 365 is disabled by default from the end of December 2026, so it is not a
   long-term option.

2. **What should IMAP do?** You mentioned "SMTP/IMAP servers". IMAP cannot send mail.
   *Default:* no IMAP in 0.15.0. Sending uses SMTP or Graph, and Graph already keeps a copy in Sent Items.
   *Consequence:* there is no "copy to Sent folder" for plain SMTP and no acknowledge-by-reply. Ack-by-reply needs an
   acknowledge/silence feature first, so it would be its own cycle if you want it.

3. **Email pacing.** Each email destination sends at most one email per minute. Everything that happens in between goes into the
   next email, and nothing is dropped.
   *Default:* 60 s for every severity, adjustable per destination (0 = no wait).
   *Consequence:* during a storm, a critical event can reach the mailbox up to 60 s later than it reaches Teams or Telegram.
   *Alternative:* critical events skip the wait, at the cost of more emails in a storm.

4. **Test environment approvals.**
   (a) May we run a Mailpit mail catcher, a throwaway namespace and scratch release in the k3s cluster, then delete them?
   (b) May we later configure one email destination on the production lab 192.0.2.159 and send a test email?
   *Default:* no to both until you say yes.
   *Consequence:* without (a), email is only unit-tested. Without (b), it is never proven against a real server.

5. **Real mail server for verification.** Which server should the lab and the cluster send through?
   *Options:* on-prem Exchange (a relay connector that allows 192.0.2.159 and the k3s node 192.0.2.105, or an account on port 587),
   Microsoft 365 (tenant, app and sender), or another SMTP provider. Please type any password or client secret into the UI
   yourself, never into chat.
   *Default:* none. Real-server testing waits for you.
   *Consequence:* nothing is checked in Outlook or Gmail until a server is named.

6. **Lab upgrade.**
   *Default:* upgrade the lab from 0.14.0 to 0.15.0 in a window you choose. The restart takes up to about 2 minutes, and
   monitoring and alerts stop during it.
   *Consequence:* the upgrade also brings the 0.14.1 light/dark theme, which the lab does not have yet. Rolling back requires
   removing any email destination first; otherwise 0.14.0 switches all notifications off.

7. **Links back to the app.** The lab has no "StreamInsight address for links" set, so its emails would have no
   "Open in StreamInsight" button or input links.
   *Default:* leave it empty.
   *Consequence:* emails show no links. Tell us the address operators use (for example `http://<lab address>`) if you want them.

8. **Footer text.** Do you want a free-text footer note in emails, such as a NOC phone number or a runbook link?
   *Default:* no custom text; the standard footer only (time zone, server, destination name, "replies are not read").
   *Consequence:* none now. A note field of up to 300 characters can be added later.

## Decisions (user, 2026-11-18)

1. Microsoft 365: user had no preference, "take the approach which works for most cases" → Graph only (M365) plus plain SMTP (on-prem Exchange receive connector and any SMTP server). No SMTP XOAUTH2, no EWS.
2. IMAP: nothing in 0.15.0.
3. Pacing: 60 s per destination for all severities (no critical bypass).
4a. Mailpit throwaway catcher in the cluster: approved (temporary namespace, removed afterwards).
4b. One test email destination on the lab 192.0.2.159 pointing at it: approved (removed after verification).
5-8. Defaults accepted by omission: user enters real credentials themselves; upgrade the lab now (user asked for it); no app link address; no custom footer.
The lab update itself was requested by the user in chat (overrides the CLAUDE.md read-only rule for this one upgrade; backup and rollback first).
