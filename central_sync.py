"""Send this system's usage to the central report (phase 2 of docs/central-usage-and-budgets-plan.md).

  python central_sync.py --setup https://example.ir KEY   (once: the server address and this system's key, from the server's owner)
  python central_sync.py                                  (every 5 minutes: read new log lines, send what the server has not had)
  python central_sync.py --dry-run                        (count what would be sent, and write one sample batch to data/)

What leaves this computer: one row per API response (time, model, token counts, effort, skill and agent type), tool calls
(tool name, error flag, lines changed), subagent runs (type and requested model), compactions and API errors, refused
requests, the official usage numbers and the plan. What never leaves it: project names, folder paths, session titles,
subagent descriptions and tool error texts. Sessions and log files are sent as salted hashes, so the server can tell two
sessions apart but cannot name them; the server labels every row with the system name its key belongs to.

The settings live in data/central.json (outside git). What was sent is remembered in the ledger's `meta` table, so a
failed run is simply retried by the next one, and sending a row twice never counts it twice on the server.
"""
import argparse
import gzip
import hashlib
import json
import os
import secrets
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import usage_engine as eng  # noqa: E402

CONFIG_FILE = os.path.join(eng.ROOT, "data", "central.json")
BATCH = 3000
RESEND_HOURS = 3  # rows this recent are sent again: a response or tool call can still be completed by a later log line

# Each table: the columns sent (local names; a function of the row for the anonymised ones), its time column, and how
# rows are picked: "rowid" = new rows only (plus recent ones again when `recent`), "all" = the whole table every run.
TABLES = {
    "plan_history": {"cols": "observed_utc, account_uuid, tier, org_type, subscription_created_at", "mode": "all"},
    "usage_snapshots": {"cols": "fetched_ms, fetched_utc, window_start, window_end, percent, claude_code_share, raw", "mode": "rowid"},
    "limit_events": {"cols": "key, ts, kind, text, session", "mode": "rowid"},
    "agent_runs": {"cols": "source, session, agent_id, agent_type, requested_model, tool_use_id, shape, depth", "mode": "rowid"},
    "session_events": {"cols": "key, ts, session, is_subagent, kind, a, b, c, text", "mode": "rowid"},
    "responses": {"cols": "key, ts, session, is_subagent, model, speed, input, output, cache_write_5m, cache_write_1h, cache_read, "
                          "web_search, web_fetch, source, effort, thinking, skill, agent", "mode": "rowid", "recent": "ts"},
    "tool_calls": {"cols": "id, ts, session, is_subagent, source, name, response_key, is_error, lines_add, lines_rm",
                   "mode": "rowid", "recent": "ts"},
}


def load_config():
    return eng.load_json(CONFIG_FILE, None)


def save_config(cfg):
    os.makedirs(os.path.dirname(CONFIG_FILE), exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)


class Anon:
    """Salted hashes: stable for this system (the salt is made once and kept in data/central.json), meaningless elsewhere."""

    def __init__(self, salt):
        self.salt = salt.encode()

    def h(self, v):
        if v is None:
            return None
        return hashlib.sha256(self.salt + str(v).encode("utf-8")).hexdigest()[:16]


def shape_row(table, r, an):
    """One local row -> the row as sent, with every name and text that could identify a project removed or hashed."""
    r = list(r)
    if table == "plan_history":
        r[1] = an.h(r[1])
    elif table == "usage_snapshots":
        try:  # Claude's own usage cache: keep the numbers, drop the account id beside them
            raw = json.loads(r[6])
            r[6] = json.dumps({"fetchedAtMs": raw.get("fetchedAtMs"), "utilization": raw.get("utilization")}, ensure_ascii=False)
        except Exception:
            r[6] = None
    elif table == "limit_events":
        r[0], r[4] = an.h(r[0]), an.h(r[4])
    elif table == "agent_runs":
        r[0], r[1] = an.h(r[0]), an.h(r[1])
    elif table == "session_events":
        r[0], r[2] = an.h(r[0]), an.h(r[2])
        r[8] = (r[8] or "")[:300] or None if r[4] == "api_error" else None  # API error texts are generic; others may quote work
    elif table == "responses":
        r[2], r[13] = an.h(r[2]), an.h(r[13])
    elif table == "tool_calls":
        r[2], r[4] = an.h(r[2]), an.h(r[4])
    return r


def cursor_get(conn, table):
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("central_rowid_" + table,)).fetchone()
    return int(row[0]) if row else 0


