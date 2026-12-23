"""IMAP XOAUTH2 engine: query/read/drafts/mark/attachments."""
from __future__ import annotations

import email
import html
import imaplib
import re
from datetime import timezone
from email.header import decode_header
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from . import auth
from .config import Account
from .filters import matches_client, safe_filename, to_imap_search
from .ids import decode_entry_id, encode_entry_id

SPECIAL_USE = {"drafts": "\\Drafts", "sent": "\\Sent",
               "trash": "\\Trash", "junk": "\\Junk", "inbox": "\\Inbox",
               # Gmail labels via SPECIAL-USE (RFC 6154); names like
               # "[Gmail]/Sent Mail" are localized, never hardcode.
               "all": "\\All", "important": "\\Important",
               "starred": "\\Flagged", "flagged": "\\Flagged"}


def connect(account: Account) -> imaplib.IMAP4_SSL:
    token = auth.access_token(account)
    # Timeout: a stalled server must not hang the run.
    conn = imaplib.IMAP4_SSL(account.imap_host, account.imap_port,
                             timeout=60)
    conn.authenticate("XOAUTH2",
                      lambda _: auth.xoauth2_string(account.name, token))
    return conn


def quote_mailbox(name: str) -> str:
    """IMAP quoted-string for a mailbox name (spaces, brackets)."""
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _parse_internaldate(meta: bytes) -> str:
    m = re.search(rb'INTERNALDATE "([^"]+)"', meta or b"")
    if not m:
        return ""
    try:
        dt = parsedate_to_datetime(m.group(1).decode())
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _decode(value: str | None) -> str:
    if not value:
        return ""
    parts = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            try:
                parts.append(chunk.decode(charset or "utf-8", "replace"))
            except (LookupError, UnicodeError):
                parts.append(chunk.decode("utf-8", "replace"))
        else:
            parts.append(chunk)
    return "".join(parts)


_LIST_RE = re.compile(
    r'^\(([^)]*)\)\s+(?:"((?:\\.|[^"])*)"|(NIL))\s+'
    r'(?:"((?:\\.|[^"])*)"|(\S+))\s*$')


def _unescape_quoted(text: str) -> str:
    return text.replace('\\"', '"').replace("\\\\", "\\")


def list_folders_detailed(conn) -> tuple[list[dict], list[str]]:
    """(folders, unparsable LIST lines). A failed LIST or an empty
    mailbox raises: both used to look like an empty mailbox with
    status ok, silently losing every message in it. Handles
    unquoted names, NIL delimiters and escaped quotes in names."""
    typ, data = conn.list()
    if typ != "OK":
        raise RuntimeError(f"LIST failed: {typ} {data!r}")
    folders, bad = [], []
    for line in data or []:
        if line is None:
            continue
        text = line.decode("utf-8", "replace") \
            if isinstance(line, bytes) else str(line)
        m = _LIST_RE.match(text.strip())
        if not m:
            bad.append(text)
            continue
        flags = m.group(1)
        name = _unescape_quoted(m.group(4)) if m.group(4) is not None \
            else m.group(5)
        folders.append({"name": name, "flags": flags.split()})
    if not folders and not bad:
        raise RuntimeError("LIST returned no folders")
    return folders, bad


def list_folders(conn) -> list[dict]:
    folders, bad = list_folders_detailed(conn)
    if bad:
        raise RuntimeError(
            f"unparsable LIST line(s): {bad!r}")
    return folders


def special_folder(conn, kind: str) -> str:
    """SPECIAL-USE lookup; never hardcode localized folder names."""
    flag = SPECIAL_USE[kind]
    for f in list_folders(conn):
        if flag in f["flags"]:
            return f["name"]
    fallbacks = {"inbox": "INBOX", "drafts": "Drafts", "sent": "Sent",
                 "trash": "Trash", "junk": "Junk", "all": "[Gmail]/All Mail",
                 "important": "[Gmail]/Important",
                 "starred": "[Gmail]/Starred", "flagged": "[Gmail]/Starred"}
    return fallbacks[kind]


def resolve_folder(conn, folder: str) -> str:
    """Alias (sent/drafts/all/starred/...) -> real SPECIAL-USE name."""
    kind = folder.strip().lower()
    if kind in SPECIAL_USE:
        return special_folder(conn, kind)
    return folder


def _uidvalidity(conn) -> int | None:
    typ, data = conn.response("UIDVALIDITY")
    if data and data[0]:
        try:
            return int(data[0])
        except (TypeError, ValueError):
            return None
    return None


