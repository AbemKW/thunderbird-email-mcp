"""Send: Microsoft Graph sendMail for m365, SMTP XOAUTH2 for Gmail.

Account required by callers, no default. DSU's tenant disables SMTP
client authentication (535 SmtpClientAuthentication is disabled), so
m365 sends must not use SMTP; Graph Mail.Send is the route there.
"""
from __future__ import annotations

import base64
import mimetypes
import smtplib
import time
from email.message import EmailMessage
from email.utils import getaddresses
from pathlib import Path

import httpx

from . import auth
from .config import Account

GRAPH_SENDMAIL_URL = "https://graph.microsoft.com/v1.0/me/sendMail"


def child_thread_index(parent_b64: str) -> str:
    """Extend an Exchange Thread-Index for a reply.

    The first 22 bytes are the conversation id; each reply appends a
    5-byte child block. Any unique suffix keeps the grouping prefix,
    so derive it from the current time. Returns "" for input that is
    not a plausible Thread-Index.
    """
    try:
        parent = base64.b64decode("".join((parent_b64 or "").split()),
                                  validate=True)
    except Exception:
        return ""
    if len(parent) < 22 or (len(parent) - 22) % 5:
        return ""
    suffix = int(time.time() * 10_000_000).to_bytes(8, "big")[-5:]
    return base64.b64encode(parent + suffix).decode()


def build_message(account: Account, *, to: str, subject: str, body: str,
                  cc: str = "", attachments: list[str] | None = None,
                  in_reply_to: str = "", references: str = "",
                  thread_index: str = "",
                  thread_topic: str = "") -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = account.name
    msg["To"] = to
    if cc:
        msg["Cc"] = cc
    msg["Subject"] = subject
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
    if references:
        msg["References"] = references
    if thread_index:
        msg["Thread-Index"] = thread_index
    if thread_topic:
        msg["Thread-Topic"] = thread_topic
    msg.set_content(body)
    for path in attachments or []:
        p = Path(path)
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype,
                           subtype=subtype, filename=p.name)
    return msg


def _recipients(header: str | None) -> list[dict]:
    out = []
    for name, addr in getaddresses([header or ""]):
        if addr:
            email = {"address": addr}
            if name:
                email["name"] = name
            out.append({"emailAddress": email})
    return out


def _graph_payload(msg: EmailMessage) -> dict:
    body_part = msg.get_body(preferencelist=("plain",))
    body = body_part.get_content() if body_part is not None else ""
    message = {
        "subject": str(msg["Subject"] or ""),
        "body": {"contentType": "Text", "content": body},
        "toRecipients": _recipients(msg["To"]),
    }
    cc = _recipients(msg["Cc"])
    if cc:
        message["ccRecipients"] = cc
    attachments = []
    for part in msg.iter_attachments():
        payload = part.get_payload(decode=True) or b""
        attachments.append({
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": part.get_filename() or "attachment",
            "contentType": part.get_content_type(),
            "contentBytes": base64.b64encode(payload).decode(),
        })
    if attachments:
        message["attachments"] = attachments
    return {"message": message, "saveToSentItems": True}


def _send_graph(account: Account, msg: EmailMessage) -> dict:
    """Graph sendMail, Mail.Send only.

    Plain sends use the JSON form. A threaded reply cannot: JSON
    internetMessageHeaders accepts only x- custom headers, so
    In-Reply-To/References would be dropped and the reply would land
    as a new conversation (2026-12-22 Bryon reply). The MIME form
    (Content-Type text/plain, base64 body) carries the full headers,
    including Thread-Index, under the same Mail.Send consent -- no
    Graph read scope, no admin consent. Graph saves it to Sent Items
    either way.
    """
    token = auth.access_token(account, resource="graph")
    headers = {"Authorization": f"Bearer {token}"}
    if msg["In-Reply-To"] or msg["References"] or msg["Thread-Index"]:
        headers["Content-Type"] = "text/plain"
        resp = httpx.post(
            GRAPH_SENDMAIL_URL,
            content=base64.b64encode(msg.as_bytes()),
            timeout=60, headers=headers)
        via = "graph-mime"
    else:
        resp = httpx.post(GRAPH_SENDMAIL_URL, json=_graph_payload(msg),
                          timeout=60, headers=headers)
        via = "graph"
    if resp.status_code not in (200, 202):
        raise RuntimeError(
            f"Graph sendMail failed {resp.status_code}: {resp.text[:500]}")
    return {"ok": True, "from": account.name, "to": msg["To"],
            "subject": msg["Subject"], "via": via}


def _send_smtp(account: Account, msg: EmailMessage) -> dict:
    token = auth.access_token(account)
    auth_str = base64.b64encode(
        auth.xoauth2_string(account.name, token)).decode()
    with smtplib.SMTP(account.smtp_host, account.smtp_port, timeout=60) as s:
        s.ehlo()
        s.starttls()
        s.ehlo()
        code, resp = s.docmd("AUTH", "XOAUTH2 " + auth_str)
        if code != 235:
            raise RuntimeError(f"SMTP XOAUTH2 auth failed {code}: "
                               f"{resp!r}; SMTP.Send scope may be missing")
        refused = s.send_message(msg)
    if refused:
        raise RuntimeError(f"recipients refused: {refused}")
    return {"ok": True, "from": account.name, "to": msg["To"],
            "subject": msg["Subject"], "via": "smtp"}


def send_message(account: Account, msg: EmailMessage) -> dict:
    if account.provider == "gmail":
        return _send_smtp(account, msg)
    return _send_graph(account, msg)


def send(account: Account, **kw) -> dict:
    return send_message(account, build_message(account, **kw))
