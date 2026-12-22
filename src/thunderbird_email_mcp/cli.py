"""tb-email CLI: auth login (Phase 0 test), query/read/send, mcp."""
from __future__ import annotations

import argparse
import json
import sys

from . import auth, tools
from .config import Account, find_account, save_account


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tb-email")
    sub = p.add_subparsers(dest="command", required=True)

    pa = sub.add_parser("auth", help="sign-in / account setup")
    auth_sub = pa.add_subparsers(dest="auth_command", required=True)
    pl = auth_sub.add_parser("login", help="OAuth sign-in (Phase 0 test)")
    pl.add_argument("--account", required=True)
    pl.add_argument("--provider", default="m365", choices=["m365", "gmail"])
    pl.add_argument("--flow", default="auth-code",
                    choices=["auth-code", "device-code"])
    pl.add_argument("--client-id", default="",
                    help="your own Azure app registration client ID "
                         "(default: Thunderbird public ID, with warning)")
    pl.add_argument("--tenant", default="common")
    pl.add_argument("--client-secrets", default="",
                    help="Gmail: path to your Google client_secret.json "
                         "(default ~/.config/tb-email/client_secret.json)")
    auth_sub.add_parser("list", help="list configured accounts")

    pq = sub.add_parser("query")
    pq.add_argument("--filter", default="")
    pq.add_argument("--limit", type=int, default=20)
    pq.add_argument("--account", default="")
    pq.add_argument("--folder", default="INBOX")

    pr = sub.add_parser("read")
    pr.add_argument("--entry-id", required=True)

    ps = sub.add_parser("send")
    ps.add_argument("--to", required=True)
    ps.add_argument("--subject", required=True)
    ps.add_argument("--body", required=True)
    ps.add_argument("--account", required=True)
    ps.add_argument("--cc", default="")

    sub.add_parser("mcp", help="run stdio MCP server")

    args = p.parse_args(argv)
    try:
        if args.command == "auth" and args.auth_command == "login":
            if args.client_secrets:
                import os
                os.environ["TB_EMAIL_GOOGLE_CLIENT_SECRETS"] = \
                    args.client_secrets
            account = Account(name=args.account, provider=args.provider,
                              client_id=args.client_id, tenant=args.tenant)
            auth.login(account, flow=args.flow)
            save_account(account)
            print(json.dumps({"ok": True, "account": account.name,
                              "signed_in": True}))
        elif args.command == "auth":
            print(json.dumps(tools.list_accounts(), indent=2))
        elif args.command == "query":
            print(json.dumps(tools.query_emails(
                filter=args.filter or None, limit=args.limit,
                account=args.account or None, folder=args.folder),
                indent=2, default=str))
        elif args.command == "read":
            print(json.dumps(tools.read_email(args.entry_id),
                             indent=2, default=str))
        elif args.command == "send":
            print(json.dumps(tools.send_email(
                to=args.to, subject=args.subject, body=args.body,
                account=args.account, cc=args.cc), indent=2))
        elif args.command == "mcp":
            from .server import run
            run()
    except Exception as exc:
        print(json.dumps({"ok": False,
                          "error": f"{type(exc).__name__}: {exc}"}),
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
