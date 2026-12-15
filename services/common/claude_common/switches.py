"""Runtime switches: change the system's behaviour in seconds, without a deploy.

One DynamoDB item (PK=CONFIG, SK=SWITCHES). The gateway reads it every SWITCHES_POLL_S
(10 s) and keeps the last good copy if DynamoDB is unreachable; a missing item means the
defaults below. There is deliberately NO HTTP endpoint to flip them: whoever can write to
the table (AWS credentials, or `docker compose exec` locally) is the admin, so there is no
new attack surface.

  read_only         maintenance: every /api write (send, create, upload, rename, delete) gets
                    503; reading chats still works; Stop still works
  pause_background  the worker's title jobs wait (/internal/capacity says no), all slots for users
  v1_open           keyless /v1/chat (V1_AUTH=open) on or off; OAuth keeps working either way
  brownout          answers capped at BROWNOUT_MAX_TOKENS and no project-file passages: more
                    answers per slot when the system is overloaded
  banner            a message shown at the top of the UI ("" = none)

CLI:
  python -m claude_common.switches show
  python -m claude_common.switches set read_only true
  python -m claude_common.switches set banner "Maintenance until 14:00"
  python -m claude_common.switches reset
(local: `make switch NAME=read_only VALUE=true`; AWS: `make aws-switch NAME=... VALUE=...`)
"""
import argparse
import json
import sys
from typing import Any, Dict

DEFAULTS: Dict[str, Any] = {"read_only": False, "pause_background": False, "v1_open": True,
                            "brownout": False, "banner": ""}
KEY = {"PK": "CONFIG", "SK": "SWITCHES"}
BANNER_MAX = 200


def parse(name: str, raw: str):
    if name not in DEFAULTS:
        raise ValueError("unknown switch {!r}; known: {}".format(name, ", ".join(DEFAULTS)))
    if isinstance(DEFAULTS[name], bool):
        value = raw.strip().lower()
        if value not in ("true", "false", "on", "off", "1", "0"):
            raise ValueError("{} takes true or false".format(name))
        return value in ("true", "on", "1")
    return raw.strip()[:BANNER_MAX]


def merged(item: dict) -> Dict[str, Any]:
    """Defaults + the stored values that are known and of the right type."""
    out = dict(DEFAULTS)
    for name, default in DEFAULTS.items():
        if name in (item or {}) and isinstance(item[name], type(default)):
            out[name] = item[name]
    return out


def read(table) -> Dict[str, Any]:
    return merged(table.get_item(Key=KEY, ConsistentRead=True).get("Item") or {})


def write(table, name: str, value) -> Dict[str, Any]:
    table.update_item(Key=KEY, UpdateExpression="SET #n = :v",
                      ExpressionAttributeNames={"#n": name}, ExpressionAttributeValues={":v": value})
    return read(table)


def main(argv=None) -> int:
    from .config import Settings
    from .store import make_table
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--table", help="table name (default: TABLE_NAME)")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("show")
    s = sub.add_parser("set")
    s.add_argument("name")
    s.add_argument("value")
    sub.add_parser("reset")
    args = p.parse_args(argv)
    st = Settings()
    table = make_table(args.table or st.table_name, st.aws_region, st.dynamodb_endpoint)
    if args.cmd == "set":
        try:
            state = write(table, args.name, parse(args.name, args.value))
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    elif args.cmd == "reset":
        table.delete_item(Key=KEY)
        state = read(table)
    else:
        state = read(table)
    print(json.dumps(state, indent=2))
    print("(the gateway picks this up within SWITCHES_POLL_S, 10 s by default)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