def cursor_set(conn, table, v):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("central_rowid_" + table, str(v)))


def batches(conn, table, an):
    """(rows, max rowid) batches of what the server has not had yet, oldest first."""
    t = TABLES[table]
    if t["mode"] == "all":
        rows = conn.execute(f"SELECT {t['cols']} FROM {table}").fetchall()
        if rows:
            yield [shape_row(table, r, an) for r in rows], None
        return
    cur = cursor_get(conn, table)
    if t.get("recent") and cur:
        since = (datetime.now(timezone.utc) - timedelta(hours=RESEND_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        rows = conn.execute(f"SELECT {t['cols']} FROM {table} WHERE rowid<=? AND {t['recent']}>=?", (cur, since)).fetchall()
        for i in range(0, len(rows), BATCH):
            yield [shape_row(table, r, an) for r in rows[i:i + BATCH]], None
    while True:
        rows = conn.execute(f"SELECT rowid, {t['cols']} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?", (cur, BATCH)).fetchall()
        if not rows:
            return
        cur = rows[-1][0]
        yield [shape_row(table, r[1:], an) for r in rows], cur


def post(cfg, payload):
    body = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    req = urllib.request.Request(cfg["url"].rstrip("/") + "/api/push", data=body, method="POST", headers={
        "Content-Type": "application/json", "Content-Encoding": "gzip", "Authorization": "Bearer " + cfg["key"],
        "User-Agent": "claude-usage-radar-sync/1"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def refresh(conn):
    """What the hourly run does to the ledger, without the reports: new log lines, the official number and the plan."""
    live = eng.read_live_snapshot()
    conn.execute("BEGIN IMMEDIATE")
    try:
        stats = {}
        eng.ingest(conn, stats)
        if live:
            eng.record_snapshot(conn, live)
        eng.record_account(conn, eng.read_account())
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return stats


def sync(cfg, ledger, dry_run=False):
    conn = eng.open_ledger(ledger)
    try:
        refresh(conn)
        an = Anon(cfg["salt"])
        sent = {}
        for table in TABLES:
            for rows, top in batches(conn, table, an):
                if dry_run:
                    sample = os.path.join(eng.ROOT, "data", f"central-sample-{table}.json")
                    with open(sample, "w", encoding="utf-8") as f:
                        json.dump({"table": table, "rows": rows[:50]}, f, ensure_ascii=False, indent=1)
                    sent[table] = sent.get(table, 0) + len(rows)
                    if top is not None:
                        # count the rest without sending it
                        sent[table] += conn.execute(f"SELECT count(*) FROM {table} WHERE rowid>?", (top,)).fetchone()[0]
                    break
                res = post(cfg, {"version": 1, "table": table, "rows": rows})
                if not res.get("ok"):
                    raise RuntimeError(f"server refused {table}: {res}")
                sent[table] = sent.get(table, 0) + len(rows)
                if top is not None:
                    cursor_set(conn, table, top)
        return sent
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--setup", nargs=2, metavar=("URL", "KEY"), help="save the server address and this system's key")
    ap.add_argument("--dry-run", action="store_true", help="count what would be sent and write samples to data/, send nothing")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--ledger", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    say = (lambda *x: None) if a.quiet else print
    if a.setup:
        cfg = load_config() or {}
        cfg.update({"url": a.setup[0].rstrip("/"), "key": a.setup[1]})
        cfg.setdefault("salt", secrets.token_hex(16))
        save_config(cfg)
        say(f"saved {CONFIG_FILE}")
        return 0
    cfg = load_config()
    if not cfg or not cfg.get("url") or not cfg.get("key"):
        if a.dry_run:
            cfg = {"url": "", "key": "", "salt": "dry-run"}
        else:
            say("not set up: run  python central_sync.py --setup URL KEY")
            return 2
    t0 = time.time()
    stamp = datetime.now().strftime(eng.FMT)
    try:
        sent = sync(cfg, a.ledger or eng.LEDGER, a.dry_run)
    except (urllib.error.URLError, OSError) as e:
        eng.log_line(f"{stamp} central sync: server not reachable ({e}); will retry")
        say(f"server not reachable: {e}")
        return 1
    except Exception:
        eng.log_line(f"{stamp} central sync FAILED\n{traceback.format_exc()}")
        raise
    summary = ", ".join(f"{k} {v}" for k, v in sent.items() if v) or "nothing new"
    eng.log_line(f"{stamp} central sync{' (dry run)' if a.dry_run else ''}: {summary} in {time.time() - t0:.1f}s")
    say(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
