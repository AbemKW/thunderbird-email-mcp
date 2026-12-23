"""stdio MCP server exposing the email-mcp-mirroring tools."""
from __future__ import annotations

import json

from mcp.server.fastmcp import FastMCP

from . import tools as t

mcp = FastMCP("thunderbird-email")


def _json(fn, **kw) -> str:
    try:
        return json.dumps(fn(**kw), default=str)
    except Exception as exc:  # surface plainly to the calling agent
        return json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"})


@mcp.tool()
def list_accounts() -> str:
    """List configured accounts and sign-in state."""
    return _json(t.list_accounts)


@mcp.tool()
def query_emails(filter: str = "", limit: int = 20, account: str = "",
                 folder: str = "INBOX",
                 order_by: str = "received_desc") -> str:
    """Query mail with a Mongo-style JSON filter, e.g.
    {"$and":[{"from":{"$contains":"@kyros.com"}},{"unread":true}]}"""
    return _json(t.query_emails, filter=filter or None, limit=limit,
                 account=account or None, folder=folder, order_by=order_by)


@mcp.tool()
def sweep_emails(received_after: str, account: str = "",
                 limit_per_folder: int = 0) -> str:
    """Sweep every folder (Gmail: All Mail+Spam+Trash) for mail received
    after an ISO timestamp, bodies included, per-account/folder status.
    Read-only; never marks mail read."""
    return _json(t.sweep_emails, received_after=received_after,
                 account=account or None,
                 limit_per_folder=limit_per_folder)


@mcp.tool()
def read_email(entry_id: str, account: str = "") -> str:
    """Read full body + attachment list for one message."""
    return _json(t.read_email, entry_id=entry_id, account=account or None)


@mcp.tool()
def send_email(to: str, subject: str, body: str, account: str,
               cc: str = "", attachments: list[str] | None = None) -> str:
    """Send mail. Account is REQUIRED (no default sending account)."""
    return _json(t.send_email, to=to, subject=subject, body=body,
                 account=account, cc=cc, attachments=attachments)


@mcp.tool()
def draft_email(to: str, subject: str, body: str, account: str,
                cc: str = "", attachments: list[str] | None = None) -> str:
    """Save a draft. Account is REQUIRED."""
    return _json(t.draft_email, to=to, subject=subject, body=body,
                 account=account, cc=cc, attachments=attachments)


@mcp.tool()
def edit_draft(entry_id: str, account: str = "", to: str = "",
               subject: str = "", body: str = "", cc: str = "") -> str:
    """Replace a draft (append new + delete old)."""
    fields = {k: v for k, v in
              {"to": to, "subject": subject, "body": body, "cc": cc}.items()
              if v}
    return _json(t.edit_draft, entry_id=entry_id,
                 account=account or None, **fields)


@mcp.tool()
def delete_draft(entry_id: str, account: str = "") -> str:
    """Move a draft to Trash."""
    return _json(t.delete_draft, entry_id=entry_id, account=account or None)


@mcp.tool()
def list_drafts(account: str = "", limit: int = 20) -> str:
    """List drafts, newest first."""
    return _json(t.list_drafts, account=account or None, limit=limit)


@mcp.tool()
def reply_email(entry_id: str, body: str, account: str, cc: str = "",
                attachments: list[str] | None = None,
                reply_all: bool = False, send: bool = True) -> str:
    """Reply with threading headers. Account is REQUIRED."""
    return _json(t.reply_email, entry_id=entry_id, body=body,
                 account=account, cc=cc, attachments=attachments,
                 reply_all=reply_all, send=send)


@mcp.tool()
def forward_email(entry_id: str, to: str, account: str, body: str = "",
                  cc: str = "") -> str:
    """Forward a message. Account is REQUIRED."""
    return _json(t.forward_email, entry_id=entry_id, to=to,
                 account=account, body=body, cc=cc)


@mcp.tool()
def download_attachments(entry_id: str, account: str = "",
                         out_dir: str = "") -> str:
    """Save attachments to disk (filenames sanitized)."""
    return _json(t.download_attachments, entry_id=entry_id,
                 account=account or None, out_dir=out_dir)


@mcp.tool()
def force_sync(account: str = "") -> str:
    """Force token refresh + IMAP login check."""
    return _json(t.force_sync, account=account or None)


@mcp.tool()
def mark_as_read(entry_id: str, account: str = "", read: bool = True) -> str:
    """Flip read/unread state."""
    return _json(t.mark_as_read, entry_id=entry_id,
                 account=account or None, read=read)


@mcp.tool()
def list_calendar(account: str = "") -> str:
    """Phase 3 stub: Graph calendar. See docs/PLAN.md."""
    return _json(t.list_calendar)


@mcp.tool()
def create_calendar_event(account: str = "", title: str = "") -> str:
    """Phase 3 stub."""
    return _json(t.create_calendar_event)


@mcp.tool()
def update_calendar_event(entry_id: str = "") -> str:
    """Phase 3 stub."""
    return _json(t.update_calendar_event)


@mcp.tool()
def delete_calendar_event(entry_id: str = "") -> str:
    """Phase 3 stub."""
    return _json(t.delete_calendar_event)


def run() -> None:
    mcp.run()  # stdio
