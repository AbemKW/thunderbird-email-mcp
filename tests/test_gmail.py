import json
import os
import stat

import pytest

from thunderbird_email_mcp import auth
from thunderbird_email_mcp.config import Account
from thunderbird_email_mcp.imap_client import resolve_folder, special_folder


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_HOME", str(tmp_path / "tb"))
    monkeypatch.delenv("TB_EMAIL_CLIENT_ID", raising=False)
    monkeypatch.delenv("TB_EMAIL_TOKEN_KEY", raising=False)
    secret = tmp_path / "client_secret.json"
    secret.write_text(json.dumps({"installed": {
        "client_id": "cid.apps.googleusercontent.com",
        "client_secret": "shh"}}))
    monkeypatch.setenv("TB_EMAIL_GOOGLE_CLIENT_SECRETS", str(secret))


def test_load_google_client_and_perms(tmp_path):
    cid, secret = auth.load_google_client()
    assert (cid, secret) == ("cid.apps.googleusercontent.com", "shh")
    f = tmp_path / "client_secret.json"
    assert stat.S_IMODE(os.stat(f).st_mode) == 0o600


def test_load_google_client_missing(tmp_path, monkeypatch):
    monkeypatch.setenv("TB_EMAIL_GOOGLE_CLIENT_SECRETS",
                       str(tmp_path / "nope.json"))
    with pytest.raises(auth.AuthError, match="GMAIL.md"):
        auth.load_google_client()


def test_parse_pasteback():
    url = "http://localhost:8765/?state=abc&code=4%2F0xyz&scope=x"
    assert auth.parse_pasteback(url, "abc") == "4/0xyz"
    assert auth.parse_pasteback("bare-code", "abc") == "bare-code"
    with pytest.raises(auth.AuthError, match="state mismatch"):
        auth.parse_pasteback(url, "other")
    with pytest.raises(auth.AuthError):
        auth.parse_pasteback("http://localhost:8765/?error=access_denied",
                             "abc")


def test_gmail_token_encrypted_roundtrip():
    acct = Account(name="towlyapp@gmail.com", provider="gmail")
    assert (acct.imap_host, acct.smtp_host) == ("imap.gmail.com",
                                                "smtp.gmail.com")
    auth._store(acct, {"refresh_token": "r-secret",
                       "access_token": "a-secret", "expires_in": 3600})
    blob = acct.encrypted_token_file.read_bytes()
    assert b"r-secret" not in blob and b"a-secret" not in blob
    assert stat.S_IMODE(os.stat(
        acct.encrypted_token_file).st_mode) == 0o600
    assert auth.load_token(acct)["refresh_token"] == "r-secret"
    assert auth.access_token(acct) == "a-secret"      # cached, no network


def test_gmail_refresh_uses_own_client(monkeypatch):
    acct = Account(name="towlyapp@gmail.com", provider="gmail")
    auth._store(acct, {"refresh_token": "r1", "access_token": "old",
                       "expires_in": 3600})
    seen = {}

    def fake_post(url, data):
        seen.update(url=url, data=data)
        return {"access_token": "fresh", "expires_in": 3600}  # no rotation

    monkeypatch.setattr(auth, "_post_token", fake_post)
    assert auth.access_token(acct, force_refresh=True) == "fresh"
    assert seen["url"] == auth.GOOGLE_TOKEN
    assert seen["data"]["client_id"] == "cid.apps.googleusercontent.com"
    assert seen["data"]["client_secret"] == "shh"
    assert auth.load_token(acct)["refresh_token"] == "r1"  # kept


def test_gmail_pasteback_login(monkeypatch):
    acct = Account(name="darosoyam@gmail.com", provider="gmail")
    seen = {}

    def fake_post(url, data):
        seen.update(url=url, data=data)
        return {"refresh_token": "r", "access_token": "a",
                "expires_in": 3600}

    monkeypatch.setattr(auth, "_post_token", fake_post)
    rec = auth.login_gmail_pasteback(acct, input_fn=lambda p: "xyz")
    assert rec["refresh_token"] == "r"
    assert seen["data"]["grant_type"] == "authorization_code"
    assert seen["data"]["client_secret"] == "shh"
    assert acct.encrypted_token_file.exists()


def test_gmail_device_code_rejected():
    acct = Account(name="x@gmail.com", provider="gmail")
    with pytest.raises(auth.AuthError, match="paste-back"):
        auth.login(acct, flow="device-code")


class FakeConn:
    def list(self):
        return "OK", [
            b'(\\HasNoChildren \\Sent) "/" "[Gmail]/Sent Mail"',
            b'(\\HasNoChildren \\All) "/" "[Gmail]/All Mail"',
            b'(\\HasNoChildren \\Flagged) "/" "[Gmail]/Starred"',
            b'(\\HasNoChildren) "/" "INBOX"',
        ]


def test_gmail_special_use_labels():
    conn = FakeConn()
    assert special_folder(conn, "sent") == "[Gmail]/Sent Mail"
    assert resolve_folder(conn, "all") == "[Gmail]/All Mail"
    assert resolve_folder(conn, "starred") == "[Gmail]/Starred"
    assert resolve_folder(conn, "INBOX") == "INBOX"
    assert resolve_folder(conn, "Receipts") == "Receipts"


def test_list_accounts_token_file_exists_for_encrypted_gmail_token():
    from thunderbird_email_mcp import tools
    from thunderbird_email_mcp.config import save_account
    acct = Account(name="towlyapp@gmail.com", provider="gmail")
    save_account(acct)
    assert tools.list_accounts()[0]["token_file_exists"] is False
    auth._store(acct, {"refresh_token": "r", "access_token": "a",
                       "expires_in": 3600})
    assert not acct.token_file.exists()          # gmail: encrypted only
    assert tools.list_accounts()[0]["token_file_exists"] is True
