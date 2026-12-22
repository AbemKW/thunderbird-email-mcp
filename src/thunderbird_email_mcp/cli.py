import argparse, json
from .tools import TOOLS

def main():
    p = argparse.ArgumentParser(prog="tb-email")
    p.add_argument("command", choices=TOOLS + ["mcp", "auth"])
    args = p.parse_args()
    print(json.dumps({"ok": False, "error": "scaffold: not implemented",
                      "command": args.command}))
