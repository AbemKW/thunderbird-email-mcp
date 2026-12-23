import email

from thunderbird_email_mcp import imap_client, tools
from thunderbird_email_mcp.config import Account, save_account
from thunderbird_email_mcp.filters import matches_client, to_imap_search
from thunderbird_email_mcp.imap_client import body_text, quote_mailbox


def test_quote_mailbox_spaces_and_quotes():
    assert quote_mailbox("Sent Items") == '"Sent Items"'
    assert quote_mailbox("[Gmail]/All Mail") == '"[Gmail]/All Mail"'
    assert quote_mailbox('a"b\\c') == '"a\\"b\\\\c"'


def test_received_after_search_is_day_wide():
    terms = to_imap_search({"received_after": "2026-12-16T12:00:00Z"})
    assert terms == ["SINCE", "15-Dec-2026"]


def test_received_after_client_filter_uses_internaldate():
    flt = {"received_after": "2026-12-16T12:00:00+00:00"}
    assert matches_client(flt, {"received": "2026-12-16T12:00:01+00:00"})
    assert not matches_client(flt, {"received": "2026-12-16T11:59:59+00:00"})
    assert not matches_client(flt, {"received": ""})


def test_body_text_html_fallback():
    msg = email.message_from_string(
        "From: A <a@b.c>\r\nContent-Type: text/html; charset=utf-8\r\n\r\n"
        "<html><head><style>x{}</style></head><body>"
        "<p>Total &amp; tax</p><p>$12.34</p>"
        "<script>evil()</script></body></html>")
    assert body_text(msg) == "Total & tax\n$12.34"


def test_body_text_prefers_plain():
    msg = email.message_from_string(
        "MIME-Version: 1.0\r\n"
        'Content-Type: multipart/alternative; boundary="b"\r\n\r\n'
        "--b\r\nContent-Type: text/plain\r\n\r\nplain\r\n"
        "--b\r\nContent-Type: text/html\r\n\r\n<p>html</p>\r\n--b--\r\n")
    assert body_text(msg).strip() == "plain"


class FakeConn:
    """Two folders: one with a space, one that fails SELECT."""

    def __init__(self):
        self.selected = []

    def list(self):
        return "OK", [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\HasNoChildren) "/" "Sent Items"',
            b'(\\HasNoChildren) "/" "Broken Folder"',
        ]

    def select(self, mailbox, readonly=False):
        self.selected.append((mailbox, readonly))
        if "Broken" in mailbox:
            return "NO", [b"nope"]
        return "OK", [b"1"]

    def response(self, code):
        return code, [b"99"]

    def uid(self, cmd, *args):
        if cmd == "SEARCH":
            return "OK", [b"7"]
        meta = (b'7 (FLAGS (\\Seen) INTERNALDATE '
                b'"23-Dec-2026 10:00:00 -0600" BODY[] {10}')
        raw = (b"From: Shop <s@x.y>\r\nSubject: Receipt\r\n"
               b"Content-Type: text/html\r\n\r\n<p>Paid $5</p>")
        return "OK", [(meta, raw), b")"]

    def logout(self):
        return "BYE", []


def test_sweep_reports_folder_errors_and_quotes(monkeypatch):
    monkeypatch.setattr(imap_client, "connect", lambda acct: FakeConn())
    out = imap_client.sweep(Account(name="a@dsu.edu"),
                            "2026-12-16T00:00:00Z")
    assert out["status"] == "partial"
    by_folder = {f["folder"]: f for f in out["folders"]}
    assert by_folder["Broken Folder"]["status"] == "error"
    assert by_folder["Sent Items"]["count"] == 1
    msg = out["messages"][0]
    assert msg["body"] == "Paid $5"
    assert msg["from_name"] == "Shop"
    assert msg["received"] == "2026-12-23T16:00:00+00:00"
    assert msg["account"] == "a@dsu.edu" and msg["entry_id"]