def _summarize(account: Account, folder: str, uid: int,
               uidvalidity, msg: Message, flags: bytes,
               received: str = "") -> dict:
    has_att = any(p.get_content_disposition() == "attachment"
                  for p in msg.walk())
    return {
        "entry_id": encode_entry_id(account.name, folder, uid, uidvalidity),
        "account": account.name, "folder": folder, "uid": uid,
        "from": _decode(msg.get("From")),
        "from_name": parseaddr(_decode(msg.get("From")))[0],
        "received": received,
        "to": _decode(msg.get("To")),
        "cc": _decode(msg.get("Cc")), "subject": _decode(msg.get("Subject")),
        "date": msg.get("Date", ""), "message_id": msg.get("Message-ID", ""),
        "unread": b"\\Seen" not in flags, "has_attachments": has_att,
    }


def query(account: Account, flt: dict | None = None, *, limit: int = 20,
          folder: str = "INBOX", order_by: str = "received_desc") -> list[dict]:
    conn = connect(account)
    try:
        folder = resolve_folder(conn, folder)
        typ, _ = conn.select(quote_mailbox(folder), readonly=True)
        if typ != "OK":
            raise RuntimeError(f"SELECT {folder!r} failed")
        validity = _uidvalidity(conn)
        typ, data = conn.uid("SEARCH", None, *to_imap_search(flt))
        uids = [int(u) for u in (data[0].split() if data and data[0] else [])]
        uids.sort(reverse=(order_by != "received_asc"))
        out = []
        for uid in uids:
            if len(out) >= limit:
                break
            typ, fetched = conn.uid(
                "FETCH", str(uid),
                "(FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM TO CC "
                "SUBJECT DATE MESSAGE-ID CONTENT-TYPE)])")
            raw, flags, received = _fetch_parts(fetched)
            if raw is None:
                raise RuntimeError(
                    f"FETCH uid {uid} in {folder!r} returned no "
                    "message (deleted since SEARCH?)")
            msg = email.message_from_bytes(raw)
            summary = _summarize(account, folder, uid, validity, msg,
                                 flags, received)
            # has_attachments from headers alone is unreliable; only
            # client-filter when the filter asks and type says multipart
            if flt and _needs_attachment_check(flt):
                summary["has_attachments"] = \
                    "multipart/mixed" in (msg.get("Content-Type") or "")
            if matches_client(flt, summary):
                out.append(summary)
        return out
    finally:
        _logout(conn)


def _needs_attachment_check(flt: dict) -> bool:
    if "has_attachments" in flt:
        return True
    return any(_needs_attachment_check(s)
               for k in ("$and", "$or") for s in flt.get(k, []))


def _fetch_parts(fetched) -> tuple[bytes | None, bytes, str]:
    raw, flags, received = None, b"", ""
    for item in fetched or []:
        if isinstance(item, tuple):
            meta, raw = item[0], item[1]
            flags = meta if isinstance(meta, bytes) else b""
            received = _parse_internaldate(flags)
    return raw, flags, received


def _select_for_entry(conn, entry: dict) -> None:
    typ, _ = conn.select(quote_mailbox(entry["folder"]))
    if typ != "OK":
        raise RuntimeError(f"SELECT {entry['folder']!r} failed")
    validity = _uidvalidity(conn)
    if entry["uidvalidity"] is not None and validity is not None \
            and int(entry["uidvalidity"]) != validity:
        raise ValueError("entry_id stale: mailbox UIDVALIDITY changed; "
                         "re-run query_emails for fresh ids")


def _fetch_message(conn, uid: int) -> tuple[Message, bytes, str]:
    typ, fetched = conn.uid("FETCH", str(uid),
                            "(FLAGS INTERNALDATE BODY.PEEK[])")
    raw, flags, received = _fetch_parts(fetched)
    if raw is None:
        raise LookupError(f"message uid {uid} not found")
    return email.message_from_bytes(raw), flags, received


