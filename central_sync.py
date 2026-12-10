"""Send this system's usage to the central report (docs/central.md).

  python central_sync.py --setup https://report.example.ir KEY   (once: the server address and this system's key, from the server's owner)
  python central_sync.py                                  (every 5 minutes: read new log lines, send what the server has not had)
  python central_sync.py --dry-run                        (count what would be sent, and write one sample batch to data/)
  python central_sync.py --projects                       (this system's projects, and which are left out of the central report)
  python central_sync.py --exclude NAME [NAME ...]        (leave these projects out of the central report; --include undoes it)
  python central_sync.py --name LOCAL "PUBLIC"             (the name the central report shows for a project; "" takes it back)

What leaves this computer: one row per API response (time, model, token counts, effort, skill and agent type), tool calls
(tool name, error flag, lines changed), subagent runs (type and requested model), compactions and API errors, refused
requests, the official usage numbers and the plan. What never leaves it: project names, folder paths, session titles,
subagent descriptions and tool error texts. Sessions and log files are sent as salted hashes, so the server can tell two
sessions apart but cannot name them; the server labels every row with the system name its key belongs to. The account each
row was sent with goes as a hash without a salt (usage_engine.account_id), the same on every system, so the server can keep
each account's limit apart (2026-10-07).

Each session also goes with a salted hash of its project (session_projects, 2026-10-07): never the project's name, only
which sessions belong to one project, so the server's page «نام‌گذاری پروژه‌ها» can show this system's projects under
aliases like «پروژهٔ ۳», tell them apart by when and how much they were used, name them or leave one out, and the
report give each project's share. The name stays on this computer, unless it is given a public name here (--name, 2026-10-13):
then only that public name is sent, beside the project's hash, and the central report shows it in place of «پروژهٔ n» (a
name the owner gives on the server's page comes first). The local name never leaves this computer.

A project left out (--exclude, for work that has nothing to do with what the central report is for) is still sent, as
numbers like the rest, together with the hashed list of its sessions: the account's weekly limit counts it, so the server
needs it for the limit, the estimate and the forecast. The central report then leaves it out of everything it shows and
says how much it left out; the owner can count it in again there. The names of left-out projects never leave this computer.

The settings live in data/central.json (outside git: project names must never reach the public repository). What was sent
is remembered in the ledger's `meta` table, so a failed run is simply retried by the next one, and sending a row twice never
counts it twice on the server.
"""
import argparse
import gzip
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pulse import usage_engine as eng  # noqa: E402

CONFIG_FILE = os.path.join(eng.ROOT, "data", "central.json")
BATCH = 3000
RESEND_HOURS = 3  # rows this recent are sent again if they changed: a response or tool call can still be completed by a later log line

