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