class _HTMLToText(HTMLParser):
    _SKIP = {"script", "style", "head"}
    _BREAK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self._skip_tags = [], []

    def handle_starttag(self, tag, attrs):
        if tag == "body":
            # An unclosed <head> must not blank the whole body.
            self._skip_tags = [t for t in self._skip_tags
                               if t != "head"]
        if tag in self._SKIP:
            self._skip_tags.append(tag)
        elif tag in ("td", "th"):
            # Separator, or side-by-side cells run together
            # ("Amount due$12.34Jan 7").
            self.parts.append(" ")
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP:
            if tag in self._skip_tags:
                self._skip_tags.remove(tag)
        elif tag in ("td", "th"):
            self.parts.append(" ")
        elif tag in self._BREAK:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip_tags:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _HTMLToText()
    parser.feed(markup)
    text = html.unescape("".join(parser.parts))
    lines = [re.sub(r"[ \t]+", " ", ln).strip()
             for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def _part_text(part: Message) -> str:
    payload = part.get_payload(decode=True) or b""
    try:
        return payload.decode(part.get_content_charset() or "utf-8",
                              "replace")
    except (LookupError, UnicodeError):
        return payload.decode("utf-8", "replace")


def body_text(msg: Message) -> str:
    parts = list(msg.walk()) if msg.is_multipart() else [msg]
    plain = html_part = None
    for part in parts:
        if part.get_content_disposition() == "attachment":
            continue
        if part.get_content_type() == "text/plain" and plain is None:
            plain = _part_text(part)
        elif part.get_content_type() == "text/html" and html_part is None:
            html_part = _part_text(part)
    if plain and plain.strip():
        head = plain.lstrip()[:15].lower()
        if head.startswith(("<!doctype", "<html")):
            return html_to_text(plain)
        return plain
    if html_part:
        return html_to_text(html_part)
    return plain or ""


def read(account: Account, entry_id: str) -> dict:
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        _select_for_entry(conn, entry)
        msg, flags, received = _fetch_message(conn, entry["uid"])
        out = _summarize(account, entry["folder"], entry["uid"],
                         entry["uidvalidity"], msg, flags, received)
        out["body"] = body_text(msg)
        out["attachments"] = [
            {"filename": safe_filename(_decode(p.get_filename())),
             "content_type": p.get_content_type()}
            for p in msg.walk()
            if p.get_content_disposition() == "attachment"]
        out["in_reply_to"] = msg.get("In-Reply-To", "")
        out["references"] = msg.get("References", "")
        # Exchange threading headers; a reply extends Thread-Index so
        # Outlook groups it even where References alone would not.
        out["thread_index"] = "".join(
            (msg.get("Thread-Index") or "").split())
        out["thread_topic"] = _decode(msg.get("Thread-Topic"))
        return out
    finally:
        _logout(conn)


def mark_as_read(account: Account, entry_id: str, read: bool = True) -> dict:
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        _select_for_entry(conn, entry)
        conn.uid("STORE", str(entry["uid"]),
                 "+FLAGS" if read else "-FLAGS", "(\\Seen)")
        return {"ok": True, "entry_id": entry_id, "read": read}
    finally:
        _logout(conn)


def append_message(account: Account, folder_kind: str, raw: bytes,
                   flags: str = "") -> dict:
    conn = connect(account)
    try:
        folder = special_folder(conn, folder_kind)
        typ, data = conn.append(quote_mailbox(folder), flags or None, None, raw)
        if typ != "OK":
            raise RuntimeError(f"APPEND to {folder} failed: {data}")
        return {"ok": True, "folder": folder}
    finally:
        _logout(conn)


def delete_message(account: Account, entry_id: str) -> dict:
    """Move to Trash (COPY + delete + expunge), like email-mcp."""
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        trash = special_folder(conn, "trash")
        _select_for_entry(conn, entry)
        if entry["folder"] != trash:
            conn.uid("COPY", str(entry["uid"]), quote_mailbox(trash))
        conn.uid("STORE", str(entry["uid"]), "+FLAGS", "(\\Deleted)")
        conn.expunge()
        return {"ok": True, "moved_to": trash}
    finally:
        _logout(conn)


def list_drafts(account: Account, limit: int = 20) -> list[dict]:
    conn = connect(account)
    try:
        folder = special_folder(conn, "drafts")
    finally:
        _logout(conn)
    return query(account, None, limit=limit, folder=folder)


def download_attachments(account: Account, entry_id: str,
                         out_dir: str | Path) -> dict:
    entry = decode_entry_id(entry_id)
    conn = connect(account)
    try:
        _select_for_entry(conn, entry)
        msg, _, _ = _fetch_message(conn, entry["uid"])
        dest = Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        saved = []
        for part in msg.walk():
            if part.get_content_disposition() != "attachment":
                continue
            name = safe_filename(_decode(part.get_filename()))
            path = dest / name
            if dest.resolve() not in path.resolve().parents \
                    and path.resolve().parent != dest.resolve():
                raise ValueError(f"unsafe attachment name: {name}")
            path.write_bytes(part.get_payload(decode=True) or b"")
            saved.append(str(path))
        return {"ok": True, "saved": saved}
    finally:
        _logout(conn)


def _fetch_batch(conn, uids: list[int]) -> dict:
    """One FETCH for many UIDs -> {uid: (raw, flags, received)}."""
    typ, fetched = conn.uid("FETCH", ",".join(str(u) for u in uids),
                            "(UID FLAGS INTERNALDATE BODY.PEEK[])")
    out = {}
    for item in fetched or []:
        if not isinstance(item, tuple):
            continue
        meta, raw = item[0], item[1]
        flags = meta if isinstance(meta, bytes) else b""
        m = re.search(rb"UID (\d+)", flags)
        uid = int(m.group(1)) if m else (uids[0] if len(uids) == 1
                                         else None)
        if uid is not None:
            out[uid] = (raw, flags, _parse_internaldate(flags))
    return out


def sweep(account: Account, received_after: str,
          limit_per_folder: int | None = None) -> dict:
    """Every folder, one connection, readonly + BODY.PEEK (never marks
    read), bodies included. Gmail: All Mail + Spam + Trash only, to
    avoid label duplicates. Per-folder failures are reported, never
    silently dropped. Sync Issues is skipped (Outlook parity)."""
    from .filters import parse_received
    bound = parse_received(received_after)
    flt = {"received_after": bound.isoformat()}
    result = {"account": account.name, "status": "ok",
              "folders": [], "messages": []}
    conn = connect(account)
    try:
        folders, bad_lines = list_folders_detailed(conn)
        if bad_lines:
            result["status"] = "partial"
            result["errors"] = [
                f"unparsable LIST line: {line!r}" for line in bad_lines]
        if account.provider == "gmail":
            # From the LIST already fetched (special_folder would
            # re-LIST and raise on a line already reported above).
            keep = []
            labels = {"all": "All Mail", "junk": "Spam",
                      "trash": "Trash"}
            missing = []
            for kind in ("all", "junk", "trash"):
                flag = SPECIAL_USE[kind]
                name = next((f["name"] for f in folders
                             if flag in f["flags"]), None)
                if name and name not in keep:
                    keep.append(name)
                elif not name:
                    missing.append(kind)
            if "all" in missing:
                # All Mail hidden from IMAP: sweeping only Spam/Trash
                # and reporting ok would silently skip the mailbox.
                raise RuntimeError(
                    "Gmail sweep: All Mail folder missing from LIST "
                    "(hidden from IMAP?); refusing to report a "
                    "Spam/Trash-only sweep as complete")
            for kind in missing:
                result["status"] = "partial"
                result.setdefault("errors", []).append(
                    f"Gmail {labels[kind]} folder missing from LIST")
            folders = [{"name": n, "flags": []} for n in keep]
        for info in folders:
            folder = info["name"]
            if "\\Noselect" in info.get("flags", []) or \
                    "sync issues" in folder.lower():
                result["folders"].append(
                    {"folder": folder, "status": "skipped", "count": 0})
                continue
            entry = {"folder": folder, "status": "ok", "count": 0}
            try:
                typ, _ = conn.select(quote_mailbox(folder), readonly=True)
                if typ != "OK":
                    raise RuntimeError("SELECT failed")
                validity = _uidvalidity(conn)
                typ, data = conn.uid("SEARCH", None, *to_imap_search(flt))
                if typ != "OK":
                    raise RuntimeError("SEARCH failed")
                uids = [int(u) for u in
                        (data[0].split() if data and data[0] else [])]
                uids.sort(reverse=True)
                if limit_per_folder is not None \
                        and len(uids) > limit_per_folder:
                    entry["truncated"] = True
                    entry["available"] = len(uids)
                    entry["status"] = "partial"
                    result["status"] = "partial"
                    uids = uids[:limit_per_folder]
                for start in range(0, len(uids), 50):
                    batch = _fetch_batch(conn, uids[start:start + 50])
                    for uid in uids[start:start + 50]:
                        if uid not in batch:
                            entry.setdefault("errors", []).append(
                                f"uid {uid}: no body returned")
                            continue
                        raw, flags, received = batch[uid]
                        if not received:
                            entry.setdefault("errors", []).append(
                                f"uid {uid}: no INTERNALDATE; "
                                "cannot place it in the window")
                            continue
                        try:
                            msg = email.message_from_bytes(raw)
                            summary = _summarize(account, folder, uid,
                                                 validity, msg, flags,
                                                 received)
                            if not matches_client(flt, summary):
                                continue
                            summary["body"] = body_text(msg)
                        except Exception as exc:
                            entry.setdefault("errors", []).append(
                                f"uid {uid}: {type(exc).__name__}: {exc}")
                            continue
                        result["messages"].append(summary)
                        entry["count"] += 1
                if entry.get("errors"):
                    entry["status"] = "partial"
                    result["status"] = "partial"
            except Exception as exc:
                entry["status"] = "error"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                result["status"] = "partial"
            result["folders"].append(entry)
    finally:
        _logout(conn)
    result["messages"].sort(key=lambda m: m.get("received") or "",
                            reverse=True)
    return result


def _logout(conn) -> None:
    try:
        conn.logout()
    except Exception:
        pass