# Each table: the columns sent (local names; a function of the row for the anonymised ones), its time column, and how
# rows are picked: "rowid" = new rows only (plus recent ones again when `recent`), "all" = the whole table every run.
TABLES = {
    "plan_history": {"cols": "observed_utc, account_uuid, tier, org_type, subscription_created_at, account", "mode": "all"},
    "usage_snapshots": {"cols": "fetched_ms, fetched_utc, window_start, window_end, percent, claude_code_share, raw, account", "mode": "rowid"},
    "limit_events": {"cols": "key, ts, kind, text, session, account", "mode": "rowid"},
    "agent_runs": {"cols": "source, session, agent_id, agent_type, requested_model, tool_use_id, shape, depth", "mode": "rowid"},
    "session_events": {"cols": "key, ts, session, is_subagent, kind, a, b, c, text", "mode": "rowid"},
    "responses": {"cols": "key, ts, session, is_subagent, model, speed, input, output, cache_write_5m, cache_write_1h, cache_read, "
                          "web_search, web_fetch, source, effort, thinking, skill, agent, account", "mode": "rowid", "recent": "ts"},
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
        r[1] = eng.user_id(r[1])  # unsalted, like the account: the same user on two systems is one user on the server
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


def excluded(conn, cfg):
    """(slugs, names not found) of the projects this system leaves out, matched by the name the local report shows or the slug."""
    want = [str(x) for x in (cfg.get("exclude") or [])]
    low = {x.lower() for x in want}
    names = eng.project_names(conn)
    slugs = {sl for sl, n in names.items() if n.lower() in low or eng.dashed(n).lower() in low or sl.lower() in low}
    found = {names[sl].lower() for sl in slugs} | {eng.dashed(names[sl]).lower() for sl in slugs} | {sl.lower() for sl in slugs}
    return slugs, [x for x in want if x.lower() not in found]


def excluded_sessions(conn, cfg, an):
    """The hashed sessions of the left-out projects: the server marks every row of these sessions as left out."""
    slugs, _ = excluded(conn, cfg)
    sess = set()
    if slugs:
        q = ",".join("?" * len(slugs))
        for t in ("responses", "tool_calls", "agent_runs", "session_events", "limit_events"):
            sess.update(r[0] for r in conn.execute(f"SELECT DISTINCT session FROM {t} WHERE project IN ({q})", sorted(slugs)) if r[0])
    return sorted(an.h(x) for x in sess), len(slugs)


def named(conn, cfg):
    """({slug: public name}, local names not found) of the projects given a public name with --name, matched like --exclude."""
    want = {str(k): str(v).strip() for k, v in (cfg.get("names") or {}).items() if str(v).strip()}
    names = eng.project_names(conn)
    out, found = {}, set()
    for local, public in want.items():
        lo = local.lower()
        for sl, n in names.items():
            if lo in (n.lower(), eng.dashed(n).lower(), sl.lower()):
                out[sl] = public
                found.add(local)
    return out, [x for x in want if x not in found]


def session_projects(conn, an):
    """[(session hash, project hash)] of every session with a response: which sessions are one project, without its name."""
    return [(an.h(sess), an.h(proj)) for sess, proj in conn.execute(
        "SELECT session, MIN(project) FROM responses WHERE session IS NOT NULL GROUP BY session")]


def cursor_get(conn, table):
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("central_rowid_" + table,)).fetchone()
    return int(row[0]) if row else 0


def cursor_set(conn, table, v):
    conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("central_rowid_" + table, str(v)))


