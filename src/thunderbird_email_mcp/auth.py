"""OAuth2 sign-in (auth-code+PKCE localhost, or device code) + refresh.

Microsoft identity platform v2 endpoints. The Phase 0 DSU consent test
is exactly `tb-email auth login --account <dsu-address>`: if the tenant
shows an admin-approval screen, stop -- do not request consent.
Tokens are stored 0600 and never logged.
"""
from __future__ import annotations

import base64
import hashlib
import json
import secrets
import sys
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx

from .config import Account, write_private_json

M365_SCOPES = ["https://outlook.office.com/IMAP.AccessAsUser.All",
               "https://outlook.office.com/SMTP.Send", "offline_access"]
GMAIL_SCOPES = ["https://mail.google.com/"]
# Google's installed-app flow needs its own client; Thunderbird's Google
# client secret is not public, so gmail requires TB_EMAIL_CLIENT_ID +
# TB_EMAIL_CLIENT_SECRET from your own Google Cloud project.
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"


class AuthError(RuntimeError):
    pass


def _warn_if_thunderbird(account: Account) -> str:
    client_id, is_default = account.resolved_client_id()
    if is_default:
        print("WARNING: using Thunderbird's public OAuth client ID. The "
              "consent screen will say Thunderbird. For an honest app "
              "identity register your own Azure app and set "
              "TB_EMAIL_CLIENT_ID. See docs/PLAN.md.", file=sys.stderr)
    return client_id


def _endpoints(account: Account) -> tuple[str, str, str, list[str]]:
    if account.provider == "gmail":
        return GOOGLE_AUTH, GOOGLE_TOKEN, "", GMAIL_SCOPES
    base = f"https://login.microsoftonline.com/{account.tenant}/oauth2/v2.0"
    return f"{base}/authorize", f"{base}/token", f"{base}/devicecode", M365_SCOPES


def _store(account: Account, token: dict) -> dict:
    if "refresh_token" not in token:
        raise AuthError("no refresh_token returned; offline_access scope "
                        "may have been denied. Re-run login.")
    record = {"account": account.name, "provider": account.provider,
              "refresh_token": token["refresh_token"],
              "access_token": token.get("access_token", ""),
              "expires_at": time.time() + int(token.get("expires_in", 3600)),
              "scope": token.get("scope", "")}
    write_private_json(account.token_file, record)
    return record


def load_token(account: Account) -> dict:
    if not account.token_file.exists():
        raise AuthError(f"not signed in for {account.name}; run: "
                        f"tb-email auth login --account {account.name}")
    return json.loads(account.token_file.read_text())


def _post_token(url: str, data: dict) -> dict:
    resp = httpx.post(url, data=data, timeout=30)
    body = resp.json()
    if resp.status_code != 200:
        desc = body.get("error_description") or body.get("error") or resp.text
        raise AuthError(f"token endpoint {resp.status_code}: {desc}")
    return body


def access_token(account: Account, *, force_refresh: bool = False) -> str:
    record = load_token(account)
    if not force_refresh and record.get("access_token") \
            and record.get("expires_at", 0) > time.time() + 60:
        return record["access_token"]
    client_id = _warn_if_thunderbird(account)
    _, token_url, _, scopes = _endpoints(account)
    data = {"client_id": client_id, "grant_type": "refresh_token",
            "refresh_token": record["refresh_token"],
            "scope": " ".join(scopes)}
    secret = _client_secret(account)
    if secret:
        data["client_secret"] = secret
    try:
        token = _post_token(token_url, data)
    except AuthError as exc:
        raise AuthError(f"refresh failed for {account.name} ({exc}). "
                        "Re-auth is one command: tb-email auth login "
                        f"--account {account.name}") from exc
    if "refresh_token" not in token:      # Google may not rotate
        token["refresh_token"] = record["refresh_token"]
    return _store(account, token)["access_token"]


def _client_secret(account: Account) -> str:
    import os
    return os.environ.get("TB_EMAIL_CLIENT_SECRET", "")


def login_device_code(account: Account) -> dict:
    """Device-code flow: print URL+code, poll. Note: Microsoft is
    rolling out Conditional Access blocks on device code; if the tenant
    blocks it, use auth-code flow instead."""
    client_id = _warn_if_thunderbird(account)
    _, token_url, device_url, scopes = _endpoints(account)
    if not device_url:
        raise AuthError("device-code flow is Microsoft-only; use auth-code")
    resp = httpx.post(device_url, data={"client_id": client_id,
                                        "scope": " ".join(scopes)},
                      timeout=30)
    if resp.status_code != 200:
        raise AuthError(f"devicecode {resp.status_code}: {resp.text}")
    dev = resp.json()
    print(dev.get("message") or
          f"Open {dev['verification_uri']} and enter {dev['user_code']}")
    interval = int(dev.get("interval", 5))
    deadline = time.time() + int(dev.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        resp = httpx.post(token_url, data={
            "client_id": client_id,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "device_code": dev["device_code"]}, timeout=30)
        body = resp.json()
        if resp.status_code == 200:
            return _store(account, body)
        err = body.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise AuthError(f"device-code sign-in failed: "
                        f"{body.get('error_description') or err}. If this "
                        "mentions admin approval, that is the Phase 0 "
                        "consent wall: stop, do not request consent.")
    raise AuthError("device-code sign-in timed out; re-run login")


def login_auth_code(account: Account, *, port: int = 8765,
                    open_browser: bool = True) -> dict:
    """Auth-code + PKCE with localhost redirect (Thunderbird-style)."""
    client_id = _warn_if_thunderbird(account)
    auth_url, token_url, _, scopes = _endpoints(account)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    redirect = f"http://localhost:{port}/"
    params = {"client_id": client_id, "response_type": "code",
              "redirect_uri": redirect, "response_mode": "query",
              "scope": " ".join(scopes), "state": state,
              "code_challenge": challenge, "code_challenge_method": "S256",
              "login_hint": account.name}
    if account.provider == "gmail":
        params["access_type"] = "offline"
        params["prompt"] = "consent"
    url = auth_url + "?" + urllib.parse.urlencode(params)
    print(f"Open this URL to sign in as {account.name}:\n{url}")
    print("If an admin-approval screen appears, that is the Phase 0 "
          "consent wall: stop, do not request consent.")
    if open_browser:
        webbrowser.open(url)

    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(b"<h1>Sign-in received. Close this tab.</h1>")

        def log_message(self, *a):  # silence
            pass

    server = HTTPServer(("127.0.0.1", port), Handler)
    server.timeout = 600
    server.handle_request()
    server.server_close()
    if result.get("state") != state:
        raise AuthError("state mismatch; possible CSRF, aborting login")
    if "code" not in result:
        raise AuthError(f"sign-in failed: "
                        f"{result.get('error_description') or result}")
    data = {"client_id": client_id, "grant_type": "authorization_code",
            "code": result["code"], "redirect_uri": redirect,
            "code_verifier": verifier, "scope": " ".join(scopes)}
    secret = _client_secret(account)
    if secret:
        data["client_secret"] = secret
    return _store(account, _post_token(token_url, data))


def login(account: Account, *, flow: str = "auth-code") -> dict:
    if flow == "device-code":
        return login_device_code(account)
    return login_auth_code(account)


def xoauth2_string(user: str, token: str) -> bytes:
    return f"user={user}\x01auth=Bearer {token}\x01\x01".encode()
