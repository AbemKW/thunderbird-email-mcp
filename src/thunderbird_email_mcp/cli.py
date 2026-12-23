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

    prep = sub.add_parser("reply", help="threaded reply to a message")
    prep.add_argument("--entry-id", required=True)
    prep.add_argument("--body", required=True)
    prep.add_argument("--account", default="",
                      help="sending account (default: entry_id account)")
    prep.add_argument("--cc", default="")
    prep.add_argument("--reply-all", action="store_true")
    prep.add_argument("--draft", action="store_true",
                      help="save threaded draft instead of sending")

    psw = sub.add_parser(
        "sweep", help="all-folder sweep with bodies (Finance/War Room)")
    psw.add_argument("--received-after", required=True,
                     help="ISO 8601 with offset, e.g. "
                          "2026-12-16T00:00:00-06:00")
    psw.add_argument("--account", default="")
    psw.add_argument("--limit-per-folder", type=int, default=0)
    psw.add_argument("--out", default="",
                     help="write full JSON here (owner-only, 0600); "
                          "stdout then carries only the summary")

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
        elif args.command == "reply":
            account = args.account
            if not account:
                from .ids import decode_entry_id
                account = decode_entry_id(args.entry_id)["account"]
            print(json.dumps(tools.reply_email(
                entry_id=args.entry_id, body=args.body, account=account,
                cc=args.cc, reply_all=args.reply_all,
                send=not args.draft), indent=2))
        elif args.command == "sweep":
            result = tools.sweep_emails(
                args.received_after, account=args.account or None,
                limit_per_folder=args.limit_per_folder)
            if args.out:
                import os
                fd = os.open(args.out,
                             os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                             0o600)
                try:
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        json.dump(result, fh, indent=2, default=str)
                except Exception:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    raise
                print(json.dumps({
                    "ok": all(a["status"] != "error"
                              for a in result["accounts"]),
                    "out": args.out,
                    "messages": len(result["messages"]),
                    "accounts": [
                        {"account": a["account"],
                         "status": a["status"],
                         **({"error": a["error"]}
                            if a.get("error") else {})}
                        for a in result["accounts"]]}, indent=2))
            else:
                print(json.dumps(result, indent=2, default=str))
            if any(a["status"] == "error"
                   for a in result["accounts"]):
                return 1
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
