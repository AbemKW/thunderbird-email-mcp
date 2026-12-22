"""SMTP XOAUTH2 send. Account required by callers, no default."""
from __future__ import annotations

import base64
import mimetypes
import smtplib
from email.message import EmailMessage
from pathlib import Path

from . import auth
from .config import Account


def build_message(account: Account, *, to: str, subject: str, body: str,
                  cc: str = "", attachments: list[str] | None = None,
                  in_reply_to: str = "", references: str = "") -> EmailMessage:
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
    msg.set_content(body)
    for path in attachments or []:
        p = Path(path)
        ctype, _ = mimetypes.guess_type(p.name)
        maintype, subtype = (ctype or "application/octet-stream").split("/", 1)
        msg.add_attachment(p.read_bytes(), maintype=maintype,
                           subtype=subtype, filename=p.name)
    return msg


def send_message(account: Account, msg: EmailMessage) -> dict:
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
            "subject": msg["Subject"]}


def send(account: Account, **kw) -> dict:
    return send_message(account, build_message(account, **kw))
