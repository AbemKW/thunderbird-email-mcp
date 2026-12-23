import base64

import pytest

from thunderbird_email_mcp import auth, smtp_client
from thunderbird_email_mcp.config import Account
from thunderbird_email_mcp.smtp_client import build_message


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_HOME", str(tmp_path / "tb"))
    monkeypatch.delenv("TB_EMAIL_CLIENT_ID", raising=False)


def test_m365_login_scopes_cover_both_audiences():
    assert "https://outlook.office.com/IMAP.AccessAsUser.All" \
        in auth.M365_SCOPES
    assert "https://graph.microsoft.com/Mail.Send" in auth.M365_SCOPES
    assert "offline_access" in auth.M365_SCOPES


def test_graph_token_minted_with_graph_scopes_only(monkeypatch):
    acct = Account(name="a@dsu.edu")
    auth._store(acct, {"refresh_token": "r1", "access_token": "imap-tok",
                       "expires_in": 3600})
    seen = {}

    def fake_post(url, data):
        seen.update(data)
        return {"refresh_token": "r2", "access_token": "graph-tok",
                "expires_in": 3600}

    monkeypatch.setattr(auth, "_post_token", fake_post)
    assert auth.access_token(acct, resource="graph") == "graph-tok"
    assert seen["scope"] == \
        "https://graph.microsoft.com/Mail.Send offline_access"
    # IMAP cache untouched, refresh token rotated, graph now cached.
    assert auth.access_token(acct) == "imap-tok"
    assert auth.access_token(acct, resource="graph") == "graph-tok"
    assert auth.load_token(acct)["refresh_token"] == "r2"


def test_default_refresh_uses_outlook_scopes_only(monkeypatch):
    acct = Account(name="a@dsu.edu")
    auth._store(acct, {"refresh_token": "r1", "access_token": "old",
                       "expires_in": 3600})
    seen = {}
    monkeypatch.setattr(
        auth, "_post_token",
        lambda url, data: seen.update(data) or
        {"refresh_token": "r2", "access_token": "fresh",
         "expires_in": 3600})
    assert auth.access_token(acct, force_refresh=True) == "fresh"
    assert "graph.microsoft.com" not in seen["scope"]
    assert "IMAP.AccessAsUser.All" in seen["scope"]


def test_graph_send_payload(monkeypatch, tmp_path):
    att = tmp_path / "note.txt"
    att.write_text("hi")
    acct = Account(name="a@dsu.edu")
    monkeypatch.setattr(auth, "access_token",
                        lambda account, resource="default": "graph-tok")
    seen = {}

    class Resp:
        status_code = 202
        text = ""

    def fake_post(url, json, timeout, headers):
        seen.update(url=url, json=json, headers=headers)
        return Resp()

    monkeypatch.setattr(smtp_client.httpx, "post", fake_post)
    msg = build_message(acct, to="Bryon <b@dsu.edu>, c@dsu.edu",
                        subject="Re: VM", body="hello",
                        cc="Andy <andy@dsu.edu>",
                        attachments=[str(att)])
    result = smtp_client.send_message(acct, msg)
    assert result["ok"] and result["via"] == "graph"
    assert seen["url"] == \
        "https://graph.microsoft.com/v1.0/me/sendMail"
    assert seen["headers"]["Authorization"] == "Bearer graph-tok"
    payload = seen["json"]
    assert payload["saveToSentItems"] is True
    message = payload["message"]
    assert message["subject"] == "Re: VM"
    assert message["body"] == {"contentType": "Text",
                                "content": "hello\n"}
    assert message["toRecipients"] == [
        {"emailAddress": {"address": "b@dsu.edu", "name": "Bryon"}},
        {"emailAddress": {"address": "c@dsu.edu"}}]
    assert message["ccRecipients"] == [
        {"emailAddress": {"address": "andy@dsu.edu", "name": "Andy"}}]
    (attachment,) = message["attachments"]
    assert attachment["@odata.type"] == \
        "#microsoft.graph.fileAttachment"
    assert attachment["name"] == "note.txt"
    assert base64.b64decode(attachment["contentBytes"]) == b"hi"


def test_graph_send_failure_raises(monkeypatch):
    acct = Account(name="a@dsu.edu")
    monkeypatch.setattr(auth, "access_token",
                        lambda account, resource="default": "t")

    class Resp:
        status_code = 403
        text = "ErrorAccessDenied"

    monkeypatch.setattr(smtp_client.httpx, "post",
                        lambda *a, **kw: Resp())
    msg = build_message(acct, to="b@dsu.edu", subject="s", body="b")
    with pytest.raises(RuntimeError, match="Graph sendMail failed 403"):
        smtp_client.send_message(acct, msg)


def test_graph_threaded_reply_sends_mime_not_json(monkeypatch):
    # JSON sendMail would drop In-Reply-To/References (x- headers
    # only); the MIME form carries them under Mail.Send alone.
    acct = Account(name="a@dsu.edu")
    monkeypatch.setattr(auth, "access_token",
                        lambda account, resource="default": "t")
    seen = {}

    class Resp:
        status_code = 202
        text = ""

    def fake_post(url, timeout, headers, json=None, content=None):
        seen.update(headers=headers, json=json, content=content)
        return Resp()

    monkeypatch.setattr(smtp_client.httpx, "post", fake_post)
    msg = build_message(acct, to="b@dsu.edu", subject="Re: s", body="b",
                        in_reply_to="<m1>", references="<m0> <m1>")
    result = smtp_client.send_message(acct, msg)
    assert result["via"] == "graph-mime"
    assert seen["json"] is None
    assert seen["headers"]["Content-Type"] == "text/plain"
    raw = base64.b64decode(seen["content"]).decode()
    assert "In-Reply-To: <m1>" in raw
    assert "References: <m0> <m1>" in raw


def test_gmail_still_smtp(monkeypatch):
    acct = Account(name="a@gmail.com", provider="gmail")
    monkeypatch.setattr(auth, "access_token",
                        lambda account, resource="default": "t")
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            calls.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def ehlo(self):
            calls.append("ehlo")

        def starttls(self):
            calls.append("starttls")

        def docmd(self, *a):
            return 235, b"ok"

        def send_message(self, msg):
            calls.append("send")
            return {}

    monkeypatch.setattr(smtp_client.smtplib, "SMTP", FakeSMTP)
    msg = build_message(acct, to="b@c.d", subject="s", body="b")
    result = smtp_client.send_message(acct, msg)
    assert result["via"] == "smtp"
    assert calls == [("connect", "smtp.gmail.com", 587),
                     "ehlo", "starttls", "ehlo", "send"]
