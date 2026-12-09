#!/usr/bin/env python3
"""Read the usage ledger written by the usage_ledger Hermes plugin.

    usage_report.py                       totals per day, last 7 days
    usage_report.py --days 30 --by model  group by model (or provider, account, platform, kind, aux_task, tag, profile)
    usage_report.py --sessions 10         the sessions that used the most tokens
    usage_report.py --loops               responses whose exact tool calls repeated 5+ times in one session
    usage_report.py --json                machine-readable output

The ledger is read-only here. Standard library only.
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

GROUPS = {"model", "provider", "account", "platform", "kind", "aux_task", "tag", "profile", "day"}


def ledger_path(arg):
    if arg:
        return Path(arg).expanduser()
    if os.environ.get("HERMES_USAGE_LEDGER"):
        return Path(os.environ["HERMES_USAGE_LEDGER"]).expanduser()
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    return home / "state" / "usage-ledger.db"


def fmt(n):
    n = n or 0
    for unit, size in (("B", 1e9), ("M", 1e6), ("k", 1e3)):
        if n >= size:
            return f"{n / size:.1f}{unit}"
    return str(int(n))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", help="ledger file (default $HERMES_HOME/state/usage-ledger.db)")
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--by", default="day", choices=sorted(GROUPS))
    one = ap.add_mutually_exclusive_group()
    one.add_argument("--sessions", type=int, metavar="N")
    one.add_argument("--loops", action="store_true")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    path = ledger_path(a.db)
    if not path.exists():
        sys.exit(f"no ledger at {path}: is the usage_ledger plugin enabled?")
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    since = time.time() - a.days * 86400

    if a.loops:
        sql = """SELECT session_id, tool_sig, tool_names, COUNT(*) n, MIN(ts), MAX(ts) FROM calls
                 WHERE ts >= ? AND tool_sig != '' GROUP BY session_id, tool_sig HAVING n >= 5 ORDER BY n DESC LIMIT 50"""
        rows = [dict(session=r[0], tool_sig=r[1], tools=r[2], repeats=r[3],
                     first=time.strftime("%Y-%m-%d %H:%M", time.localtime(r[4])),
                     last=time.strftime("%Y-%m-%d %H:%M", time.localtime(r[5]))) for r in con.execute(sql, (since,))]
        if a.json:
            print(json.dumps(rows, indent=1))
        else:
            for r in rows:
                print(f"{r['repeats']:5}x  {r['session'][:40]:40}  {r['tools'][:60]}  {r['first']} .. {r['last']}")
            print(f"\n{len(rows)} repeated tool-call patterns in the last {a.days:g} days")
        return 0

    tokens = "SUM(input), SUM(output), SUM(cache_read), SUM(cache_write), SUM(reasoning), COUNT(*)"
    if a.sessions is not None:
        if a.sessions < 1:
            sys.exit("--sessions needs a number of 1 or more")
        sql = f"""SELECT session_id, MAX(platform), MAX(model), {tokens} FROM calls WHERE ts >= ?
                  GROUP BY session_id ORDER BY SUM(input)+SUM(output)+SUM(cache_read)+SUM(cache_write) DESC LIMIT ?"""
        rows = list(con.execute(sql, (since, a.sessions)))
        keys = ["session", "platform", "model"]
    else:
        col = "strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime')" if a.by == "day" else f"COALESCE({a.by}, '')"
        sql = f"SELECT {col} k, {tokens} FROM calls WHERE ts >= ? GROUP BY k ORDER BY k"
        rows = list(con.execute(sql, (since,)))
        keys = [a.by]
    names = keys + ["input", "output", "cache_read", "cache_write", "reasoning", "calls"]
    out = [dict(zip(names, r)) for r in rows]
    if a.json:
        print(json.dumps(out, indent=1))
        return 0
    print("  ".join(f"{n:>11}" if i >= len(keys) else f"{n:28}" for i, n in enumerate(names)))
    for r in out:
        print("  ".join(f"{fmt(r[n]):>11}" if i >= len(keys) else f"{str(r[n] or '-')[:28]:28}" for i, n in enumerate(names)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
