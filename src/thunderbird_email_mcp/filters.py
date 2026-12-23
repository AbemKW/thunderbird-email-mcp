"""Mongo-style filter (email-mcp subset) -> IMAP SEARCH + client check.

Supported: $and/$or, fields from/to/subject/body with $contains,
unread/read booleans, has_attachments. Unknown operators raise, never
silently match everything.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone


def parse_received(value) -> datetime:
    """ISO datetime with offset -> aware UTC datetime.

    A time with no offset is rejected, never read as UTC: that
    silently shifts the window by the caller's local offset
    (six hours for America/Chicago)."""
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        raise ValueError(
            f"received time needs a UTC offset (e.g. ...Z or "
            f"...+00:00): {value!r}")
    return dt.astimezone(timezone.utc)


def _received_bound(key: str, val) -> tuple[datetime, str]:
    """(bound, operator) for received_after/before; wrong-direction
    or unknown operators raise instead of being treated as a start."""
    allowed = {"received_after": ("$gt", "$gte"),
               "received_before": ("$lt", "$lte")}[key]
    if isinstance(val, dict):
        ops = [k for k in val if k in ("$gt", "$gte", "$lt", "$lte")]
        if len(val) != 1 or len(ops) != 1 or ops[0] not in allowed:
            raise ValueError(
                f"unsupported operator for {key}: {val!r} "
                f"(use plain value or {'/'.join(allowed)})")
        return parse_received(val[ops[0]]), ops[0]
    return parse_received(val), allowed[0]


def _imap_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def to_imap_search(flt: dict | None) -> list[str]:
    if not flt:
        return ["ALL"]
    terms: list[str] = []
    for key, val in flt.items():
        if key == "$and":
            for sub in val:
                terms += to_imap_search(sub)
        elif key == "$or":
            subs = [to_imap_search(s) for s in val]
            if len(subs) == 1:
                terms += subs[0]
            elif subs:
                # IMAP OR takes exactly two search-keys; a branch
                # with several terms must be parenthesised or its
                # grouping is lost (extra terms AND with the rest).
                def grouped(t):
                    return t if len(t) <= 2 else ["(" + " ".join(t) + ")"]
                expr = grouped(subs[-1])
                for s in reversed(subs[:-1]):
                    expr = ["OR"] + grouped(s) + expr
                terms += expr
        elif key in ("from", "to", "subject", "body"):
            needle = val.get("$contains") if isinstance(val, dict) else val
            if needle is None:
                raise ValueError(f"unsupported filter for {key}: {val!r}")
            terms += [key.upper(), _imap_quote(str(needle))]
        elif key == "unread":
            terms.append("UNSEEN" if val else "SEEN")
        elif key == "read":
            terms.append("SEEN" if val else "UNSEEN")
        elif key in ("received_after", "received_before"):
            # SINCE/BEFORE are whole-day; search a day wide, then
            # matches_client filters exactly on INTERNALDATE.
            dt, _op = _received_bound(key, val)
            if key == "received_after":
                terms += ["SINCE", (dt - timedelta(days=1))
                          .strftime("%d-%b-%Y")]
            else:
                # Two days wide: a message stamped ahead of UTC
                # (INTERNALDATE zone) can fall outside a one-day
                # BEFORE window; matches_client filters exactly.
                terms += ["BEFORE", (dt + timedelta(days=2))
                          .strftime("%d-%b-%Y")]
        elif key == "has_attachments":
            pass  # client-side only; IMAP has no standard search key
        else:
            raise ValueError(f"unsupported filter field: {key}")
    return terms or ["ALL"]


def matches_client(flt: dict | None, msg: dict) -> bool:
    """Client-side check for fields IMAP search cannot express."""
    if not flt:
        return True
    for key, val in flt.items():
        if key == "$and":
            if not all(matches_client(s, msg) for s in val):
                return False
        elif key == "$or":
            if not any(matches_client(s, msg) for s in val):
                return False
        elif key in ("received_after", "received_before"):
            raw = msg.get("received")
            if not raw:
                return False
            when = parse_received(raw)
            bound, op = _received_bound(key, val)
            ok = {"$gt": when > bound, "$gte": when >= bound,
                  "$lt": when < bound, "$lte": when <= bound}[op]
            if not ok:
                return False
        elif key == "has_attachments":
            if bool(msg.get("has_attachments")) != bool(val):
                return False
        elif key in ("from", "to", "subject"):
            needle = val.get("$contains") if isinstance(val, dict) else val
            if needle and str(needle).lower() not in \
                    str(msg.get(key, "")).lower():
                return False
    return True


def safe_filename(name: str) -> str:
    name = re.sub(r"[/\\:\x00-\x1f]", "_", name or "attachment")
    name = name.strip(". ") or "attachment"
    return name[:180]