def row_hash(row):
    return hashlib.sha256(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


def batches(conn, table, an, since):
    """(rows, max rowid, marks) batches of what the server has not had yet, oldest first. A recent row (`since` or later) that
    was sent before goes again only if it changed since then (2026-10-07: before, every recent row went again every run,
    which was ~30x the new data); `marks` are the (table, key, hash, ts) of the recent rows, recorded once the batch is in."""
    t = TABLES[table]
    if t["mode"] == "all":
        rows = conn.execute(f"SELECT {t['cols']} FROM {table}").fetchall()
        if rows:
            yield [shape_row(table, r, an) for r in rows], None, []
        return
    cur = cursor_get(conn, table)
    rec = t.get("recent")

    def marked(shaped):
        """[(row, mark or None)]: a mark for each row recent enough to be sent again later."""
        return [(r, (table, r[0], row_hash(r), r[1]) if rec and r[1] and r[1] >= since else None) for r in shaped]
    if rec and cur:
        old = dict(conn.execute("SELECT k, h FROM central_sent WHERE tbl=?", (table,)))
        rows = conn.execute(f"SELECT {t['cols']} FROM {table} WHERE rowid<=? AND {rec}>=?", (cur, since)).fetchall()
        todo = [(r, m) for r, m in marked([shape_row(table, r, an) for r in rows]) if m and old.get(m[1]) != m[2]]
        for i in range(0, len(todo), BATCH):
            part = todo[i:i + BATCH]
            yield [r for r, _ in part], None, [m for _, m in part]
    while True:
        rows = conn.execute(f"SELECT rowid, {t['cols']} FROM {table} WHERE rowid>? ORDER BY rowid LIMIT ?", (cur, BATCH)).fetchall()
        if not rows:
            return
        cur = rows[-1][0]
        part = marked([shape_row(table, r[1:], an) for r in rows])
        yield [r for r, _ in part], cur, [m for _, m in part if m]


def post(cfg, payload):
    payload["client"] = eng.SYNC_VERSION  # the server shows which systems run an older copy of this tool
    body = gzip.compress(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    SENT_BYTES[0] += len(body)
    req = urllib.request.Request(cfg["url"].rstrip("/") + "/api/push", data=body, method="POST", headers={
        "Content-Type": "application/json", "Content-Encoding": "gzip", "Authorization": "Bearer " + cfg["key"],
        "User-Agent": "claudepulse-sync/1"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.loads(resp.read().decode("utf-8"))


def refresh(conn):
    """What the hourly run does to the ledger, without the reports: new log lines, the official number and the plan."""
    settings = eng.load_settings()
    live = eng.read_live_snapshot(fetch=settings.get("fetch_usage", True))
    cloud = eng.fetch_cloud(conn) if settings.get("fetch_cloud", True) else None
    conn.execute("BEGIN IMMEDIATE")
    try:
        stats = {}
        eng.ingest(conn, stats)
        eng.store_cloud(conn, cloud, stats)
        if live:
            eng.record_snapshot(conn, live)
        eng.record_account(conn, eng.read_account())
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return stats


SENT_BYTES = [0]


def sync(cfg, ledger, dry_run=False):
    conn = eng.open_ledger(ledger)
    try:
        refresh(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS central_sent (tbl TEXT, k TEXT, h TEXT, ts TEXT, PRIMARY KEY (tbl, k))")
        since = (datetime.now(timezone.utc) - timedelta(hours=RESEND_HOURS)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        conn.execute("DELETE FROM central_sent WHERE ts<?", (since,))
        an = Anon(cfg["salt"])
        sent = {}
        if not dry_run and not conn.execute("SELECT 1 FROM meta WHERE key='central_accounts_v1'").fetchone():
            # once (2026-10-07): every row again, now with its account; the server only adds the account to rows it has
            for t in ("usage_snapshots", "limit_events", "responses"):
                cursor_set(conn, t, 0)
            conn.execute("DELETE FROM central_sent")
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('central_accounts_v1', ?)", (datetime.now().strftime(eng.FMT),))
        SENT_BYTES[0] = 0
        # first, so the rows sent below are filed under the right side; sent again only when it changes
        rows, nproj = excluded_sessions(conn, cfg, an)
        stamp = hashlib.sha256(json.dumps([rows, nproj, cfg["url"]]).encode()).hexdigest()
        old = conn.execute("SELECT value FROM meta WHERE key='central_excluded'").fetchone()
        if dry_run:
            sent["excluded_sessions"] = len(rows)
        elif not old or old[0] != stamp:
            res = post(cfg, {"version": 1, "table": "excluded_sessions", "rows": [[r] for r in rows], "projects": nproj})
            if not res.get("ok"):
                raise RuntimeError(f"server refused excluded_sessions: {res}")
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('central_excluded', ?)", (stamp,))
            sent["excluded_sessions"] = len(rows)
        # then each session's project hash, before the rows, so the server files a new session under its project at once;
        # only pairs it has not had (kept in central_sent with a time that is never pruned)
        old = dict(conn.execute("SELECT k, h FROM central_sent WHERE tbl='session_projects'"))
        todo = [(k, h) for k, h in session_projects(conn, an) if old.get(k) != h]
        if dry_run:
            sent["session_projects"] = len(todo)
        for i in range(0, len(todo) if not dry_run else 0, BATCH * 5):
            part = todo[i:i + BATCH * 5]
            try:
                res = post(cfg, {"version": 1, "table": "session_projects", "rows": [list(x) for x in part]})
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                sent["session_projects_not_taken"] = len(todo)  # a server older than the panel: the rows still go, this waits
                break
            if not res.get("ok"):
                raise RuntimeError(f"server refused session_projects: {res}")
            conn.executemany("INSERT OR REPLACE INTO central_sent VALUES ('session_projects',?,?,'9999')", part)
            sent["session_projects"] = sent.get("session_projects", 0) + len(part)
        # the public names given with --name, all of them, only when they change (an older server answers 400 and they wait)
        pub, _ = named(conn, cfg)
        rows = [[an.h(sl), n] for sl, n in sorted(pub.items())]
        stamp = hashlib.sha256(json.dumps([rows, cfg["url"]]).encode()).hexdigest()
        old = conn.execute("SELECT value FROM meta WHERE key='central_names'").fetchone()
        if dry_run:
            sent["project_names"] = len(rows)
        elif (rows or old) and (not old or old[0] != stamp):
            try:
                res = post(cfg, {"version": 1, "table": "project_names", "rows": rows})
            except urllib.error.HTTPError as e:
                if e.code != 400:
                    raise
                res = None
                sent["project_names_not_taken"] = len(rows)
            if res is not None:
                if not res.get("ok"):
                    raise RuntimeError(f"server refused project_names: {res}")
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('central_names', ?)", (stamp,))
                sent["project_names"] = len(rows)
        for table in TABLES:
            for rows, top, marks in batches(conn, table, an, since):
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
                if marks:
                    conn.executemany("INSERT OR REPLACE INTO central_sent VALUES (?,?,?,?)", marks)
                if top is not None:
                    cursor_set(conn, table, top)
        if not dry_run:
            sent["bytes"] = SENT_BYTES[0]
        return sent
    finally:
        conn.close()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--setup", nargs=2, metavar=("URL", "KEY"), help="save the server address and this system's key")
    ap.add_argument("--dry-run", action="store_true", help="count what would be sent and write samples to data/, send nothing")
    ap.add_argument("--projects", action="store_true", help="list this system's projects and which are left out of the central report")
    ap.add_argument("--exclude", nargs="+", metavar="NAME", help="leave these projects out of the central report")
    ap.add_argument("--include", nargs="+", metavar="NAME", help="count these projects in the central report again")
    ap.add_argument("--name", nargs=2, action="append", metavar=("LOCAL", "PUBLIC"),
                    help='the name the central report shows for a project (only PUBLIC is sent); PUBLIC "" takes it back')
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
    if a.exclude or a.include or a.projects or a.name:
        cfg = load_config() or {}
        if a.name:
            nm = dict(cfg.get("names") or {})
            for local, public in a.name:
                public = public.strip()
                if len(public) > 60:
                    print(f"a public name may have at most 60 characters: {public!r}")
                    return 2
                if public:
                    nm[local] = public
                else:
                    nm.pop(local, None)
            cfg["names"] = nm
            save_config(cfg)
        ex = [x for x in (cfg.get("exclude") or [])]
        for x in a.exclude or []:
            if x.lower() not in {y.lower() for y in ex}:
                ex.append(x)
        drop = {x.lower() for x in a.include or []}
        ex = [x for x in ex if x.lower() not in drop]
        if a.exclude or a.include:
            cfg["exclude"] = ex
            save_config(cfg)
        conn = eng.open_ledger(a.ledger or eng.LEDGER)
        try:
            slugs, missing = excluded(conn, cfg)
            pub, nmissing = named(conn, cfg)
            names = eng.project_names(conn)
            counts = dict(conn.execute("SELECT project, count(*) FROM responses GROUP BY project"))
        finally:
            conn.close()
        print("projects (responses in the ledger; [left out] = not counted in the central report):")
        for sl, n in sorted(names.items(), key=lambda kv: kv[1].lower()):
            print(f"  {'[left out] ' if sl in slugs else '           '}{n}  ({counts.get(sl, 0):,})" + (f"  -> shown as {pub[sl]!r}" if sl in pub else ""))
        for x in missing:
            print(f"  no project named {x!r} here yet; it will be left out once it appears")
        for x in nmissing:
            print(f"  no project named {x!r} here yet; its public name goes once it appears")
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
    except sqlite3.OperationalError as e:
        if "locked" not in str(e):
            eng.log_line(f"{stamp} central sync FAILED\n{traceback.format_exc()}")
            raise
        # the hourly run held the ledger's write lock past the busy timeout (2026-12-09); nothing is lost, the next run sends it
        eng.log_line(f"{stamp} central sync: ledger busy ({e}); will retry")
        say(f"ledger busy: {e}")
        return 1
    except Exception:
        eng.log_line(f"{stamp} central sync FAILED\n{traceback.format_exc()}")
        raise
    nb = sent.pop("bytes", None)
    summary = (", ".join(f"{k} {v}" for k, v in sent.items() if v) or "nothing new") + (f"; {nb / 1024:.1f} KB sent" if nb else "")
    if eng.FETCH_STATUS[0] not in (None, "skip", "no-token", "token-expired"):
        summary += f"; official number fetched: {eng.FETCH_STATUS[0]}"
    if eng.CLOUD_STATUS[0]:
        summary += f"; cloud sessions fetched: {eng.CLOUD_STATUS[0]}"
    eng.log_line(f"{stamp} central sync{' (dry run)' if a.dry_run else ''}: {summary} in {time.time() - t0:.1f}s")
    say(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