def test_sweep_emails_account_error_not_dropped(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_HOME", str(tmp_path / "tb"))
    save_account(Account(name="dead@gmail.com", provider="gmail"))

    def boom(acct, received_after, limit_per_folder=None):
        raise RuntimeError("Token has been expired or revoked")

    monkeypatch.setattr(tools.imap_client, "sweep", boom)
    out = tools.sweep_emails("2026-12-16T00:00:00Z")
    assert out["accounts"][0]["status"] == "error"
    assert "expired" in out["accounts"][0]["error"]
    assert out["messages"] == []


# --- Omnis review fixes (turn 9): silent-loss cases ---

import pytest

from thunderbird_email_mcp.filters import parse_received
from thunderbird_email_mcp.imap_client import html_to_text, list_folders


class ListConn:
    def __init__(self, typ, data):
        self._typ, self._data = typ, data

    def list(self):
        return self._typ, self._data

    def logout(self):
        return "BYE", []


def test_list_failure_is_error_not_empty_mailbox():
    with pytest.raises(RuntimeError, match="LIST failed"):
        list_folders(ListConn("NO", [b"nope"]))


def test_list_no_folders_is_error():
    with pytest.raises(RuntimeError, match="no folders"):
        list_folders(ListConn("OK", []))


def test_list_unquoted_nil_and_escaped_quote_names():
    folders = list_folders(ListConn("OK", [
        b'(\\HasNoChildren) NIL INBOX',
        b'(\\HasNoChildren) "/" "Sent Items"',
        b'(\\HasNoChildren) "/" "a \\"quoted\\" folder"',
        b'(\\HasNoChildren) NIL "Space Name"',
    ]))
    assert [f["name"] for f in folders] == [
        "INBOX", "Sent Items", 'a "quoted" folder', "Space Name"]


def test_list_unparsable_line_reported():
    with pytest.raises(RuntimeError, match="unparsable"):
        list_folders(ListConn("OK", [b"garbage line"]))


def test_sweep_unparsable_list_line_is_partial(monkeypatch):
    class Conn(FakeConn):
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"',
                          b"garbage line"]
    monkeypatch.setattr(imap_client, "connect", lambda acct: Conn())
    out = imap_client.sweep(Account(name="a@dsu.edu"),
                            "2026-12-16T00:00:00Z")
    assert out["status"] == "partial"
    assert "unparsable" in out["errors"][0]
    assert out["messages"]


def test_sweep_missing_internaldate_is_error_not_vanish(monkeypatch):
    class Conn(FakeConn):
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"']

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"7"]
            meta = b'7 (FLAGS (\\Seen) BODY[] {10}'
            raw = b"From: A <a@b.c>\r\n\r\nhello"
            return "OK", [(meta, raw), b")"]
    monkeypatch.setattr(imap_client, "connect", lambda acct: Conn())
    out = imap_client.sweep(Account(name="a@dsu.edu"),
                            "2026-12-16T00:00:00Z")
    assert out["status"] == "partial"
    assert out["messages"] == []
    assert "INTERNALDATE" in out["folders"][0]["errors"][0]


def test_html_table_cells_separated():
    assert html_to_text(
        "<table><tr><td>Amount due</td><td>$12.34</td>"
        "<th>Jan 7</th></tr></table>") == "Amount due $12.34 Jan 7"


def test_html_unclosed_head_does_not_blank_body():
    assert html_to_text(
        "<head><title>x</title><body><p>Paid $5</p>") == "Paid $5"


def test_received_naive_time_rejected():
    with pytest.raises(ValueError, match="offset"):
        parse_received("2026-12-16T00:00:00")
    with pytest.raises(ValueError, match="offset"):
        to_imap_search({"received_after": "2026-12-16"})


def test_received_operators():
    at = {"received": "2026-12-16T12:00:00+00:00"}
    assert matches_client(
        {"received_after": {"$gte": "2026-12-16T12:00:00Z"}}, at)
    assert not matches_client(
        {"received_after": {"$gt": "2026-12-16T12:00:00Z"}}, at)
    assert matches_client(
        {"received_before": {"$lte": "2026-12-16T12:00:00Z"}}, at)
    with pytest.raises(ValueError, match="unsupported operator"):
        matches_client(
            {"received_after": {"$lt": "2026-12-16T12:00:00Z"}}, at)
    with pytest.raises(ValueError, match="unsupported operator"):
        to_imap_search(
            {"received_before": {"$gte": "2026-12-16T12:00:00Z"}})


