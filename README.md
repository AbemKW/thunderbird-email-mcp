# thunderbird-email-mcp

Email + calendar MCP for Ubuntu/Linux, mirroring the tool interface of
Kerod's Windows `email-mcp` (classic Outlook COM), with Thunderbird
OAuth as the account-authorization door and IMAP/SMTP XOAUTH2 as the
engine. Built to run on a VPS (Omnis home) and on Alfred's VM.

Status: Phase 0/1 implemented and DSU proven live Dec 22, 2026
(consent passed, inbox queried from VPS). Gmail provider implemented:
own Google Cloud OAuth client (`client_secret.json` 0600), paste-back
sign-in, Fernet-encrypted token store, IMAP/SMTP XOAUTH2, SPECIAL-USE
label resolution. See docs/GMAIL.md. Calendar is a Phase 3 stub.

## Why not just run Thunderbird headless and read its maildir?

Two candidate engines:

1. **Token engine (chosen)**: Abem signs in once through Thunderbird's
   public OAuth client (or Thunderbird itself), we store the refresh
   token in a 0600 file / keyring, and the MCP speaks IMAP
   (`outlook.office365.com:993`, XOAUTH2) + SMTP
   (`smtp.office365.com:587`, XOAUTH2) directly via `imaplib`/`smtplib`.
   No GUI, no profile scraping, deterministic.
2. **Maildir engine (fallback)**: Thunderbird with a persistent profile
   under Xvfb syncs mail; MCP parses mbox/maildir + `.msf` indexes.
   Fragile: profile lock, GUI prompts on token expiry, index drift,
   send still needs SMTP. Only if IMAP is disabled on the mailbox but
   Graph account type in Thunderbird works.

Calendar: Microsoft 365 has no CalDAV. EWS dies Oct 2026–Apr 2027.
Thunderbird Graph calendar is arriving in Release channel (159+
detects Graph calendars; ESR 153 has no Graph). Calendar tools are
therefore Phase 3: either Graph API with the same refresh token
(scopes permitting — Thunderbird client consent may not include
Calendars.ReadWrite) or read Thunderbird's local calendar storage.
Do not build on EWS.

## Tools (mirror email-mcp)

list_accounts, query_emails, read_email, send_email, draft_email,
edit_draft, delete_draft, list_drafts, reply_email, forward_email,
download_attachments, force_sync (no-op/token refresh), mark_as_read,
list_calendar, create_calendar_event, update_calendar_event,
delete_calendar_event. Account parameter required for sends, same
anti-footgun rule as email-mcp.

IDs: IMAP UID + folder + account encoded as opaque entry_id
(base64 JSON), replacing Outlook EntryID.

## Quick start

```
uvx --from git+https://github.com/AbemKW/thunderbird-email-mcp tb-email --help
# Phase 0 consent test (auth-code default; --flow device-code also works)
tb-email auth login --account Abem.Woldesenbet@trojans.dsu.edu
# Own Azure app registration instead of Thunderbird's public client ID:
#   tb-email auth login --account ... --client-id <your-app-id>
#   (or TB_EMAIL_CLIENT_ID env; default prints a warning)
# Gmail (own Google client, paste-back; setup in docs/GMAIL.md)
tb-email auth login --account towlyapp@gmail.com --provider gmail
tb-email mcp   # stdio MCP server
```

See docs/PLAN.md for phases, gotchas, and the DSU consent test.