def test_received_before_search_two_days_wide():
    assert to_imap_search(
        {"received_before": "2026-12-16T12:00:00Z"}) == \
        ["BEFORE", "18-Dec-2026"]


def test_sweep_limit_truncation_flagged(monkeypatch):
    class Conn(FakeConn):
        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"']

        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"7 8 9"]
            return super().uid(cmd, *args)
    monkeypatch.setattr(imap_client, "connect", lambda acct: Conn())
    out = imap_client.sweep(Account(name="a@dsu.edu"),
                            "2026-12-16T00:00:00Z", limit_per_folder=1)
    folder = out["folders"][0]
    assert folder["truncated"] is True and folder["available"] == 3
    assert folder["status"] == "partial" and out["status"] == "partial"


def test_or_branch_grouping_parenthesised():
    terms = to_imap_search({"$or": [
        {"from": "a", "subject": "b"}, {"subject": "c"}]})
    assert terms == ["OR", '(FROM "a" SUBJECT "b")', "SUBJECT", '"c"']


def test_query_empty_fetch_raises(monkeypatch):
    class Conn(FakeConn):
        def uid(self, cmd, *args):
            if cmd == "SEARCH":
                return "OK", [b"7"]
            return "OK", [b")"]
    monkeypatch.setattr(imap_client, "connect", lambda acct: Conn())
    with pytest.raises(RuntimeError, match="no message"):
        imap_client.query(Account(name="a@dsu.edu"))


def test_cli_sweep_out_owner_only(tmp_path, monkeypatch, capsys):
    import json as _json
    import os
    import stat

    from thunderbird_email_mcp import cli
    monkeypatch.setattr(
        cli.tools, "sweep_emails",
        lambda received_after, account=None, limit_per_folder=0: {
            "received_after": received_after,
            "accounts": [{"account": "a@b.c", "status": "ok",
                          "folders": []}],
            "messages": [{"body": "secret"}]})
    out_file = tmp_path / "sweep.json"
    out_file.write_text("old")
    os.chmod(out_file, 0o644)
    rc = cli.main(["sweep", "--received-after",
                   "2026-12-16T00:00:00-06:00",
                   "--out", str(out_file)])
    assert rc == 0
    assert stat.S_IMODE(out_file.stat().st_mode) == 0o600
    assert _json.loads(out_file.read_text())["messages"]
    summary = capsys.readouterr().out
    assert "secret" not in summary and '"messages": 1' in summary


# --- Omnis review fixes (turn 11): last two silent-success cases ---

class GmailConn(FakeConn):
    def __init__(self, lines):
        super().__init__()
        self._lines = lines

    def list(self):
        return "OK", self._lines


def test_gmail_all_mail_missing_is_account_error(monkeypatch):
    # All Mail hidden from IMAP: Inbox/Spam/Trash only. Sweeping
    # Spam+Trash and reporting ok would silently skip the mailbox.
    conn = GmailConn([
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\Junk) "/" "[Gmail]/Spam"',
        b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"',
    ])
    monkeypatch.setattr(imap_client, "connect", lambda acct: conn)
    with pytest.raises(RuntimeError, match="All Mail"):
        imap_client.sweep(Account(name="g@gmail.com", provider="gmail"),
                          "2026-12-16T00:00:00Z")


def test_gmail_spam_missing_is_partial_and_named(monkeypatch):
    conn = GmailConn([
        b'(\\HasNoChildren) "/" "INBOX"',
        b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
        b'(\\HasNoChildren \\Trash) "/" "[Gmail]/Trash"',
    ])
    monkeypatch.setattr(imap_client, "connect", lambda acct: conn)
    out = imap_client.sweep(
        Account(name="g@gmail.com", provider="gmail"),
        "2026-12-16T00:00:00Z")
    assert out["status"] == "partial"
    assert any("Spam" in e for e in out["errors"])
    assert out["messages"]


def test_sweep_no_accounts_is_error(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_HOME", str(tmp_path / "tb"))
    with pytest.raises(RuntimeError, match="no accounts"):
        tools.sweep_emails("2026-12-16T00:00:00Z")
    from thunderbird_email_mcp import cli
    assert cli.main(["sweep", "--received-after",
                     "2026-12-16T00:00:00-06:00"]) == 1
