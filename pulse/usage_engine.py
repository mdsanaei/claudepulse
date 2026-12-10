"""Counting engine of the weekly Claude Code usage report (Python 3.12, standard library only).

Reads Claude Code's JSONL logs incrementally into a durable SQLite ledger, then builds the report
data (the contract of sample-data.json) from the ledger alone.
"""
import base64
import bisect
import collections
import csv
import functools
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import threading
import time
import unicodedata
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the repository folder (this file is in pulse/)
HOME = os.path.expanduser("~")
LOGS = os.path.join(HOME, ".claude", "projects")
if os.name == "nt" and not LOGS.startswith("\\\\"):
    # Claude Code's folder names can push a log file's path past Windows' 260-character limit (the desktop app's scratch
    # folders give ~270): without long paths turned on in Windows, open() then fails and ingest skipped every such file in
    # silence, leaving the reports empty (issue #1, 2026-12-06). The extended-length prefix lifts the limit; os.scandir
    # carries it into each entry's path. The keys stored in `files` are built from the names only, so they do not change.
    LOGS = "\\\\?\\" + os.path.abspath(LOGS)
CONFIG = os.path.join(HOME, ".claude.json")
# Claude Code's sign-in on this system; its accessToken is used, read-only and never refreshed, to fetch the official number
# (fetch_usage, 2026-10-24). It never leaves the system and is never written anywhere.
CREDENTIALS = os.path.join(HOME, ".claude", ".credentials.json")
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
FETCHED_FILE = os.path.join(ROOT, "data", "fetched-usage.json")  # the last number fetched, shaped like Claude Code's own cache
FETCH_EVERY_MIN = 15
FETCH_STATUS = [None]  # what the last read_live_snapshot(fetch=True) did, for the run log
# Claude Code's cloud sessions (claude.ai/code, the phone app), read with the same sign-in (fetch_cloud, 2026-10-26)
CLOUD_API = "https://api.anthropic.com"
CLOUD_BETA = "ccr-byoc-2025-07-29"
CLOUD_BUDGET_S = 120  # at most this long fetching per run; the sessions left over are fetched by the next one
CLOUD_STATUS = [None]  # what the last fetch_cloud did, for the run log
LEDGER = os.path.join(ROOT, "data", "usage-ledger.sqlite")
# The version of the central sync (central_sync.py), sent with every push so the central server can show which systems run an
# older copy; raise it whenever the sync changes in a way a system should pick up.
SYNC_VERSION = "2026-10-24"  # the sync fetches the official number itself (2026-10-24)
PRICES_FILE = os.path.join(ROOT, "prices.json")
SETTINGS_FILE = os.path.join(ROOT, "report-settings.json")
RUNLOG = os.path.join(ROOT, "data", "run-log.txt")
# names given to accounts (account_names); the central server keeps its own beside its ledger. Never in git.
ACCOUNT_NAMES_FILE = os.path.join(ROOT, "data", "account-names.json")
# what the owner gives by hand about an account (2026-10-11): {id: {"price": monthly dollars, for a plan without one
# (account_price); "renews": the next renewal date from Claude's billing page (account_renewal)}}. The central server keeps
# its own beside its ledger. Never in git.
ACCOUNT_SETTINGS_FILE = os.path.join(ROOT, "data", "account-settings.json")

DEFAULT_SETTINGS = {
    "alerts_enabled": True,
    "thresholds": [80, 95],
    "forecast_alert": True,
    "fallback_reset": {"weekday": "Tuesday", "hour": 17, "minute": 30},
    "system_name": "",
    "fetch_usage": False,
    "fetch_cloud": False,
    "plans": [
        {"match": "max_20x", "name": "Max 20x", "monthly_usd": 200},
        {"match": "max_5x", "name": "Max 5x", "monthly_usd": 100},
        {"match": "pro", "name": "Pro", "monthly_usd": 20},
    ],
    "old_model_alerts": True,
    "old_model_min_pct_points": 1.0,
    "old_model_ignore": [],
    "viewer_port": 8765,
    "efficiency": {},
}
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
FMT = "%Y-%m-%d %H:%M:%S"

SCHEMA = """
CREATE TABLE IF NOT EXISTS responses (
  key TEXT PRIMARY KEY, ts TEXT NOT NULL, project TEXT, session TEXT, is_subagent INTEGER,
  model TEXT, speed TEXT, input INTEGER, output INTEGER, cache_write_5m INTEGER, cache_write_1h INTEGER,
  cache_read INTEGER, web_search INTEGER, web_fetch INTEGER, source TEXT);
CREATE INDEX IF NOT EXISTS responses_ts ON responses(ts);
CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, mtime REAL, offset INTEGER);
CREATE TABLE IF NOT EXISTS session_titles (session TEXT PRIMARY KEY, kind TEXT, title TEXT);
CREATE TABLE IF NOT EXISTS usage_snapshots (
  fetched_ms INTEGER PRIMARY KEY, fetched_utc TEXT, window_start TEXT, window_end TEXT,
  percent REAL, claude_code_share REAL, raw TEXT);
CREATE TABLE IF NOT EXISTS alerts_sent (window_end TEXT, kind TEXT, sent_at TEXT, detail TEXT, PRIMARY KEY (window_end, kind));
CREATE TABLE IF NOT EXISTS limit_events (key TEXT PRIMARY KEY, ts TEXT NOT NULL, kind TEXT, text TEXT, project TEXT, session TEXT);
CREATE INDEX IF NOT EXISTS limit_events_ts ON limit_events(ts);
CREATE TABLE IF NOT EXISTS plan_history (observed_utc TEXT PRIMARY KEY, account_uuid TEXT, tier TEXT, org_type TEXT,
  subscription_created_at TEXT);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS agent_runs (source TEXT PRIMARY KEY, project TEXT, session TEXT, agent_id TEXT, agent_type TEXT,
  description TEXT, requested_model TEXT, tool_use_id TEXT, shape TEXT, depth INTEGER);
CREATE TABLE IF NOT EXISTS tool_calls (id TEXT PRIMARY KEY, ts TEXT, project TEXT, session TEXT, is_subagent INTEGER, source TEXT,
  name TEXT, response_key TEXT, is_error INTEGER DEFAULT 0, lines_add INTEGER DEFAULT 0, lines_rm INTEGER DEFAULT 0, err TEXT);
CREATE INDEX IF NOT EXISTS tool_calls_ts ON tool_calls(ts);
CREATE TABLE IF NOT EXISTS session_events (key TEXT PRIMARY KEY, ts TEXT NOT NULL, project TEXT, session TEXT, is_subagent INTEGER,
  kind TEXT, a INTEGER, b INTEGER, c INTEGER, text TEXT);
CREATE INDEX IF NOT EXISTS session_events_ts ON session_events(ts);
CREATE TABLE IF NOT EXISTS project_paths (project TEXT PRIMARY KEY, cwd TEXT);
CREATE TABLE IF NOT EXISTS session_accounts (session TEXT, ts TEXT, account TEXT, PRIMARY KEY (session, ts));
"""
# columns added to responses on 2026-10-06 (efficiency analysis); older ledgers get them with ALTER TABLE
RESPONSE_EXTRA = [("effort", "TEXT"), ("thinking", "INTEGER"), ("skill", "TEXT"), ("agent", "TEXT")]
TOKEN_TYPES = ["input", "output", "cache_write_5m", "cache_write_1h", "cache_read"]
# tables whose rows say which account they belong to (2026-10-07, docs/engine.md#accounts): column `account`
ACCOUNT_TABLES = ("responses", "limit_events", "usage_snapshots", "plan_history")


# ---------------------------------------------------------------- helpers
def utc_str(ts):
    d = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def to_utc_str(naive_local):
    return naive_local.astimezone().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@functools.lru_cache(maxsize=256)
def norm_model(m):
    m = (m or "").split("[")[0]
    return re.sub(r"-\d{8}$", "", m)


@functools.lru_cache(maxsize=None)
def local_s(ts):
    """local() for the ledger's own UTC strings, memoised: the same few hundred thousand timestamps are converted on every build."""
    return local(ts)


@functools.lru_cache(maxsize=512)
def short(slug):
    return re.sub(r"^[a-zA-Z]--(AI-)?(WebProjects-|OtherProjects-)?(\d{6}-)?", "", slug)


def cwd_slug(cwd):
    """Claude Code's slug of a folder: every UTF-16 unit but a-z, A-Z, 0-9 becomes «-»."""
    return "".join(c if c.isascii() and c.isalnum() else "--" if ord(c) > 0xFFFF else "-" for c in cwd)


def path_slug(slug, cwd):
    """The slug with the letters Claude Code turned into dashes put back (a Persian folder name, 2026-10-08), so «Notes/پروژه»,
    whose slug is «Notes------», is named «Notes-پروژه». Taken from the folder the slug was made from (project_paths.cwd),
    only when that folder gives exactly this slug; the slug's own ASCII is kept, so a name with no such letters is unchanged."""
    if not cwd or cwd.isascii() or cwd_slug(cwd).lower() != slug.lower():
        return slug  # nothing to put back, or not this slug's folder (a long path Claude Code shortened)
    out, i = [], 0
    for c in cwd:
        n = 2 if ord(c) > 0xFFFF else 1
        out.append(c if n == 1 and not c.isascii() and (c == "\u200c" or unicodedata.category(c)[0] in "LMN") else slug[i:i + n])
        i += n
    return "".join(out)


def dashed(name):
    """A name as it was before path_slug: every non-ASCII character a dash. Settings written with the old name still match."""
    return re.sub(r"[^\x00-\x7f]", "-", name)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return json.load(f)
    except Exception:
        return default


def load_settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(load_json(SETTINGS_FILE, {}) or {})
    given = load_json(ACCOUNT_SETTINGS_FILE, {}) or {}
    for key, field in (("account_prices", "price"), ("account_renews", "renews")):
        v = {a: g[field] for a, g in given.items() if isinstance(g, dict) and g.get(field)}
        if v:
            s[key] = {**(s.get(key) or {}), **v}
    return s


def load_prices():
    p = load_json(PRICES_FILE, {})
    return p


def fname(s, limit=80):
    """A file name made from a project's name. A long name (the desktop app's scratch folders give ~190 characters) would
    push the CSV's path past Windows' 260-character limit and stop the run, so it keeps only its last characters, where
    such names differ, and a short hash of the whole name so two of them never share a file."""
    s = re.sub(r'[<>:"/\\|?*]', "_", s)
    if len(s) > limit:
        s = s[-(limit - 9):].lstrip("-_ ") + "-" + hashlib.sha256(s.encode("utf-8")).hexdigest()[:8]
    return s


# ---------------------------------------------------------------- pricing
FAMILY = re.compile(r"^claude-(opus|sonnet|haiku|fable|mythos)-(\d+)(?:-(\d+))?$")


def model_version(m):
    """(family, (major, minor)) of a Claude model name such as claude-opus-5-5, or (None, None)."""
    g = FAMILY.match(norm_model(m))
    return (g.group(1), (int(g.group(2)), int(g.group(3) or 0))) if g else (None, None)


class Pricer:
    def __init__(self, prices):
        self.models = {k: dict(v) for k, v in prices.get("models", {}).items()}
        self.m5 = float(prices.get("cache_write_5m_multiplier", 1.25))
        self.m1 = float(prices.get("cache_write_1h_multiplier", 2.0))
        self.fast = float(prices.get("fast_multiplier", 2.0))
        self.source = prices.get("source", "")
        self.released = {k: local(v["released"]) for k, v in self.models.items() if v.get("released")}
        self.seen = {}         # model -> first response in the ledger (local time)
        self.provisional = {}  # model seen in use but missing from prices.json -> the model whose prices it borrows
        self.learned = False
        self._succ = {}        # model -> [(available from, candidate)], newest first: successor() is asked once per response

    def learn(self, conn):
        """Once per build (2026-10-07): when each model was first used, and a provisional price for a model that is in use but
        not yet in prices.json — the prices of the newest known model of its family below it (or above it, failing that) —
        so a newly released model is neither free nor invisible until someone edits the file."""
        if self.learned:
            return
        self.learned = True
        for m, t in conn.execute("SELECT model, MIN(ts) FROM responses GROUP BY model"):
            n = norm_model(m)
            if not t or n == "<synthetic>":
                continue
            t = local_s(t)
            if n not in self.seen or t < self.seen[n]:
                self.seen[n] = t
        for n in sorted(self.seen):
            if n in self.models:
                continue
            fam, ver = model_version(n)
            if not fam:
                continue
            kin = [(model_version(k)[1], k) for k in self.models if model_version(k)[0] == fam and not self.models[k].get("provisional")]
            if not kin:
                continue
            below = [x for x in kin if x[0] < ver]
            base = max(below)[1] if below else min(kin)[1]
            self.models[n] = {"input": self.models[base]["input"], "output": self.models[base]["output"],
                              "cache_read": self.models[base]["cache_read"], "provisional": base}
            self.provisional[n] = base
        self._succ.clear()

    def available(self, model):
        """When a model could first be used: `released` in prices.json, else its first response in the ledger."""
        n = norm_model(model)
        return self.released.get(n) or self.seen.get(n)

    def cost(self, model, inp, out, w5, w1, rd, speed):
        p = self.models.get(norm_model(model))
        if p is None:
            return 0.0, False
        i, o, r = p["input"], p["output"], p["cache_read"]
        c = (inp * i + out * o + w5 * i * self.m5 + w1 * i * self.m1 + rd * r) / 1e6
        if speed == "fast":
            c *= self.fast
        return c, True

    def type_costs(self, model, v, speed):
        """Cost of each token type (TOKEN_TYPES order); zeros for an unknown model."""
        p = self.models.get(norm_model(model))
        if p is None:
            return [0.0] * 5
        f = self.fast if speed == "fast" else 1.0
        i, o, r = p["input"], p["output"], p["cache_read"]
        return [v[0] * i * f / 1e6, v[1] * o * f / 1e6, v[2] * i * self.m5 * f / 1e6, v[3] * i * self.m1 * f / 1e6, v[4] * r * f / 1e6]

    def successor(self, model, ts=None):
        """The newest model of the same family with a higher version (or the `superseded_by` of prices.json and its own
        successors). With `ts`, only a model already available at that moment counts (2026-10-07, at the owner's request:
        a response is old only if something newer existed when it was sent, with no grace period); without it, any model
        known or seen in use."""
        n = norm_model(model)
        c = self._succ.get(n)
        if c is None:
            fam, ver = model_version(n)
            cands, todo = set(), [n]
            while todo:  # explicit superseded_by links, followed through
                s_ = (self.models.get(todo.pop()) or {}).get("superseded_by")
                if s_ in self.models and s_ not in cands and s_ != n:
                    cands.add(s_)
                    todo.append(s_)
            if fam:
                cands |= {k for k in self.models if model_version(k)[0] == fam and model_version(k)[1] > ver}
            order = sorted(cands, key=lambda k: (model_version(k)[1] or (0, 0), k in self.models and not self.models[k].get("provisional")),
                           reverse=True)
            c = self._succ[n] = [(self.available(k), k) for k in order]
        for av, k in c:
            if ts is None or (av is not None and av <= ts):
                return k
        return None


_new_rec = object.__new__


class Rec:
    """One response as a build holds it (2026-10-22): fixed fields in place of a dict of twenty-odd keys, read and written
    like one (`r["cost"]`, `r.get("w")`, `"rf" in r`, `r.pop("_ctx", None)`). A build holds every response of several
    windows at once; as dicts they took about 2 KB each (to_real's four keys made every dict double its table) and a single
    build reached 300 MB, which filled the central server's memory (private/memory-incident-2026-10-21.md)."""
    __slots__ = ("ts", "proj", "sess", "sub", "speed", "v", "ok", "web", "src", "eff", "th", "skill", "acct", "model", "m0", "mn",
                 "cost", "cost0", "cs", "tc", "rf", "cost_api", "cost0_api", "cs_api", "w", "_ctx")
    __getitem__ = object.__getattribute__
    __setitem__ = object.__setattr__

    def __init__(self, **kw):
        for k, v in kw.items():
            object.__setattr__(self, k, v)

    @staticmethod
    def of(t, proj, sess, acct, v, ok, wi, sub=None, speed=None, src=None, eff=None, th=None, skill=None, web=None, full=True):
        """A record from a loaded row without the keyword constructor, which took most of a warm build's loading (2026-10-24):
        the fields set are the same as `Rec(ts=t, …, **wi)` with or without the session-level ones (`full`), and `web` only
        when given."""
        r = _new_rec(Rec)
        r.ts = t; r.proj = proj; r.sess = sess; r.acct = acct; r.v = v; r.ok = ok
        r.model = wi["model"]; r.m0 = wi["m0"]; r.mn = wi["mn"]; r.cost = wi["cost"]; r.cost0 = wi["cost0"]; r.cs = wi["cs"]
        r.tc = wi["tc"]
        if full:
            r.sub = sub; r.speed = speed; r.src = src; r.eff = eff; r.th = th; r.skill = skill
        if web is not None:
            r.web = web
        return r

    def __contains__(self, k):
        return hasattr(self, k)

    def get(self, k, d=None):
        return getattr(self, k, d)

    def pop(self, k, d=None):
        v = getattr(self, k, d)
        if hasattr(self, k):
            delattr(self, k)
        return v


ROW_COLS = ("ts,project,session,is_subagent,model,speed,input,output,cache_write_5m,cache_write_1h,cache_read,web_search,web_fetch,"
            "source,effort,thinking,skill,account")


def base_row(row, S):
    """A `responses` row (ROW_COLS) as the builders read it: (ts, local time, project, session, subagent, model, speed, tokens,
    web, source, effort, thinking, skill, account), with one copy of each repeated string (S)."""
    ts, proj, sess, sub, model, speed, i, o, w5, w1, rd, wsr, wfr, src, eff, th, skill, acct = row
    return (ts, local_s(ts), S(proj, proj), S(sess, sess), bool(sub), S(model, model), S(speed, speed), [i, o, w5, w1, rd], (wsr, wfr),
            S(src, src), S(eff, eff), th, S(skill, skill), S(acct, acct))


def priced(pricer, b, scen):
    """A base row's price: (known model, what_if's fields)."""
    c, ok = pricer.cost(b[5], *b[7], b[6])
    return ok, what_if(pricer, b[5], b[1], tuple(b[7]), b[6], c, scen)


def load_rows(conn, pricer, scen, lo, hi=None):
    """Every response with lo <= ts (< hi), UTC strings, in the ledger's order (ts, then rowid), each a base row (base_row)
    plus its price (priced). From a Mirror when the build has one (2026-10-24), else from SQL."""
    if isinstance(conn, MirrorConn):
        yield from conn.mirror.rows(pricer, scen, lo, hi)
        return
    S = {}.setdefault  # one copy of each repeated string (2026-10-22, see Rec)
    sql = f"SELECT {ROW_COLS} FROM responses WHERE ts>=?" + (" AND ts<?" if hi else "") + " ORDER BY ts"
    for row in conn.execute(sql, (lo, hi) if hi else (lo,)):
        b = base_row(row, S)
        yield b + priced(pricer, b, scen)


class QueryRows:
    """A memoised query's rows, read like the cursor it stands for (iteration, fetchone, fetchall)."""
    __slots__ = ("rows",)

    def __init__(self, rows):
        self.rows = rows

    def __iter__(self):
        return iter(self.rows)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class MirrorConn:
    """A build's connection in a process that keeps a Mirror: its SELECTs are answered from the mirror's memo, and load_rows
    takes the records from the mirror; anything else goes to the connection itself."""

    def __init__(self, conn, mirror):
        self._c, self.mirror = conn, mirror

    def execute(self, sql, params=()):
        head = sql.lstrip()[:6].upper()
        if head == "SELECT" or (head == "PRAGMA" and "=" not in sql):
            return self.mirror.query(self._c, sql, params)
        return self._c.execute(sql, params)

    def __getattr__(self, k):
        return getattr(self._c, k)


class Mirror:
    """The ledger as a long-running process keeps it between builds (2026-10-24, after the owner waited up to 30 s for a page
    once he changed its period or projects): every response read and converted once, priced once per set of prices and view,
    and every SELECT a build makes answered once until the ledger changes. Until then every build read and priced from SQL
    the records of every window it touched, 30,000 to 145,000 of them for any page, which was most of its time.

    Changes are seen through `PRAGMA data_version` on the mirror's own connection (it changes whenever another connection
    commits); then the memo is dropped, and the responses are compared per UTC day and account (count, rowids, token sums,
    the fields an upsert may fill or raise, the seconds of their timestamps) and only the days that differ are read again.
    Only the local viewer keeps one (`use_mirror`); the central server's memory is too small for it."""

    MEMO_ROWS = 400_000  # rows the query memo holds at most
    PRICED_MAX = 4       # sets of prices and views priced at once

    FP_SQL = ("SELECT substr(ts,1,10) d,account,count(*),min(rowid),max(rowid),total(rowid),total(input),total(output),"
              "total(cache_write_5m),total(cache_write_1h),total(cache_read),total(web_search),total(web_fetch),total(thinking),"
              "count(model),count(speed),count(effort),count(skill),"
              "total(CAST(substr(ts,12,2) AS INTEGER)*3600+CAST(substr(ts,15,2) AS INTEGER)*60+CAST(substr(ts,18) AS REAL)) "
              "FROM responses GROUP BY d,account ORDER BY d,account")

    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, timeout=120, isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA busy_timeout=120000")
        self.ver = None
        self.memo = collections.OrderedDict()
        self.memo_rows = 0
        self.days = {}   # UTC day -> (fingerprint, base rows in ledger order, their ts)
        self.order = []  # the days, sorted
        self.prices = collections.OrderedDict()  # (pricer_print, scen) -> {day: priced rows}
        self.S = {}.setdefault

    def sync(self):
        """Catch up with the ledger: nothing to do while no connection has committed since the last look."""
        with self.lock:
            ver = self.conn.execute("PRAGMA data_version").fetchone()[0]
            if ver == self.ver:
                return
            self.memo.clear()
            self.memo_rows = 0
            self.conn.execute("BEGIN")  # one snapshot: the sums and the rows read under them agree
            try:
                fps = collections.defaultdict(list)
                for row in self.conn.execute(self.FP_SQL):
                    fps[row[0]].append(row[1:])
                for d in [d for d in self.days if d not in fps]:
                    del self.days[d]
                    for p in self.prices.values():
                        p.pop(d, None)
                for d, fp in fps.items():
                    fp = tuple(fp)
                    if d in self.days and self.days[d][0] == fp:
                        continue
                    nd = (datetime.strptime(d, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
                    rows = [base_row(r, self.S) for r in self.conn.execute(
                        f"SELECT {ROW_COLS} FROM responses WHERE ts>=? AND ts<? ORDER BY ts, rowid", (d, nd))]
                    self.days[d] = (fp, rows, [b[0] for b in rows])
                    for p in self.prices.values():
                        p.pop(d, None)
            finally:
                self.conn.execute("COMMIT")
            self.order = sorted(self.days)
            self.ver = ver

    def query(self, conn, sql, params):
        key = (sql, tuple(params))
        with self.lock:
            hit = self.memo.get(key)
            if hit is not None:
                self.memo.move_to_end(key)
                return QueryRows(hit)
        rows = tuple(conn.execute(sql, params))
        if len(rows) <= self.MEMO_ROWS // 4:
            with self.lock:
                if key not in self.memo:
                    self.memo[key] = rows
                    self.memo_rows += len(rows) + 1
                    while self.memo_rows > self.MEMO_ROWS and self.memo:
                        self.memo_rows -= len(self.memo.popitem(last=False)[1]) + 1
        return QueryRows(rows)

    def rows(self, pricer, scen, lo, hi=None):
        """load_rows from memory: the days that hold [lo, hi), each priced the first time this set of prices and view asks."""
        pk = (pricer_print(pricer), bool(scen))
        with self.lock:
            pd = self.prices.get(pk)
            if pd is None:
                pd = self.prices[pk] = {}
                while len(self.prices) > self.PRICED_MAX:
                    self.prices.popitem(last=False)
            self.prices.move_to_end(pk)
            out = []
            i = bisect.bisect_left(self.order, lo[:10])
            while i < len(self.order) and (hi is None or self.order[i] <= hi[:10]):
                d = self.order[i]
                _, rows, tss = self.days[d]
                pr = pd.get(d)
                if pr is None:
                    pr = pd[d] = [priced(pricer, b, scen) for b in rows]
                a = bisect.bisect_left(tss, lo)
                z = bisect.bisect_left(tss, hi) if hi is not None else len(tss)
                out.extend(b + p for b, p in zip(rows[a:z], pr[a:z]))
                i += 1
        return out


MIRRORS = {}           # ledger path -> Mirror, in a process that keeps them
MIRROR_ON = [False]    # use_mirror() turns it on (the local viewer)


def use_mirror(on=True):
    MIRROR_ON[0] = on


def mirror_conn(conn, path):
    """The connection a build uses: wrapped in the ledger's Mirror (made on first use, caught up now) when this process keeps
    one, else as it is."""
    if not MIRROR_ON[0]:
        return conn
    path = os.path.abspath(path)
    m = MIRRORS.get(path)
    if m is None:
        m = MIRRORS[path] = Mirror(path)
    m.sync()
    return MirrorConn(conn, m)


def borrowed_from(snaps):
    """Where the window of the official number begins that a window without one of its own borrows its rate from
    (calibrate: the latest of at least 5 %), or None: a build must load that window's records too."""
    s = [s for s in snaps if s["percent"] is not None and s["percent"] >= 5]
    return local(s[-1]["window_start"]) if s else None


def what_if(pricer, model, t, v, speed, c, scen):
    """A record's model and cost, real and «what if» (2026-10-07): `cs` is what the
    response would have cost on the newest model of its family already out when it was sent, on the same tokens. `cost` and
    `model` are what the page shows (the «what if» ones when `scen`); `cost0` is always the real cost, which calibrates, since
    dollars per 1 % are a property of the limit, not of how it was used."""
    nx = pricer.successor(model, t)
    cs = pricer.cost(nx, *v, speed)[0] if nx else c
    shown = nx if (scen and nx) else model
    return {"model": norm_model(shown), "m0": norm_model(model), "mn": nx, "cost": cs if scen else c, "cost0": c, "cs": cs,
            "tc": pricer.type_costs(shown, tuple(v), speed)}


def to_real(rs, f):
    """Real dollars (2026-10-11, the owner's choice: «چرا محاسبات هزینه هر اکانت را مبتنی بر هزینه واقعی‌اش به من نمی‌دهی؟»).
    Once a page knows each record's % of the span's capacity and what 1 % of it costs on the subscription, `f(r)` is that
    record's real dollars per API-equivalent dollar; `cost`, `cost0`, `cs` and `tc` are multiplied by it, so every sum the page
    makes afterwards is real dollars, and the API figures stay as `*_api` for whatever calibrates. `rf` keeps the factor, for
    figures that reprice a record's tokens on another model."""
    for r in rs:
        k = f(r)
        if k is None or "rf" in r:
            continue
        r["rf"] = k
        for x in ("cost", "cost0", "cs"):
            r[x + "_api"] = r[x]
            r[x] *= k
        r["tc"] = [v * k for v in r["tc"]]


def api(r, k="cost"):
    """A record's API-equivalent dollars, whether or not to_real has turned it into real ones."""
    return r.get(k + "_api", r[k])


# ---------------------------------------------------------------- ledger
def open_ledger(path=LEDGER):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=120, isolation_level=None)
    conn.execute("PRAGMA busy_timeout=120000")
    conn.executescript(SCHEMA)
    have = {r[1] for r in conn.execute("PRAGMA table_info(responses)")}
    for col, typ in RESPONSE_EXTRA:
        if col not in have:
            conn.execute(f"ALTER TABLE responses ADD COLUMN {col} {typ}")
    for t in ACCOUNT_TABLES:
        if "account" not in {r[1] for r in conn.execute(f"PRAGMA table_info({t})")}:
            try:
                conn.execute(f"ALTER TABLE {t} ADD COLUMN account TEXT")
            except sqlite3.OperationalError:
                pass  # another connection added it a moment ago
    conn.execute("CREATE INDEX IF NOT EXISTS responses_account ON responses(account, ts)")
    return conn


def account_id(org_uuid):
    """The id a row's account goes by: Claude's organisation id (the subscription and its limits belong to it), hashed
    without a salt, so one account has the same id on every system and the central server can tell accounts apart without
    ever seeing the id itself (a random 122-bit uuid: the hash cannot be turned back into it)."""
    return hashlib.sha256(("claude-org:" + org_uuid).encode("utf-8")).hexdigest()[:16] if org_uuid else None


def user_id(account_uuid):
    """The same for the user account id kept in plan_history (sent to the central server in place of the id)."""
    return hashlib.sha256(("claude-account:" + account_uuid).encode("utf-8")).hexdigest()[:16] if account_uuid else None


def classify(rel):
    """rel = path parts below projects dir -> (slug, session, is_sub) or None."""
    n = len(rel)
    if n == 2 and rel[1].endswith(".jsonl"):
        return rel[0], rel[1][:-6], False
    if n == 4 and rel[2] == "subagents" and rel[3].endswith(".jsonl"):
        return rel[0], rel[1], True
    return None


def scan_files():
    out = []
    try:
        top = list(os.scandir(LOGS))
    except OSError:
        return out
    for slug in top:
        if not slug.is_dir():
            continue
        for e in os.scandir(slug.path):
            if e.is_file() and e.name.endswith(".jsonl"):
                out.append(((slug.name, e.name), e))
            elif e.is_dir():
                sd = os.path.join(e.path, "subagents")
                if os.path.isdir(sd):
                    for a in os.scandir(sd):
                        if a.is_file() and a.name.endswith(".jsonl"):
                            out.append(((slug.name, e.name, "subagents", a.name), a))
    return out


def limit_kind(text):
    t = text.lower()
    if "hit your weekly limit" in t:
        return "weekly"
    if "session limit" in t:
        return "session"
    if re.search(r"hit your \S+ (weekly )?limit", t):
        return "scoped"
    return "other"


def is_limit_line(o):
    return isinstance(o, dict) and (o.get("error") == "rate_limit" or (o.get("isApiErrorMessage") and o.get("apiErrorStatus") == 429))


def limit_event(o, rel_path, off, slug, sess):
    """Claude Code writes a refused request (HTTP 429) as a synthetic assistant line whose text names the limit."""
    try:
        ts = utc_str(o["timestamp"])
    except Exception:
        return None
    m = o.get("message")
    c = m.get("content") if isinstance(m, dict) else None
    if isinstance(c, list):
        text = " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    else:
        text = c if isinstance(c, str) else ""
    text = re.sub(r"\s+", " ", text).strip()[:300]
    return (o.get("uuid") or f"{rel_path}@{off}", ts, limit_kind(text), text, slug, sess)


EVENT_INSERT = "INSERT OR IGNORE INTO limit_events (key, ts, kind, text, project, session) VALUES (?,?,?,?,?,?)"


DETAIL_MARKS = (b'"usage"', b'"rate_limit"', b'"tool_result"', b'"compact_boundary"', b'"api_error"', b'"credential_org"')


def block_text(c):
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return " ".join(x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    return ""


def parse_details(o, ts, rel_path, slug, sess, sub, key, ext):
    """Tool calls and their results, compactions and API errors of one log line, into the lists of `ext`."""
    t = o.get("type")
    m = o.get("message")
    content = m.get("content") if isinstance(m, dict) else None
    if t == "assistant" and isinstance(content, list) and key:
        for b in content:
            if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("id"):
                ext["uses"].append((b["id"], ts, slug, sess, 1 if sub else 0, rel_path, b.get("name"), key))
    elif t == "user" and isinstance(content, list):
        res = [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result" and b.get("tool_use_id")]
        if res:
            la = lr = 0
            r = o.get("toolUseResult")
            if isinstance(r, dict):
                for h in r.get("structuredPatch") or []:
                    for ln in (h.get("lines") or []) if isinstance(h, dict) else []:
                        if ln.startswith("+"):
                            la += 1
                        elif ln.startswith("-"):
                            lr += 1
                if r.get("type") == "create" and isinstance(r.get("content"), str) and r["content"]:
                    la += r["content"].count("\n") + (0 if r["content"].endswith("\n") else 1)
            for i, b in enumerate(res):
                err = bool(b.get("is_error"))
                ext["results"].append((b["tool_use_id"], 1 if err else 0, la if i == 0 else 0, lr if i == 0 else 0,
                                       re.sub(r"\s+", " ", block_text(b.get("content")))[:200] if err else None))
    elif t == "system" and o.get("subtype") == "compact_boundary":
        cm = o.get("compactMetadata") or {}
        ext["sev"].append((o.get("uuid") or f"{rel_path}@{ts}", ts, slug, sess, 1 if sub else 0, "compact", cm.get("preTokens"),
                           cm.get("postTokens"), cm.get("durationMs"), cm.get("trigger")))
    elif t == "system" and o.get("subtype") == "api_error":
        e = o.get("error") or {}
        e = e if isinstance(e, dict) else {"message": str(e)}
        ext["sev"].append((o.get("uuid") or f"{rel_path}@{ts}", ts, slug, sess, 1 if sub else 0, "api_error", e.get("status"),
                           1 if e.get("isNetworkDown") else 0, o.get("retryAttempt"), (e.get("formatted") or e.get("message") or "")[:200]))


def parse_chunk(data, base_offset, rel_path, slug, sess, sub, events=None, ext=None):
    """data = complete lines (bytes). Returns (response rows, titles, line count); limit events are appended to `events`,
    tool calls, compactions, API errors and the project folder to `ext` (see parse_details)."""
    rows = []
    titles = []
    nlines = 0
    pos = 0
    for line in data.split(b"\n"):
        line_off = base_offset + pos
        pos += len(line) + 1
        if not line:
            continue
        nlines += 1
        if not sub and (b'"custom-title"' in line or b'"ai-title"' in line):
            try:
                o = json.loads(line)
            except Exception:
                continue
            if isinstance(o, dict):
                if o.get("type") == "custom-title" and o.get("customTitle"):
                    titles.append(("custom", o["customTitle"]))
                elif o.get("type") == "ai-title" and o.get("aiTitle"):
                    titles.append(("ai", o["aiTitle"]))
            continue
        want_cwd = ext is not None and ext.get("need_cwd") and b'"cwd"' in line
        if not any(k in line for k in DETAIL_MARKS) and not want_cwd:
            continue
        try:
            o = json.loads(line)
        except Exception:
            continue
        if not isinstance(o, dict):
            continue
        if want_cwd and isinstance(o.get("cwd"), str) and o["cwd"]:
            ext["cwd"] = o["cwd"]
            ext["need_cwd"] = False
        if events is not None and b'"rate_limit"' in line and is_limit_line(o):
            ev = limit_event(o, rel_path, line_off, slug, sess)
            if ev:
                events.append(ev)
        m = o.get("message")
        us = m.get("usage") if isinstance(m, dict) else None
        if not o.get("timestamp"):
            continue
        try:
            ts = utc_str(o["timestamp"])
        except Exception:
            continue
        if ext is not None:
            if ext.get("min_ts") is None or ts < ext["min_ts"]:
                ext["min_ts"] = ts
            att = o.get("attachment") if o.get("type") == "attachment" else None
            if isinstance(att, dict) and att.get("type") == "credential_org" and isinstance(att.get("organizationUuid"), str):
                # Claude Code names the account a session works with at its start (since 2026-09-29)
                ext.setdefault("orgs", []).append((sess, ts, account_id(att["organizationUuid"])))
                continue
            k_ = (f"{m['id']}|{o.get('requestId') or ''}" if isinstance(m, dict) and m.get("id") else None)
            parse_details(o, ts, rel_path, slug, sess, sub, k_ if isinstance(us, dict) else None, ext)
        if not isinstance(us, dict):
            continue
        cc = us.get("cache_creation") or {}
        w5, w1 = int(cc.get("ephemeral_5m_input_tokens") or 0), int(cc.get("ephemeral_1h_input_tokens") or 0)
        wt = int(us.get("cache_creation_input_tokens") or 0)
        if w5 + w1 == 0 and wt:
            w5 = wt
        stu = us.get("server_tool_use") or {}
        key = f"{m['id']}|{o.get('requestId') or ''}" if m.get("id") else f"{rel_path}@{line_off}"
        otd = us.get("output_tokens_details") or {}
        rows.append((key, ts, slug, sess, 1 if sub else 0, m.get("model"), us.get("speed"),
                     int(us.get("input_tokens") or 0), int(us.get("output_tokens") or 0), w5, w1,
                     int(us.get("cache_read_input_tokens") or 0),
                     int(stu.get("web_search_requests") or 0), int(stu.get("web_fetch_requests") or 0), rel_path,
                     o.get("effort") if isinstance(o.get("effort"), str) else None,
                     int(otd.get("thinking_tokens") or 0) if isinstance(otd, dict) else 0,
                     o.get("attributionSkill") if isinstance(o.get("attributionSkill"), str) else None,
                     o.get("attributionAgent") if isinstance(o.get("attributionAgent"), str) else None, None))
    return rows, titles, nlines


UPSERT = """
INSERT INTO responses (key, ts, project, session, is_subagent, model, speed, input, output, cache_write_5m,
  cache_write_1h, cache_read, web_search, web_fetch, source, effort, thinking, skill, agent, account)
VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
ON CONFLICT(key) DO UPDATE SET
  ts=min(ts, excluded.ts),
  input=max(input, excluded.input), output=max(output, excluded.output),
  cache_write_5m=max(cache_write_5m, excluded.cache_write_5m), cache_write_1h=max(cache_write_1h, excluded.cache_write_1h),
  cache_read=max(cache_read, excluded.cache_read), web_search=max(web_search, excluded.web_search),
  web_fetch=max(web_fetch, excluded.web_fetch),
  model=COALESCE(model, excluded.model), speed=COALESCE(speed, excluded.speed),
  effort=COALESCE(effort, excluded.effort), thinking=max(COALESCE(thinking, 0), COALESCE(excluded.thinking, 0)),
  skill=COALESCE(skill, excluded.skill), agent=COALESCE(agent, excluded.agent), account=COALESCE(excluded.account, account)
WHERE excluded.ts < ts OR excluded.input > input OR excluded.output > output
  OR excluded.cache_write_5m > cache_write_5m OR excluded.cache_write_1h > cache_write_1h
  OR excluded.cache_read > cache_read OR excluded.web_search > web_search OR excluded.web_fetch > web_fetch
  OR (model IS NULL AND excluded.model IS NOT NULL) OR (speed IS NULL AND excluded.speed IS NOT NULL)
  OR (effort IS NULL AND excluded.effort IS NOT NULL) OR thinking IS NULL OR excluded.thinking > thinking
  OR (skill IS NULL AND excluded.skill IS NOT NULL) OR (agent IS NULL AND excluded.agent IS NOT NULL)
  OR (excluded.account IS NOT NULL AND excluded.account IS NOT account)
"""
TOOL_USE = """
INSERT INTO tool_calls (id, ts, project, session, is_subagent, source, name, response_key) VALUES (?,?,?,?,?,?,?,?)
ON CONFLICT(id) DO UPDATE SET ts=COALESCE(ts, excluded.ts), project=COALESCE(project, excluded.project),
  session=COALESCE(session, excluded.session), is_subagent=COALESCE(is_subagent, excluded.is_subagent),
  source=COALESCE(source, excluded.source), name=COALESCE(name, excluded.name), response_key=COALESCE(response_key, excluded.response_key)
"""
TOOL_RESULT = """
INSERT INTO tool_calls (id, is_error, lines_add, lines_rm, err) VALUES (?,?,?,?,?)
ON CONFLICT(id) DO UPDATE SET is_error=max(is_error, excluded.is_error), lines_add=max(lines_add, excluded.lines_add),
  lines_rm=max(lines_rm, excluded.lines_rm), err=COALESCE(err, excluded.err)
"""
SESSION_EVENT = "INSERT OR IGNORE INTO session_events VALUES (?,?,?,?,?,?,?,?,?,?)"


def read_agent_meta(conn, path, rel, slug, sess):
    """agent-<id>.meta.json beside a subagent log: the agent type, the task description and the model it asked for."""
    mp = path[:-6] + ".meta.json"
    try:
        with open(mp, encoding="utf-8") as f:
            m = json.load(f)
    except Exception:
        return
    if not isinstance(m, dict):
        return
    aid = os.path.basename(path)[:-6]
    conn.execute("INSERT OR REPLACE INTO agent_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                 (rel, slug, sess, aid[6:] if aid.startswith("agent-") else aid, m.get("agentType"), (m.get("description") or "")[:300],
                  m.get("model"), m.get("toolUseId"), m.get("requestShape"), m.get("spawnDepth")))


def ingest(conn, stats):
    """Incrementally read new complete lines of every log file into the ledger."""
    if not conn.execute("SELECT 1 FROM meta WHERE key='efficiency_v1'").fetchone():
        # tool calls, compactions, API errors and the extra response fields were not kept before 2026-10-06: read every log
        # file still on disk once more from the start (all writes are idempotent upserts)
        conn.execute("UPDATE files SET offset=0, size=-1")
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('efficiency_v1', ?)", (datetime.now().strftime(FMT),))
        stats["efficiency_backfill"] = True
    if not conn.execute("SELECT 1 FROM meta WHERE key='accounts_v1'").fetchone():
        stats["account_lines_backfilled"] = backfill_accounts(conn)
    new_orgs, touched = set(), set()
    known = {r[0]: r for r in conn.execute("SELECT path,size,mtime,offset FROM files")}
    # a slug's folder; one that does not give the slug (a session started elsewhere) is looked for again in new files
    have_path = {p for p, cwd in conn.execute("SELECT project, cwd FROM project_paths") if cwd and cwd_slug(cwd).lower() == p.lower()}
    files = scan_files()
    stats["files_scanned"] = len(files)
    stats["files_read"] = 0
    stats["files_unreadable"] = 0  # listed but could not be read; the run log names the count, so a skip is never silent
    stats["new_lines"] = 0
    stats["_changes"] = 0
    stats["min_new_ts"] = None
    n0 = conn.execute("SELECT count(*) FROM responses").fetchone()[0]
    for relparts, e in files:
        cls = classify(relparts)
        if cls is None:
            continue
        slug, sess, sub = cls
        rel = "/".join(relparts)
        try:
            st = e.stat()
        except OSError:
            stats["files_unreadable"] += 1
            continue
        k = known.get(rel)
        off = 0
        if k:
            off = k[3]
            if st.st_size < off:
                off = 0
            elif st.st_size == off or (st.st_size == k[1] and st.st_mtime == k[2]):
                continue
        try:
            with open(e.path, "rb") as f:
                f.seek(off)
                buf = f.read()
        except OSError:
            stats["files_unreadable"] += 1
            continue
        end = buf.rfind(b"\n")
        if end < 0:
            continue  # no complete line yet
        chunk = buf[:end]
        events = []
        ext = {"uses": [], "results": [], "sev": [], "need_cwd": not sub and slug not in have_path, "cwd": None, "min_ts": None}
        rows, titles, nl = parse_chunk(chunk, off, rel, slug, sess, sub, events, ext)
        stats["files_read"] += 1
        stats["new_lines"] += nl
        if ext["min_ts"] and (stats["min_new_ts"] is None or ext["min_ts"] < stats["min_new_ts"]):
            stats["min_new_ts"] = ext["min_ts"]
        if rows:
            touched.add(sess)
            c0 = conn.total_changes
            conn.executemany(UPSERT, rows)
            stats["_changes"] += conn.total_changes - c0
        if events:
            conn.executemany(EVENT_INSERT, events)
        if ext["uses"]:
            conn.executemany(TOOL_USE, ext["uses"])
        if ext["results"]:
            conn.executemany(TOOL_RESULT, ext["results"])
        if ext["sev"]:
            conn.executemany(SESSION_EVENT, ext["sev"])
        if ext.get("orgs"):
            c0 = conn.total_changes
            conn.executemany("INSERT OR IGNORE INTO session_accounts VALUES (?,?,?)", ext["orgs"])
            if conn.total_changes != c0:
                new_orgs.update(x[0] for x in ext["orgs"])
        if ext["cwd"]:
            fits = cwd_slug(ext["cwd"]).lower() == slug.lower()
            if fits or not conn.execute("SELECT 1 FROM project_paths WHERE project=?", (slug,)).fetchone():
                conn.execute("INSERT OR REPLACE INTO project_paths VALUES (?,?)", (slug, ext["cwd"]))
            if fits:
                have_path.add(slug)
        if sub:
            read_agent_meta(conn, e.path, rel, slug, sess)
        for kind, title in titles:
            cur = conn.execute("SELECT kind FROM session_titles WHERE session=?", (sess,)).fetchone()
            if kind == "custom" or cur is None or cur[0] != "custom":
                conn.execute("INSERT OR REPLACE INTO session_titles VALUES (?,?,?)", (sess, kind, title))
        conn.execute("INSERT OR REPLACE INTO files VALUES (?,?,?,?)", (rel, st.st_size, st.st_mtime, off + end + 1))
    n1 = conn.execute("SELECT count(*) FROM responses").fetchone()[0]
    stats["responses_added"] = n1 - n0
    assign_accounts(conn, new_orgs)
    if conn.execute("SELECT 1 FROM meta WHERE key='api_v1'").fetchone():
        stats["api_marked"] = mark_api(conn, touched | new_orgs)
    else:  # once (2026-10-18): every session already in the ledger
        stats["api_marked"] = mark_api(conn)
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('api_v1', ?)", (datetime.now().strftime(FMT),))
    return stats


def backfill_accounts(conn):
    """Once per ledger (2026-10-07): the account lines of every log file still on disk, which were not kept before."""
    n = 0
    for relparts, e in scan_files():
        cls = classify(relparts)
        if cls is None:
            continue
        _, sess, _ = cls
        try:
            with open(e.path, "rb") as f:
                buf = f.read()
        except OSError:
            continue
        if b'"credential_org"' not in buf:
            continue
        for line in buf.split(b"\n"):
            if b'"credential_org"' not in line:
                continue
            try:
                o = json.loads(line)
                att = o.get("attachment") or {}
                if att.get("type") == "credential_org" and att.get("organizationUuid") and o.get("timestamp"):
                    conn.execute("INSERT OR IGNORE INTO session_accounts VALUES (?,?,?)",
                                 (sess, utc_str(o["timestamp"]), account_id(att["organizationUuid"])))
                    n += 1
            except Exception:
                continue
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('accounts_v1', ?)", (datetime.now().strftime(FMT),))
    return n


def assign_accounts(conn, sessions=()):
    """Give every row without an account the one it was sent with: the session's own account line at or before it, else
    the session's first one, else the account the system was signed in to then (plan_history), else the first one known.
    `sessions` got a new account line in this run: their rows are assigned again (an account can change mid-session)."""
    acc = read_account()
    if acc and acc.get("account_uuid") and acc.get("org_uuid"):
        # plan rows recorded before 2026-10-07 have the user id only; the one signed in now has this organisation
        conn.execute("UPDATE plan_history SET account=? WHERE account IS NULL AND account_uuid=?",
                     (account_id(acc["org_uuid"]), acc["account_uuid"]))
    for fm, raw in conn.execute("SELECT fetched_ms, raw FROM usage_snapshots WHERE account IS NULL").fetchall():
        try:
            au = json.loads(raw).get("accountUuid")
        except Exception:
            au = None
        a = snapshot_account(conn, au)
        if a:
            conn.execute("UPDATE usage_snapshots SET account=? WHERE fetched_ms=?", (a, fm))
    sessions = sorted(sessions)
    for t in ("responses", "limit_events"):
        for i in range(0, len(sessions), 500):
            ch = sessions[i:i + 500]
            conn.execute(f"UPDATE {t} SET account=NULL WHERE session IN ({','.join('?' * len(ch))})", ch)
    first_plan = conn.execute("SELECT account FROM plan_history WHERE account IS NOT NULL ORDER BY observed_utc LIMIT 1").fetchone()
    first_sess = conn.execute("SELECT account FROM session_accounts ORDER BY ts LIMIT 1").fetchone()
    last = (first_plan or first_sess or [None])[0]
    if last is None:
        return  # nothing says which account this system works with: leave the rows as they are
    for t in ("responses", "limit_events"):
        conn.execute(f"""UPDATE {t} SET account = COALESCE(
            (SELECT s.account FROM session_accounts s WHERE s.session={t}.session AND s.ts<={t}.ts ORDER BY s.ts DESC LIMIT 1),
            (SELECT s.account FROM session_accounts s WHERE s.session={t}.session ORDER BY s.ts LIMIT 1),
            (SELECT p.account FROM plan_history p WHERE p.account IS NOT NULL AND p.observed_utc<={t}.ts ORDER BY p.observed_utc DESC LIMIT 1),
            ?) WHERE account IS NULL""", (last,))


# ---------------------------------------------------------------- usage paid from API credit (2026-10-18)
def api_account(a):
    """The account that usage paid from API credit (an API key in place of the subscription login) goes by: one per
    subscription account it was sent beside, hashed like account_id, the same on every system."""
    return hashlib.sha256(("claude-api:" + (a or "")).encode("utf-8")).hexdigest()[:16]


def api_ids(conn):
    """{API account id: the account it belongs beside} for every account the ledger knows (and rows without one). Kept in
    meta too, since an account whose every response was paid by key is then nowhere else in the ledger."""
    r = conn.execute("SELECT value FROM meta WHERE key='api_accounts'").fetchone()
    known = json.loads(r[0]) if r else {}
    base = {None}
    for t in ACCOUNT_TABLES:
        base.update(a for (a,) in conn.execute(f"SELECT DISTINCT account FROM {t}") if a not in known)
    return {**{api_account(a): a for a in base}, **known}


def save_api_ids(conn, rev, used):
    """Remember the API accounts in use (`used`) with the account each belongs beside."""
    r = conn.execute("SELECT value FROM meta WHERE key='api_accounts'").fetchone()
    known = json.loads(r[0]) if r else {}
    new = {a: rev[a] for a in used if a not in known}
    if new:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('api_accounts', ?)", (json.dumps({**known, **new}),))


def mark_api(conn, sessions=None, keep=()):
    """Give the responses paid from API credit their API account, and give back the subscription account to rows that are
    not (any more). The logs do not say how a request was paid, but the cache does: signed in with the subscription,
    Claude Code writes the main session's cache for 1 hour; with an API key it cannot, so it writes it for 5 minutes
    (subagents always write 5 minutes). Every main-session response that writes the cache is so a signal; each response
    of the session (its subagents' and those that write nothing too) follows the last signal at or before it, else the
    first after it, else counts as the subscription's. Checked on 2026-10-18 against every system: all but a couple of the
    main-session responses on the subscription wrote 1 hour, and one of those was the one response really paid by key.
    `sessions`: only these (None: every session); `keep`: accounts left alone (the central server's own rules)."""
    rev = api_ids(conn)
    sql = "SELECT key, ts, session, is_subagent, cache_write_5m, cache_write_1h, account FROM responses"
    if sessions is None:
        rows = conn.execute(sql).fetchall()
    else:
        sessions, rows = sorted(s for s in sessions if s), []
        for i in range(0, len(sessions), 500):
            ch = sessions[i:i + 500]
            rows += conn.execute(sql + f" WHERE session IN ({','.join('?' * len(ch))})", ch).fetchall()
    by = {}
    for r in rows:
        by.setdefault(r[2], []).append(r)
    upd, used = [], set()
    for xs in by.values():
        xs.sort(key=lambda r: r[1] or "")
        sig = [(r[1] or "", (r[4] or 0) > 0 and not r[5]) for r in xs if not r[3] and ((r[4] or 0) > 0 or (r[5] or 0) > 0)]
        j, cur = 0, (sig[0][1] if sig else False)
        for r in xs:
            while j < len(sig) and sig[j][0] <= (r[1] or ""):
                cur = sig[j][1]
                j += 1
            if r[6] in keep:
                continue
            base = rev.get(r[6], r[6])
            want = api_account(base) if cur else base
            if cur:
                rev[want] = base
                used.add(want)
            if want != r[6]:
                upd.append((want, r[0]))
    conn.executemany("UPDATE responses SET account=? WHERE key=?", upd)
    save_api_ids(conn, rev, used)
    return len(upd)


def snapshot_account(conn, account_uuid):
    """The account (hashed organisation) of an official number, from the user id stored with it: the one signed in now,
    or the plan rows of that user."""
    acc = read_account()
    if acc and acc.get("org_uuid") and (not account_uuid or acc.get("account_uuid") == account_uuid):
        return account_id(acc["org_uuid"])
    if not account_uuid:
        return None
    r = conn.execute("SELECT account FROM plan_history WHERE account_uuid=? AND account IS NOT NULL ORDER BY observed_utc DESC LIMIT 1",
                     (account_uuid,)).fetchone()
    return r[0] if r else None


def backfill_limit_events(conn):
    """Once per ledger: limit events were not recorded before 2026-10-05, so read them from every log file still on disk."""
    if conn.execute("SELECT 1 FROM meta WHERE key='limit_events_v1'").fetchone():
        return 0
    n = 0
    for relparts, e in scan_files():
        cls = classify(relparts)
        if cls is None:
            continue
        slug, sess, _ = cls
        rel = "/".join(relparts)
        try:
            with open(e.path, "rb") as f:
                buf = f.read()
        except OSError:
            continue
        if b'"rate_limit"' not in buf:
            continue
        pos = 0
        for line in buf.split(b"\n"):
            off = pos
            pos += len(line) + 1
            if b'"rate_limit"' not in line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            if is_limit_line(o):
                ev = limit_event(o, rel, off, slug, sess)
                if ev:
                    conn.execute(EVENT_INSERT, ev)
                    n += 1
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('limit_events_v1', ?)", (datetime.now().strftime(FMT),))
    return n


# ---------------------------------------------------------------- account and plan
def read_account():
    a = (load_json(CONFIG, None) or {}).get("oauthAccount")
    if not isinstance(a, dict):
        return None
    return {"account_uuid": a.get("accountUuid"), "tier": a.get("organizationRateLimitTier") or a.get("userRateLimitTier"),
            "org_type": a.get("organizationType"), "subscription_created_at": a.get("subscriptionCreatedAt"),
            "org_uuid": a.get("organizationUuid")}


def record_account(conn, acc):
    """One plan_history row each time the account, plan or subscription date differs from the last row."""
    if not acc:
        return
    cur = (acc["account_uuid"], acc["tier"], acc["org_type"], acc["subscription_created_at"], account_id(acc.get("org_uuid")))
    last = conn.execute("SELECT account_uuid,tier,org_type,subscription_created_at,account FROM plan_history "
                        "ORDER BY observed_utc DESC LIMIT 1").fetchone()
    if last != cur:
        conn.execute("INSERT OR REPLACE INTO plan_history (observed_utc, account_uuid, tier, org_type, subscription_created_at, account) "
                     "VALUES (?,?,?,?,?,?)",
                     (datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), *cur))


def load_plan_history(conn, af=None):
    """The plan rows, of one account when `af` (AccountScope) has chosen one; a row without an account counts as the
    default account's (a system whose sync tool predates accounts)."""
    return [{"at": local(r[0]), "account": r[1], "tier": r[2], "org_type": r[3], "sub_created": r[4], "acct": r[5]}
            for r in conn.execute("SELECT observed_utc,account_uuid,tier,org_type,subscription_created_at,account FROM plan_history "
                                  "ORDER BY observed_utc") if af is None or af.ok(r[5])]


def plan_info(h, settings):
    s = f"{h.get('tier') or ''} {h.get('org_type') or ''}".lower()
    for p in settings.get("plans") or []:
        if str(p.get("match", "")).lower() and str(p["match"]).lower() in s:
            return p
    return None


def account_price(settings, af):
    """The monthly price given by hand for the account a page is about (`settings["account_prices"]`, id → dollars; the
    central server's `--price-account` writes ACCOUNT_SETTINGS_FILE, which load_settings merges in), or None (2026-10-11)."""
    acct = (af.sel or af.default) if af is not None else None
    v = (settings.get("account_prices") or {}).get(acct) if acct else None
    return float(v) if isinstance(v, (int, float)) and v > 0 else None


def account_renewal(settings, af):
    """The renewal date given by hand for the page's account ("YYYY-MM-DD" or "YYYY-MM-DD HH:MM", local), or None."""
    acct = (af.sel or af.default) if af is not None else None
    v = (settings.get("account_renews") or {}).get(acct) if acct else None
    return v if isinstance(v, str) and v.strip() else None


def plan_segments(hist, a, b, settings, price=None):
    """Plans active over [a, b): [{from, to, name, monthly_usd, tier, account}], and whether the plan before the first
    observation was assumed (plan_history starts on 2026-10-05; earlier periods are taken to be on the first plan seen).
    `price` (account_price) is a monthly price given by hand: it wins over the plans' prices, and gives an account with no
    plan rows (one made by moving a span, or an unknown plan) a price of its own."""
    if not hist:
        if price is None:
            return [], True
        return [{"from": a.strftime(FMT), "to": b.strftime(FMT), "name": "قیمت داده‌شده", "monthly_usd": price, "tier": None,
                 "account": None, "_days": (b - a).total_seconds() / 86400}], False
    before = [h for h in hist if h["at"] <= a]
    active = before[-1] if before else hist[0]
    assumed = not before
    segs, t = [], a
    key = lambda h: (h["account"], h["tier"], h["org_type"])
    for h in hist:
        if a < h["at"] < b and key(h) != key(active):
            segs.append((t, h["at"], active))
            t, active = h["at"], h
    segs.append((t, b, active))
    out = []
    for s, e, h in segs:
        p = plan_info(h, settings) or {}
        out.append({"from": s.strftime(FMT), "to": e.strftime(FMT), "name": p.get("name") or (h["tier"] or "?"),
                    "monthly_usd": price if price is not None else p.get("monthly_usd"), "tier": h["tier"], "account": h["account"],
                    "_days": (e - s).total_seconds() / 86400})
    return out, assumed


def subscription_cost(segs, month_days=None):
    """Prorated subscription cost of the segments: by calendar share of a year (weeks), or of one billing month."""
    if not segs or any(s["monthly_usd"] is None for s in segs):
        return None
    if month_days:
        return sum(s["monthly_usd"] * s["_days"] / month_days for s in segs)
    return sum(s["monthly_usd"] * 12 / 365 * s["_days"] for s in segs)


def clean_segs(segs):
    return [{k: v for k, v in s.items() if not k.startswith("_")} for s in segs]


# ---------------------------------------------------------------- snapshots
def fetch_usage(cfg):
    """Ask Claude for the official weekly number with this system's own Claude Code sign-in, at most every FETCH_EVERY_MIN
    minutes, and keep it in FETCHED_FILE (2026-10-24: the owner chose this over waiting for /usage). The token is only read:
    an expired one is skipped, never refreshed, so Claude Code's sign-in is never touched. Returns "ok", "skip" (not due yet), "no-token", "token-expired" or an error."""
    state = load_json(FETCHED_FILE, {}) or {}
    now_ms = int(time.time() * 1000)
    if now_ms - (state.get("tried_ms") or 0) < FETCH_EVERY_MIN * 60000:
        return "skip"
    o = (load_json(CREDENTIALS, {}) or {}).get("claudeAiOauth") or {}
    account = ((cfg or {}).get("oauthAccount") or {}).get("accountUuid")
    token = o.get("accessToken")
    if not token or not account:
        return "no-token"  # no usable sign-in in the credentials file (an API key, a keychain, or a file Claude Code has emptied); named in the run log since 2026-12-09
    if (o.get("expiresAt") or 0) < now_ms + 60000:
        return "token-expired"  # Claude Code renews it the next time it runs
    state["tried_ms"] = now_ms
    try:
        import urllib.request
        req = urllib.request.Request(USAGE_URL, headers={
            "Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20", "Content-Type": "application/json",
            "User-Agent": "claudepulse/1"})
        with urllib.request.urlopen(req, timeout=15) as r:
            u = json.loads(r.read().decode("utf-8"))
        u["seven_day"]["utilization"], u["seven_day_breakdown"]["window_started_at"]  # the shape the cache has, or fail
        state.update(ok_ms=now_ms, error=None, snap={"fetchedAtMs": now_ms, "accountUuid": account, "utilization": u})
        res = "ok"
    except Exception as e:
        state["error"] = res = f"{type(e).__name__}: {e}"[:200]
    try:
        os.makedirs(os.path.dirname(FETCHED_FILE), exist_ok=True)
        with open(FETCHED_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False)
        os.replace(FETCHED_FILE + ".tmp", FETCHED_FILE)
    except OSError:
        pass
    return res


def read_live_snapshot(fetch=False):
    """The newest official number on this system: Claude Code's own cache in ~/.claude.json, or the one the tool fetched itself
    (fetch_usage), whichever was fetched later. With fetch=True a new one is asked for first when it is due."""
    cfg = load_json(CONFIG, None)
    FETCH_STATUS[0] = fetch_usage(cfg) if fetch else None
    cands = [(cfg or {}).get("cachedUsageUtilization"), (load_json(FETCHED_FILE, {}) or {}).get("snap")]
    cands = [c for c in cands if isinstance(c, dict) and c.get("fetchedAtMs")]
    if not cands:
        return None
    try:
        u = max(cands, key=lambda c: int(c["fetchedAtMs"]))
        sd = u["utilization"]["seven_day"]
        br = u["utilization"]["seven_day_breakdown"]
        rows = br.get("rows") or []
        share = next((r["percent"] for r in rows if r.get("key") == "claude_code"), 100)
        return {
            "fetched_ms": int(u["fetchedAtMs"]), "window_start": br["window_started_at"], "window_end": sd["resets_at"],
            "percent": sd["utilization"], "share": share, "raw": u, "rows": rows,
        }
    except Exception:
        return None


def record_snapshot(conn, s):
    conn.execute("INSERT OR IGNORE INTO usage_snapshots (fetched_ms, fetched_utc, window_start, window_end, percent, claude_code_share, raw, "
                 "account) VALUES (?,?,?,?,?,?,?,?)",
                 (s["fetched_ms"], datetime.fromtimestamp(s["fetched_ms"] / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                  s["window_start"], s["window_end"], s["percent"], s["share"], json.dumps(s["raw"], ensure_ascii=False),
                  snapshot_account(conn, (s.get("raw") or {}).get("accountUuid"))))


def snap_dict(fm, ws, we, pct, share, raw, acct):
    try:
        raw = json.loads(raw or "{}")
        rows = raw["utilization"]["seven_day_breakdown"].get("rows") or []
    except Exception:
        raw, rows = {}, []
    return {"fetched_ms": fm, "window_start": ws, "window_end": we, "percent": pct, "share": share, "raw": raw, "rows": rows, "account": acct}


def load_snapshots(conn, af=None):
    return [{k: v for k, v in snap_dict(*r).items() if k != "raw"} for r in conn.execute(
            "SELECT fetched_ms, window_start, window_end, percent, claude_code_share, raw, account FROM usage_snapshots ORDER BY fetched_ms")
            if af is None or af.ok(r[6])]


# ---------------------------------------------------------------- cloud sessions (2026-10-26)
def cloud_get(path, hdr, beta=True):
    import urllib.request
    req = urllib.request.Request(CLOUD_API + path, headers={**hdr, **({"anthropic-beta": CLOUD_BETA} if beta else {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def cloud_project(s):
    """A cloud session's project: «ابر-» and the name of the repository it was started on, or «ابر» without one."""
    for src in ((s.get("config") or {}).get("sources") or []):
        url = (src.get("url") or "") if isinstance(src, dict) else ""
        name = re.sub(r"\.git$", "", url.rstrip("/").rsplit("/", 1)[-1])
        if name:
            return "ابر-" + name
    return "ابر"


def fetch_cloud(conn):
    """The Claude Code sessions that ran in Anthropic's cloud (claude.ai/code, started from the phone app or the site), whose
    logs are on no system (the owner's request, 2026-10-26). Read with this system's own Claude Code sign-in, like
    fetch_usage: the token is only read, an expired one is skipped. Sessions run elsewhere through Remote Control
    (environment kind «bridge») are left out, since their system's own logs have them, and so is Cowork, which Claude counts
    apart from Claude Code. A session is fetched whole again whenever its last event changed, at most every FETCH_EVERY_MIN
    minutes and for CLOUD_BUDGET_S seconds a run. Returns what store_cloud writes, or None when nothing was tried."""
    r = conn.execute("SELECT value FROM meta WHERE key='cloud_fetch'").fetchone()
    state = json.loads(r[0]) if r else {}
    now_ms = int(time.time() * 1000)
    if now_ms - (state.get("tried_ms") or 0) < FETCH_EVERY_MIN * 60000:
        return None
    o = (load_json(CREDENTIALS, {}) or {}).get("claudeAiOauth") or {}
    org = ((load_json(CONFIG, None) or {}).get("oauthAccount") or {}).get("organizationUuid")
    if not o.get("accessToken") or not org or (o.get("expiresAt") or 0) < now_ms + 60000:
        return None
    hdr = {"Authorization": "Bearer " + o["accessToken"], "Content-Type": "application/json", "anthropic-version": "2023-06-01",
           "x-organization-uuid": org, "User-Agent": "claudepulse/1"}
    state["tried_ms"] = now_ms
    seen = state.setdefault("seen", {})
    got = {"state": state, "account": account_id(org), "sessions": []}
    t0 = time.time()
    try:
        listed, cursor = [], None
        while True:
            j = cloud_get("/v1/code/sessions?limit=100&include_trigger_sessions=true&exclude_tags=-"
                          + (f"&cursor={cursor}" if cursor else ""), hdr, beta=False)
            listed += j.get("data") or []
            cursor = j.get("next_cursor")
            if not cursor or not j.get("data"):
                break
        todo = [s for s in listed if s.get("environment_kind") == "anthropic_cloud"
                and not any("cowork" in t for t in (s.get("tags") or []))
                and seen.get(s["id"]) != (s.get("last_event_at") or s.get("updated_at"))]
        for s in sorted(todo, key=lambda s: s.get("created_at") or ""):
            if time.time() - t0 > CLOUD_BUDGET_S:
                break
            evs, after = [], None
            while True:
                j = cloud_get(f"/v1/sessions/{s['id']}/events?limit=1000" + (f"&after_id={after}" if after else ""), hdr)
                evs += j.get("data") or []
                after = j.get("last_id")
                if not j.get("has_more") or not after:
                    break
            got["sessions"].append((s, evs))
        state["error"] = None
        CLOUD_STATUS[0] = f"{len(got['sessions'])}/{len(todo)}"
    except Exception as e:
        state["error"] = CLOUD_STATUS[0] = f"{type(e).__name__}: {e}"[:200]
    return got


def cloud_rows(s, evs, account):
    """One cloud session's events -> (response rows as parse_chunk makes them, ext of parse_details, first time). An event
    holds the message as it began streaming, so its output_tokens is only what had been written by then (a few hundredths
    of the real output in a long session): each turn's `result` event gives the true output per model since the process
    started (modelUsage, reset when the container restarts: the first result of a process alone carries its
    time_origin_ms, and the cumulative output falling means one too), and the turn's shortfall is shared out over its
    responses of that model in proportion to what they show. Some responses never appear as events (a subagent's, now and
    then): what the results count beyond the responses seen, kept as a running total over the whole session so a response
    that turns up later cancels what was put down for it before, becomes one subagent row per turn and model. Checked on
    2026-10-26 against every process of the owner's cloud sessions: most equal to the token, one 2 % above, and a few above
    where a process ended without a result, whose responses the results never counted."""
    sid, slug = s["id"], cloud_project(s)
    src = "cloud:" + sid
    rows, pend, origin = {}, {}, None
    ext = {"uses": [], "results": [], "sev": []}
    cols = {"inputTokens": (7,), "cacheReadInputTokens": (11,), "cacheCreationInputTokens": (9, 10)}

    # per model: output by the process's last result; input and cache by finished processes' last results (done), by this
    # process's last result (now), of every response so far (seen) and of the rows added for responses never seen (owed)
    out_was, done, now, seen, owed = {}, {}, {}, {}, {}

    def close(nm):
        d = done.setdefault(nm, {})
        for f, v in now.pop(nm, {}).items():
            d[f] = d.get(f, 0) + v

    for e in evs:
        t = e.get("type")
        if t == "result":
            if e.get("time_origin_ms") is not None and e["time_origin_ms"] != origin:  # only a process's first result has it
                origin, out_was = e["time_origin_ms"], {}
                for nm in list(now):
                    close(nm)
            for mdl, mu in (e.get("modelUsage") or {}).items():
                nm, mu = norm_model(mdl), mu or {}
                ks = pend.get(nm) or []
                cum_out = int(mu.get("outputTokens") or 0)
                if cum_out < out_was.get(nm, 0):  # a restart that left no time_origin_ms
                    out_was[nm] = 0
                    close(nm)
                extra = cum_out - out_was.get(nm, 0) - sum(rows[k][8] for k in ks)
                out_was[nm] = cum_out
                now[nm] = {f: int(mu.get(f) or 0) for f in cols}
                rest = {"outputTokens": 0}
                if extra > 0 and ks:
                    shown = sum(rows[k][8] for k in ks)
                    adds = [extra * rows[k][8] // shown if shown else extra // len(ks) for k in ks]
                    adds[-1] += extra - sum(adds)
                    for k, add in zip(ks, adds):
                        rows[k][8] += add
                elif extra > 0:
                    rest["outputTokens"] = extra
                dn, sn, ow = done.get(nm) or {}, seen.get(nm) or {}, owed.setdefault(nm, {})
                for f in cols:
                    rest[f] = max(0, dn.get(f, 0) + now[nm][f] - sn.get(f, 0) - ow.get(f, 0))
                    ow[f] = ow.get(f, 0) + rest[f]
                if any(rest.values()) and (e.get("timestamp") or e.get("created_at")):
                    k = f"{src}@{e.get('uuid') or e.get('created_at')}|{nm}"
                    rows[k] = [k, utc_str(e.get("timestamp") or e["created_at"]), slug, sid, 1, mdl, None,
                               rest["inputTokens"], rest["outputTokens"], rest["cacheCreationInputTokens"], 0,
                               rest["cacheReadInputTokens"], 0, 0, src, None, 0, None, None, account]
            pend = {}
            continue
        m = e.get("message")
        us = m.get("usage") if isinstance(m, dict) else None
        ts = e.get("timestamp") or e.get("created_at")
        if not ts:
            continue
        try:
            ts = utc_str(ts)
        except Exception:
            continue
        sub = bool(e.get("parent_tool_use_id"))
        k = f"{m['id']}|{e.get('request_id') or ''}" if isinstance(m, dict) and m.get("id") else None
        parse_details(e, ts, src, slug, sid, sub, k if isinstance(us, dict) else None, ext)
        if t != "assistant" or not isinstance(us, dict) or not k:
            continue
        cc = us.get("cache_creation") or {}
        w5, w1 = int(cc.get("ephemeral_5m_input_tokens") or 0), int(cc.get("ephemeral_1h_input_tokens") or 0)
        if w5 + w1 == 0 and us.get("cache_creation_input_tokens"):
            w5 = int(us["cache_creation_input_tokens"])
        stu, otd = us.get("server_tool_use") or {}, us.get("output_tokens_details") or {}
        row = [k, ts, slug, sid, 1 if sub else 0, m.get("model"), us.get("speed"), int(us.get("input_tokens") or 0),
               int(us.get("output_tokens") or 0), w5, w1, int(us.get("cache_read_input_tokens") or 0),
               int(stu.get("web_search_requests") or 0), int(stu.get("web_fetch_requests") or 0), src, None,
               int(otd.get("thinking_tokens") or 0) if isinstance(otd, dict) else 0, None, None, account]
        old = rows.get(k)
        if old is None:
            rows[k] = row
            nm = norm_model(m.get("model"))
            pend.setdefault(nm, []).append(k)
            sn = seen.setdefault(nm, {})
            for f, ix in cols.items():
                sn[f] = sn.get(f, 0) + sum(row[i] for i in ix)
        else:  # the same response again (a resumed session repeats its history): keep the largest of each figure
            old[1] = min(old[1], ts)
            for i in (7, 8, 9, 10, 11, 12, 13, 16):
                old[i] = max(old[i], row[i])
    return [tuple(r) for r in rows.values()], ext, min((r[1] for r in rows.values()), default=None)


def store_cloud(conn, got, stats):
    """Write what fetch_cloud brought into the ledger (inside the run's transaction)."""
    if got is None:
        return
    n0, touched = conn.execute("SELECT count(*) FROM responses").fetchone()[0], set()
    for s, evs in got["sessions"]:
        rows, ext, first = cloud_rows(s, evs, got["account"])
        if rows:
            touched.add(s["id"])
            c0 = conn.total_changes
            conn.executemany(UPSERT, rows)
            conn.execute("INSERT OR IGNORE INTO session_accounts VALUES (?,?,?)", (s["id"], first, got["account"]))
            if conn.total_changes != c0 and (stats.get("min_new_ts") is None or first < stats["min_new_ts"]):
                stats["min_new_ts"] = first
        conn.executemany(TOOL_USE, ext["uses"])
        conn.executemany(TOOL_RESULT, ext["results"])
        conn.executemany(SESSION_EVENT, ext["sev"])
        if s.get("title"):
            conn.execute("INSERT OR REPLACE INTO session_titles VALUES (?,?,?)", (s["id"], "custom", s["title"]))
        got["state"]["seen"][s["id"]] = s.get("last_event_at") or s.get("updated_at")
    if touched:
        mark_api(conn, touched)
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('cloud_fetch', ?)", (json.dumps(got["state"]),))
    stats["cloud_added"] = conn.execute("SELECT count(*) FROM responses").fetchone()[0] - n0


# ---------------------------------------------------------------- accounts (2026-10-07)
class AccountScope:
    """Which account a page is for. Each account has its own weekly window, official number, calibration, forecast and
    billing month, so a page shows one account: `sel`, or everything when the ledger knows at most one account (sel None).
    A row without an account (sent by a sync tool older than accounts) counts as the default account's."""

    def __init__(self, ids, default, sel):
        self.ids, self.default, self.sel = ids, default, sel

    def ok(self, a):
        return self.sel is None or (a or self.default) == self.sel

    @property
    def id(self):
        return self.sel or self.default


def account_ids(conn):
    """Every account in the ledger, in the order of its first response."""
    return [a for a, _ in conn.execute("SELECT account, MIN(ts) m FROM responses WHERE account IS NOT NULL GROUP BY account ORDER BY m")]


def default_account(conn, ids, now=None):
    """The account a page shows when none is chosen: the one with the most responses in the last 7 days, else the last used."""
    if len(ids) <= 1:
        return ids[0] if ids else None
    api = set(api_ids(conn))  # usage paid from API credit has no limit of its own to show: never the default
    if all(a in api for a in ids):
        api = set()
    ids = [a for a in ids if a not in api]
    since = to_utc_str((now or datetime.now()) - timedelta(days=7))
    rows = [r for r in conn.execute("SELECT account, COUNT(*) FROM responses WHERE ts>=? AND account IS NOT NULL GROUP BY account",
                                    (since,)).fetchall() if r[0] not in api]
    if rows:
        return max(rows, key=lambda r: (r[1], -ids.index(r[0]) if r[0] in ids else -len(ids)))[0]
    r = max(((conn.execute("SELECT MAX(ts) FROM responses WHERE account=?", (a,)).fetchone()[0] or "", a) for a in ids), default=None)
    return r[1] if r else None


def account_scope(conn, settings, now=None):
    """settings["account"]: the account chosen (the viewers' «حساب» picker), settings["default_account"]: the default the
    viewer already worked out (so a build and the picker agree on it)."""
    ids = account_ids(conn)
    default = settings.get("default_account") if settings.get("default_account") in ids else default_account(conn, ids, now)
    sel = None
    if len(ids) > 1:
        sel = settings.get("account") if settings.get("account") in ids else default
    return AccountScope(ids, default, sel)


def live_for(conn, live, af):
    """The official number a page of one account starts from: the live one when it is that account's, else the newest one
    stored for that account (None when it has none: the window then comes from the fallback reset day)."""
    if af is None or af.sel is None:
        return live
    if live:
        a = live.get("account")
        if a is None and live.get("fetched_ms") is not None:
            r = conn.execute("SELECT account FROM usage_snapshots WHERE fetched_ms=?", (live["fetched_ms"],)).fetchone()
            a = r[0] if r else None
        if (a or af.default) == af.sel:
            return live
    r = conn.execute("SELECT fetched_ms, window_start, window_end, percent, claude_code_share, raw, account FROM usage_snapshots "
                     "WHERE account=? OR (? AND account IS NULL) ORDER BY fetched_ms DESC LIMIT 1", (af.sel, af.sel == af.default)).fetchone()
    return snap_dict(*r) if r else None


def fa_digits(x):
    return str(x).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def account_names(conn, ids=None):
    """{account id: name}: the name given with `--name-account` (ACCOUNT_NAMES_FILE), else «حساب n» in order of first use,
    or «اعتبار API» for usage paid from API credit (with its account's name when more than one account has some)."""
    ids = account_ids(conn) if ids is None else ids
    own = load_json(ACCOUNT_NAMES_FILE, {}) or {}
    rev = api_ids(conn)
    api = [a for a in ids if a in rev]
    out = {a: str(own.get(a) or "").strip() or f"حساب {fa_digits(i + 1)}" for i, a in enumerate(x for x in ids if x not in rev)}
    for a in api:
        b = rev[a]
        out[a] = str(own.get(a) or "").strip() or "اعتبار API" + (f" · {out.get(b) or 'بی‌حساب'}" if len(api) > 1 else "")
    return out


def save_account_name(conn, prefix, name):
    """Name an account (an id or its first characters); an empty name gives it back its automatic one. Returns its id."""
    ids = account_ids(conn)
    hit = [a for a in ids if a.startswith(prefix.strip().lower())]
    if len(hit) != 1:
        raise ValueError(f"{len(hit)} accounts start with {prefix!r}; ids: {', '.join(ids)}")
    own = load_json(ACCOUNT_NAMES_FILE, {}) or {}
    if name.strip():
        own[hit[0]] = name.strip()
    else:
        own.pop(hit[0], None)
    os.makedirs(os.path.dirname(ACCOUNT_NAMES_FILE) or ".", exist_ok=True)
    with open(ACCOUNT_NAMES_FILE, "w", encoding="utf-8") as f:
        json.dump(own, f, ensure_ascii=False, indent=1)
    return hit[0]


def save_account_setting(conn, prefix, field, value):
    """Set one thing the owner knows about an account (an id or its first characters; None for the default account):
    `price` (monthly dollars) or `renews` (the next renewal date). A false value removes it. Returns the account's id."""
    ids = account_ids(conn)
    if prefix is None:
        hit = [default_account(conn, ids)] if ids else []
    else:
        hit = [a for a in ids if a.startswith(prefix.strip().lower())]
    if len(hit) != 1:
        raise ValueError(f"{len(hit)} accounts start with {prefix!r}; ids: {', '.join(ids)}")
    if field == "renews" and value:
        value = value.strip()
        datetime.strptime(value, "%Y-%m-%d %H:%M" if " " in value else "%Y-%m-%d")  # refuses anything else
    own = load_json(ACCOUNT_SETTINGS_FILE, {}) or {}
    g = own.setdefault(hit[0], {})
    if value:
        g[field] = round(float(value), 2) if field == "price" else value
    else:
        g.pop(field, None)
    if not g:
        own.pop(hit[0])
    os.makedirs(os.path.dirname(ACCOUNT_SETTINGS_FILE) or ".", exist_ok=True)
    with open(ACCOUNT_SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump(own, f, ensure_ascii=False, indent=1)
    return hit[0]


def accounts_overview(conn, settings, now=None):
    """Every account with its name, plan and subscription date, as the pickers and the CLI list them."""
    ids = account_ids(conn)
    default = default_account(conn, ids, now)
    names = account_names(conn, ids)
    out = []
    for a in ids:
        h = conn.execute("SELECT tier, org_type, subscription_created_at FROM plan_history WHERE account=? ORDER BY observed_utc DESC LIMIT 1",
                         (a,)).fetchone()
        p = plan_info({"tier": h[0], "org_type": h[1]}, settings) if h else None
        first, last, n = conn.execute("SELECT MIN(ts), MAX(ts), COUNT(*) FROM responses WHERE account=?", (a,)).fetchone()
        out.append({"id": a, "name": names[a], "plan": (p or {}).get("name") or (h[0] if h else None),
                    "sub_created": h[2] if h else None, "default": a == default, "responses": n, "first": first, "last": last})
    return {"ids": ids, "default": default, "accounts": out}


def account_block(conn, af, settings):
    """data["account"]: the account a page is for, when the ledger knows more than one (the heading names it)."""
    if not af.ids:
        return None
    names = account_names(conn, af.ids)
    h = conn.execute("SELECT tier, org_type, subscription_created_at FROM plan_history WHERE account=? ORDER BY observed_utc DESC LIMIT 1",
                     (af.id,)).fetchone()
    p = plan_info({"tier": h[0], "org_type": h[1]}, settings) if h else None
    return {"id": af.id, "name": names.get(af.id), "plan": (p or {}).get("name") or (h[0] if h else None),
            "sub_created": h[2] if h else None, "count": len(af.ids), "default": af.id == af.default,
            "api": af.id in api_ids(conn)}


# ---------------------------------------------------------------- window
def fallback_end(now, settings):
    fr = settings.get("fallback_reset") or {}
    wd = str(fr.get("weekday", "Tuesday")).lower()
    wd = WEEKDAYS.index(wd) if wd in WEEKDAYS else 1
    h, mi = int(fr.get("hour", 17)), int(fr.get("minute", 30))
    d = now.replace(hour=h, minute=mi, second=0, microsecond=0)
    d += timedelta(days=(wd - d.weekday()) % 7)
    while d <= now:
        d += timedelta(days=7)
    return d


def compute_window(now, weeks_ago, live, settings):
    """Returns (start, end, source, source_label) as naive local datetimes."""
    rolled = 0
    if live:
        end, start = local(live["window_end"]), local(live["window_start"])
        while end <= now:
            start, end = end, end + timedelta(days=7)
            rolled += 1
        source = "claude_code_cache"
        label = "Claude Code cache (~/.claude.json)" + (f", rolled forward {rolled} week(s)" if rolled else "")
    else:
        end = fallback_end(now, settings)
        start = end - timedelta(days=7)
        source = "fallback"
        label = "fallback reset day/hour from report-settings.json (cache missing)"
    if weeks_ago:
        start -= timedelta(days=7 * weeks_ago)
        end -= timedelta(days=7 * weeks_ago)
        label += f", shifted back {weeks_ago} week(s)"
    return start, end, source, label, rolled


# ---------------------------------------------------------------- calibration
def fetched_local(s):
    return datetime.fromtimestamp(s["fetched_ms"] / 1000)


def load_limit_events(conn, a, b, af=None):
    return [{"at": local(ts), "kind": k, "text": t, "project": p}
            for ts, k, t, p, ac in conn.execute("SELECT ts,kind,text,project,account FROM limit_events WHERE ts>=? AND ts<? ORDER BY ts",
                                                (to_utc_str(a), to_utc_str(b))) if af is None or af.ok(ac)]


def find_resets(events, recs, snaps_in, start, end):
    """Points inside [start, end) where the weekly meter started again from (near) zero.

    A weekly-limit refusal followed by sustained real usage before the window ends means the limit was lifted early (as on
    2026-10-01); a later official number below 100 confirms it, one at or above 100 means usage was billed past the limit and
    is not a reset. An official number that falls between two snapshots is a reset too (its exact time is unknown)."""
    hits = [e["at"] for e in events if e["kind"] == "weekly" and start <= e["at"] < end]
    clusters = []
    for t in hits:
        if clusters and t - clusters[-1][-1] <= timedelta(hours=2):
            clusters[-1].append(t)
        else:
            clusters.append([t])
    # only the window and the 6 hours after it can decide (`recs` are sorted): a build calibrates dozens of windows on the
    # same records, and reading all of them for each took a tenth of a month's build (2026-10-22)
    lo = bisect.bisect_left(recs, start, key=lambda r: r["ts"]) if clusters else 0
    hi = bisect.bisect_left(recs, end + timedelta(hours=6), key=lambda r: r["ts"]) if clusters else 0
    real = [r["ts"] for r in recs[lo:hi] if r["ok"] and sum(r["v"]) > 0]
    resets = []
    for cl in clusters:
        i = bisect.bisect_right(real, cl[-1])
        if i >= len(real) or real[i] >= end:
            continue
        resumed = real[i]
        if bisect.bisect_left(real, resumed + timedelta(hours=6)) - i < 20:
            continue  # a few in-flight responses after the refusal, not resumed work
        later = [s for s in snaps_in if fetched_local(s) > resumed and s["percent"] is not None]
        confirmed = (later[0]["percent"] < 100) if later else None
        if confirmed is False:
            continue
        resets.append({"hit_at": cl[0], "resumed_at": resumed, "confirmed": confirmed, "source": "limit_message",
                       "refusals": len(cl), "level_before": 100})
    prev = None
    for s in snaps_in:
        if s["percent"] is None:
            continue
        if prev is not None and s["percent"] < prev["percent"] - 1:
            a, b = fetched_local(prev), fetched_local(s)
            if not any(a <= r["resumed_at"] <= b for r in resets):
                resets.append({"hit_at": None, "resumed_at": a, "confirmed": True, "source": "official_drop", "refusals": 0,
                               "level_before": prev["percent"]})
        prev = s
    resets.sort(key=lambda r: r["resumed_at"])
    return resets


def calibrate(start, end, now, snaps, events, recs, cost_range):
    """Dollars (API-equivalent) per 1 % of the weekly limit for the window [start, end), and everything derived from the
    official snapshots: the estimate now, resets, and a back-test of each snapshot against the one before it."""
    in_win = [s for s in snaps if start <= fetched_local(s) < end]
    valid_in = [s for s in in_win if s["percent"] is not None and s["percent"] >= 5]
    fallback = False
    chosen = valid_in[-1] if valid_in else None
    if chosen is None:
        anyv = [s for s in snaps if s["percent"] is not None and s["percent"] >= 5]
        if anyv:
            chosen, fallback = anyv[-1], True
    resets = find_resets(events, recs, in_win, start, end)
    share_latest = next((s["share"] for s in reversed(in_win) if s["share"] is not None), 100)

    def eff_start(t, base):
        return max([base] + [r["resumed_at"] for r in resets if r["resumed_at"] <= t])

    def upp(s, own=True):
        den = s["percent"] * (s["share"] if s["share"] is not None else 100) / 100
        if not den:
            return None
        f = fetched_local(s)
        base = local(s["window_start"])
        c = cost_range(eff_start(f, base) if own else base, f)
        return c / den if c > 0 else None

    source = "official" if chosen is not None and not fallback else None
    hit_rate = None
    if not valid_in:
        # no official number in this window, but a weekly-limit refusal is one: the meter stood at 100 % at that moment
        wh = [e["at"] for e in events if e["kind"] == "weekly" and start <= e["at"] < min(end, now)]
        if wh:
            h = wh[0]
            c = cost_range(eff_start(h - timedelta(microseconds=1), start), h)
            hit_rate = c / share_latest if c > 0 and share_latest else None
    if hit_rate:
        usd_per_pct, chosen, fallback, source = hit_rate, None, False, "limit_hit"
    elif chosen is not None and fallback:
        # borrowed from another window: take that window's own (reset-aware) rate
        usd_per_pct = calibrate(local(chosen["window_start"]), local(chosen["window_end"]), now, snaps, events, recs, cost_range)["usd_per_pct"]
        source = "borrowed"
    else:
        usd_per_pct = upp(chosen) if chosen else None
    obs = [{"kind": "official", "at": fetched_local(s).strftime(FMT), "percent": s["percent"],
            "usd_per_pct": round(upp(s), 2) if upp(s) else None} for s in valid_in]
    for r in resets:
        if r["hit_at"] is None:
            continue
        c = cost_range(eff_start(r["hit_at"] - timedelta(microseconds=1), start), r["hit_at"])
        obs.append({"kind": "limit_hit", "at": r["hit_at"].strftime(FMT), "percent": 100,
                    "usd_per_pct": round(c / share_latest, 2) if c > 0 and share_latest else None})
    obs.sort(key=lambda o: o["at"])
    vals = [v for v in (upp(s) for s in valid_in) if v]
    spread = None
    if vals:
        spread = {"min": round(min(vals), 2), "max": round(max(vals), 2), "snapshots": len(vals),
                  "relative_pct": round((max(vals) - min(vals)) / min(vals) * 100, 1) if min(vals) else None}

    upto = min(end, now + timedelta(microseconds=1))
    now_pct = since_fetch = None
    if usd_per_pct:
        after = [r for r in resets if r["resumed_at"] <= now]
        if source != "official":
            a = after[-1]["resumed_at"] if after else start
            since_fetch = cost_range(a, upto)
            now_pct = since_fetch / usd_per_pct
        else:
            fl = fetched_local(chosen)
            later = [r for r in after if r["resumed_at"] > fl]
            if later:
                since_fetch = cost_range(later[-1]["resumed_at"], upto)
                now_pct = since_fetch / usd_per_pct
            else:
                since_fetch = cost_range(fl, upto)
                now_pct = chosen["percent"] + since_fetch / usd_per_pct

    bt = []
    for p, s in zip(valid_in, valid_in[1:]):
        a, b = fetched_local(p), fetched_local(s)
        row = {"from": a.strftime(FMT), "to": b.strftime(FMT), "start_percent": p["percent"], "actual": s["percent"]}
        u = upp(p)
        if any(a < r["resumed_at"] <= b for r in resets):
            row["skipped"] = "reset"
        elif not u:
            row["skipped"] = "no_rate"
        else:
            row["predicted"] = round(p["percent"] + cost_range(a, b) / u, 2)
            row["error_pts"] = round(row["predicted"] - s["percent"], 2)
        bt.append(row)
    done = [r for r in resets if r["resumed_at"] <= now]
    consumed = (sum(r["level_before"] for r in done) + now_pct) if now_pct is not None else None
    return {"in_win": in_win, "valid_in": valid_in, "chosen": chosen, "fallback": fallback, "usd_per_pct": usd_per_pct,
            "spread": spread, "now_pct": now_pct, "since_fetch": since_fetch, "resets": resets, "observations": obs,
            "backtest": bt, "consumed_pct": consumed, "source": source}


def resets_public(resets):
    return [{"hit_at": r["hit_at"].strftime(FMT) if r["hit_at"] else None, "resumed_at": r["resumed_at"].strftime(FMT),
             "confirmed": r["confirmed"], "source": r["source"], "refusals": r["refusals"], "level_before": r["level_before"]}
            for r in resets]


# ---------------------------------------------------------------- report building
def project_names(conn):
    slugs = sorted(r[0] for r in conn.execute("SELECT DISTINCT project FROM responses"))
    paths = dict(conn.execute("SELECT project, cwd FROM project_paths"))
    names, used = {}, set()
    for s in slugs:
        n = short(path_slug(s, paths.get(s))) or s
        base, i = n, 2
        while n.lower() in used:
            n = f"{base}-{i}"
            i += 1
        used.add(n.lower())
        names[s] = n
    return names


def family(model):
    m = (model or "").lower()
    return "fable" if "fable" in m or "mythos" in m else "sonnet" if "sonnet" in m else "opus" if "opus" in m else "haiku" if "haiku" in m else "other"


def cum_grid(a, b, now):
    """(upto, step in hours, number of buckets) of a path chart over [a, b) seen at `now`: a quarter hour up to two days
    elapsed (so a day's page has a smooth path; added with the day period on 2026-10-10), an hour up to 8 days, 6 hours up
    to 35 days, a day beyond."""
    upto = max(min(b, now), a)
    span_h = max((upto - a).total_seconds() / 3600, 1e-9)
    step = 0.25 if span_h <= 48 else 1 if span_h <= 8 * 24 else 6 if span_h <= 35 * 24 else 24
    return upto, step, max(1, math.ceil(span_h / step))


def funds_path(rows, a, b, now, g_of, wfun):
    """The cumulative usage of each group (project) through the span, for the chart «مسیر مصرف پروژه‌ها» of the central
    report's projects tab (2026-10-10), and of each model for «مسیر مصرف مدل‌ها» (`model_path`, 2026-10-12): per group key, the running total at the end of each bucket of cum_grid, in
    API-equivalent dollars and, when every record has a rate, in % of the span's capacity (`wfun(r)` = % per dollar)."""
    upto, step, n = cum_grid(a, b, now)
    have = bool(rows) and all(wfun(r) is not None for r in rows)
    acc = {}
    for r in rows:
        i = min(n - 1, max(0, int((r["ts"] - a).total_seconds() / 3600 // step)))
        bc, bp = acc.setdefault(g_of(r), ([0.0] * n, [0.0] * n))
        bc[i] += r["cost"]
        if have:
            bp[i] += r["cost"] * wfun(r)
    series = {}
    for k, (bc, bp) in acc.items():
        cc, cp, sc, sp = [], [], 0.0, 0.0
        for i in range(n):
            sc += bc[i]
            sp += bp[i]
            cc.append(round(sc, 3))
            cp.append(round(sp, 4))
        series[k] = {"usd": cc, "pct": cp if have else None}
    return {"start": a.strftime(FMT), "end": upto.strftime(FMT), "step_hours": step, "n": n, "has_pct": have, "series": series}


def earlier_span(k, rs, a, b, names, pct_of, day_offs, group=None, limit_of=None):
    """One of the two spans before the page's, for the comparison lines «۱ … قبل» / «۲ … قبل» (2026-10-24, the owner's
    request): the cumulative usage of each project, model and (central report) group through [a, b) on cum_grid's grid of the
    whole span, their sum, and the usage of each of the page's days (`day_offs`, each day's start and end measured from the
    page's start, laid on this span's start). In % of this span's own capacity (`pct_of(r)`, None without a rate), else in
    dollars; `limit_of(r)` adds the sum in % of the weekly limit (the Claude window's chart). None with no records."""
    if not rs:
        return None
    _, step, n = cum_grid(a, b, b)
    xs = [pct_of(r) for r in rs]
    has = None not in xs
    if not has:
        xs = [r["cost"] for r in rs]
    ls = [limit_of(r) for r in rs] if limit_of is not None else None
    # one pass over the records, the buckets of every grouping filled together (2026-10-24: a pass per grouping cost seconds)
    tot, lim, pj, md, gp = [0.0] * n, [0.0] * n, {}, {}, {}
    for j, r in enumerate(rs):
        i = min(n - 1, max(0, int((r["ts"] - a).total_seconds() / 3600 // step)))
        x = xs[j]
        tot[i] += x
        for acc, g in ((pj, r["proj"]), (md, r["model"])) + (((gp, group(r)),) if group else ()):
            bk = acc.get(g)
            if bk is None:
                bk = acc[g] = [0.0] * n
            bk[i] += x
        if ls is not None and ls[j] is not None:
            lim[i] += ls[j]

    def run(bk):
        s_, c = 0.0, []
        for x in bk:
            s_ += x
            c.append(round(s_, 3))
        return c
    byname = {}
    for p, bk in pj.items():
        nm = names.get(p, short(p))
        byname[nm] = bk if nm not in byname else [x + y for x, y in zip(byname[nm], bk)]
    tss = [r["ts"] for r in rs]
    days = []
    for o0, o1 in day_offs:
        lo, hi = max(a, a + o0), min(b, a + o1)
        days.append(round(sum(xs[bisect.bisect_left(tss, lo):bisect.bisect_left(tss, hi)]), 3) if lo < hi else None)
    e = {"k": k, "start": a.strftime(FMT), "end": b.strftime(FMT), "step_hours": step, "n": n, "unit": "pct" if has else "usd",
         "total": run(tot), "projects": {g: run(v) for g, v in byname.items()}, "models": {g: run(v) for g, v in md.items()},
         "days": days}
    if group:
        e["groups"] = {g: run(v) for g, v in gp.items()}
    if ls is not None and None not in ls:
        e["limit"] = run(lim)
    return e


def pace_line(C):
    """The usage the page shows, summed over its projects, as % of the span's capacity at the end of each bucket of
    compare_data's grid: the chart «مصرف در برابر گذشت زمان», which sets it against a straight line from 0 at the start to
    100 at the end (2026-10-10, the owner's request). Kept in the system view, which drops `compare`. None without rates."""
    if not C or not C.get("has_pct") or not C.get("series"):
        return None
    tot = [round(sum(s["pct"][i] for s in C["series"].values()), 3) for i in range(C["n"])]
    return {"start": C["start"], "end": C["end"], "step_hours": C["step_hours"], "n": C["n"], "pct": tot}


def compare_data(cur, a, b, now, names, wfun, prev=None, pa=None, pend=None, pwfun=None):
    """Per-project detail for the comparison charts of the «پروژه‌ها» tab (2026-10-07): the cumulative usage of each
    project through the span, its usage by hour of day, and how it works (cost per response and per session, model families,
    subagents, cache reads). Values come both in API-equivalent dollars and, when every record has a rate, in % of the weekly
    limit (`wfun(r)` = % per dollar for that record). `prev` (records of the previous period, which starts at `pa` and ends at
    `pend`) gives `same_point`: each project's usage in the previous period up to the same elapsed time, so a running period
    is compared with the same stretch of the one before rather than with the whole of it."""
    upto, step, n = cum_grid(a, b, now)
    have = bool(cur) and all(wfun(r) is not None for r in cur)
    per = collections.defaultdict(list)
    for r in cur:
        per[r["proj"]].append(r)
    series, hours, style = {}, {}, []
    for p, rs in sorted(per.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        nm = names.get(p, short(p))
        bc, bp = [0.0] * n, [0.0] * n
        hc, hp = [0.0] * 24, [0.0] * 24
        fam = collections.defaultdict(float)
        for r in rs:
            i = min(n - 1, int((r["ts"] - a).total_seconds() / 3600 // step))
            v = r["cost"] * wfun(r) if have else 0.0
            bc[i] += r["cost"]
            bp[i] += v
            hc[r["ts"].hour] += r["cost"]
            hp[r["ts"].hour] += v
            fam[family(r["model"])] += r["cost"]
        cc, cp, sc, sp = [], [], 0.0, 0.0
        for i in range(n):
            sc += bc[i]
            sp += bp[i]
            cc.append(round(sc, 3))
            cp.append(round(sp, 4))
        series[nm] = {"usd": cc, "pct": cp if have else None}
        hours[nm] = {"usd": [round(x, 3) for x in hc], "pct": [round(x, 4) for x in hp] if have else None}
        c = sum(r["cost"] for r in rs)
        toks = sum(sum(r["v"]) for r in rs)
        sess = {r["sess"] for r in rs}
        style.append({"name": nm, "responses": len(rs), "sessions": len(sess), "cost_usd": round(c, 2),
                      "pct_points": round(sum(bp), 3) if have else None,
                      "usd_per_response": round(c / len(rs), 4) if rs else None,
                      "usd_per_session": round(c / len(sess), 2) if sess else None,
                      "families": {k: round(v / c, 4) for k, v in sorted(fam.items(), key=lambda kv: -kv[1])} if c else {},
                      "subagent_share": round(sum(r["cost"] for r in rs if r["sub"]) / c, 4) if c else 0,
                      "cache_read_share": round(sum(r["v"][4] for r in rs) / toks, 4) if toks else 0,
                      "days_active": len({r["ts"].date() for r in rs}),
                      "first": rs[0]["ts"].strftime(FMT), "last": rs[-1]["ts"].strftime(FMT)})
    same = None
    if prev is not None and pa is not None:
        cut = min(pa + (upto - a), pend or pa + (upto - a))
        pr = [r for r in prev if pa <= r["ts"] < cut]
        phave = pwfun is not None and all(pwfun(r) is not None for r in pr)
        acc = collections.defaultdict(lambda: [0.0, 0.0])
        for r in pr:
            x = acc[names.get(r["proj"], short(r["proj"]))]
            x[0] += r["cost"]
            x[1] += r["cost"] * pwfun(r) if phave else 0.0
        same = {"until": cut.strftime(FMT), "projects": {k: {"usd": round(v[0], 2), "pct": round(v[1], 3) if phave else None} for k, v in acc.items()}}
    return {"start": a.strftime(FMT), "end": upto.strftime(FMT), "step_hours": step, "n": n, "has_pct": have,
            "series": series, "hours": hours, "style": style, "same_point": same,
            "model_time": model_time(per, a, b, upto, names, wfun if have else None)}


def model_time(per, a, b, upto, names, wfun):
    """Each project's usage by model through the span (2026-10-07, the chart «مدل‌های هر پروژه در طول زمان»): one bucket per
    6 hours of the clock when the span is at most 8 days (a Claude window), per calendar day up to 62 days, per 7 days from
    the first day beyond that, as the day columns are. A 6-hour bucket cut to less than half by the span's edge joins its
    neighbour. Buckets after `upto` are marked `future`. Values are API-equivalent dollars per model, plus each bucket's total
    in % of the weekly limit when every record has a rate."""
    d0 = a.replace(hour=0, minute=0, second=0, microsecond=0)
    span = b - a
    step = 6 if span <= timedelta(days=8) else 24 if span <= timedelta(days=62) else 168
    starts, t = [], d0
    while t < b:
        if t + timedelta(hours=step) > a:
            starts.append(max(t, a))
        t += timedelta(hours=step)
    if step == 6:
        half = timedelta(hours=3)
        if len(starts) > 2 and starts[1] - starts[0] < half:
            del starts[1]
        if len(starts) > 2 and b - starts[-1] < half:
            del starts[-1]
    buckets = [{"start": s.strftime(FMT), "end": (starts[i + 1] if i + 1 < len(starts) else b).strftime(FMT), "future": s >= upto}
               for i, s in enumerate(starts)]
    out = []
    for p, rs in sorted(per.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        mods = collections.defaultdict(lambda: [0.0] * len(starts))
        pct = [0.0] * len(starts)
        for r in rs:
            i = max(0, bisect.bisect_right(starts, r["ts"]) - 1)
            mods[r["model"]][i] += r["cost"]
            if wfun:
                pct[i] += r["cost"] * wfun(r)
        out.append({"name": names.get(p, short(p)),
                    "models": {m: [round(x, 3) for x in v] for m, v in sorted(mods.items(), key=lambda kv: -sum(kv[1])) if sum(v) > 0},
                    "pct": [round(x, 3) for x in pct] if wfun else None})
    return {"step_hours": step, "buckets": buckets, "projects": out}


TREND_MEMO = collections.OrderedDict()  # a closed window's summary for trend_weeks, kept across builds (2026-10-22)
TREND_MEMO_MAX = 256


def pricer_print(pricer):
    """What a record's prices depend on: prices.json as loaded and learnt, and when each model was first used (successor)."""
    return hash(repr((sorted(pricer.models.items()), sorted(pricer.seen.items()), pricer.m5, pricer.m1, pricer.fast)))


def window_key(conn, wa, wb, snaps, events, af, scen, pp):
    """The memo key of the closed window [wa, wb) of trend_weeks: its records as SQL sums them per account and project (a late
    push, a moved account or an updated response changes it), over the window and the hours after it that find_resets reads,
    with the window's official numbers and weekly-limit refusals, the account, the «what if» view and the prices."""
    rows = tuple(r for r in conn.execute(
        "SELECT account,project,count(*),total(input),total(output),total(cache_write_5m),total(cache_write_1h),total(cache_read),"
        "max(rowid) FROM responses WHERE ts>=? AND ts<? GROUP BY account,project",
        (to_utc_str(wa - timedelta(hours=1)), to_utc_str(wb + timedelta(hours=7)))) if af is None or af.ok(r[0]))
    sn = tuple((s["fetched_ms"], s["percent"], s["share"], s["window_start"]) for s in snaps if wa <= fetched_local(s) < wb)
    ev = tuple(e["at"] for e in events if e["kind"] == "weekly" and wa <= e["at"] < wb)
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    return (db, wa, wb, (af.sel, af.default) if af is not None else None, scen, pp, rows, sn, ev)


def window_summary(rs, cal, now):
    """A window of trend_weeks as its page needs it: its own rate, the free resets, every record's API-equivalent dollars, and per
    project, session and model shown the records, dollars and what the old models cost beyond the newer ones. A page applies
    its own projects, names and groups to it (show and group read only `proj`, `sess` and `model`)."""
    agg = {}
    tot = 0.0
    for r in rs:
        c, c0, cs = api(r), api(r, "cost0"), api(r, "cs")
        k = (r["proj"], r["sess"], r.get("model") or "?")
        a = agg.get(k)
        if a is None:
            a = agg[k] = [0, 0.0, 0.0]
        a[0] += 1
        a[1] += c
        if c0 > cs:
            a[2] += c0 - cs
        tot += c
    # a borrowed rate is another window's (the latest official number's), so the page works it out itself (trend_weeks)
    return {"usd": cal["usd_per_pct"] if cal["source"] != "borrowed" else None, "source": cal["source"],
            "nres": len([x for x in cal["resets"] if x["resumed_at"] <= now]),
            "total": tot, "rows": [(Rec(proj=p, sess=s, model=m), n, c, lo) for (p, s, m), (n, c, lo) in agg.items()]}


def trend_weeks(conn, now, live, settings, pricer, recs, snaps, end_at, show, names, count=8, af=None, group=None):
    """The last `count` Claude windows up to the one holding `end_at`, each with every project's usage (2026-10-07): the trend
    chart of the comparison tab. Each window is calibrated on its own, as the period pages' «هفته‌های این بازه» are. Since
    2026-10-09 its % points are of that window's capacity: one weekly limit, plus one for each free reset used in it
    (`limit_pct_points` keeps them in weekly limits). `recs` (loaded by the caller, sorted) are extended backwards
    from the ledger when they do not reach the first window. With `group` (the central server's projects, funds_block) each
    window also gets `by_group`, every group's usage, counted over every project not hidden. `show(r)` (shown_rows) says
    which records the page shows."""
    ws0 = compute_window(now, 0, live, settings)[0]
    last = math.floor((min(end_at, now) - timedelta(seconds=1) - ws0) / timedelta(days=7))
    wins = [(ws0 + timedelta(days=7 * k), ws0 + timedelta(days=7 * (k + 1))) for k in range(last - count + 1, last + 1)]
    have_from = recs[0]["ts"] if recs else min(end_at, now)
    scen = settings.get("scenario") == "new"
    events = load_limit_events(conn, wins[0][0], max(end_at, now) + timedelta(days=1), af)
    # a window closed long enough ago (find_resets reads 6 hours past its end) is summed once and kept in TREND_MEMO until
    # its records, official numbers or refusals change (2026-10-22: the chart's older weeks were three quarters of a week
    # page's build, and loading their records the largest part of it); only the windows not kept need records
    pp = pricer_print(pricer)
    keys, need = {}, None
    for wa, wb in wins:
        if wb + timedelta(hours=7) <= now:
            keys[wa] = window_key(conn, wa, wb, snaps, events, af, scen, pp)
            if keys[wa] in TREND_MEMO:
                TREND_MEMO.move_to_end(keys[wa])
                continue
        if need is None:
            need = wa
    bf = borrowed_from(snaps)
    load_from = min(need, bf) if (need is not None and bf is not None and bf >= wins[0][0]) else need
    older = []
    if load_from is not None and load_from < have_from:
        for _, t, proj, sess, _, _, _, v, _, _, _, _, _, acct, ok, wi in load_rows(
                conn, pricer, scen, to_utc_str(load_from - timedelta(hours=1)), to_utc_str(have_from)):
            if t < load_from or t >= have_from or (af is not None and not af.ok(acct)):
                continue
            older.append(Rec.of(t, proj, sess, acct, v, ok, wi, full=False))
        older.sort(key=lambda r: r["ts"])
    allr = older + [r for r in recs if r["ts"] <= now]
    tss = [r["ts"] for r in allr]
    cum = [0.0]
    for r in allr:
        cum.append(cum[-1] + api(r, "cost0"))
    hist, price = load_plan_history(conn, af), account_price(settings, af)

    def cost_range(x, y):
        return cum[bisect.bisect_left(tss, y)] - cum[bisect.bisect_left(tss, x)]

    borrowed = []

    def rate(sm):
        """The window's own rate, or the one every window without an official number or a refusal borrows: that of the
        latest official number's window (calibrate's fallback), worked out once."""
        if sm["source"] != "borrowed":
            return sm["usd"]
        if not borrowed:
            ch = [s for s in snaps if s["percent"] is not None and s["percent"] >= 5][-1]
            borrowed.append(calibrate(local(ch["window_start"]), local(ch["window_end"]), now, snaps, events, allr, cost_range)["usd_per_pct"])
        return borrowed[0]

    out = []
    for wa, wb in wins:
        sm = TREND_MEMO.get(keys.get(wa))
        if sm is None:
            lo, hi = bisect.bisect_left(tss, wa), bisect.bisect_left(tss, min(wb, now))
            sm = window_summary(allr[lo:hi], calibrate(wa, wb, now, snaps, events, allr, cost_range), now)
            if wa in keys and sm["source"] is not None:  # no rate at all: there may be one once an official number comes
                TREND_MEMO[keys[wa]] = sm
                while len(TREND_MEMO) > TREND_MEMO_MAX:
                    TREND_MEMO.popitem(last=False)
        vis = [x for x in sm["rows"] if show(x[0])]
        if not vis and not out:
            continue  # before the ledger's first record
        nres = sm["nres"]
        usd = rate(sm)
        u = usd * (1 + nres) if usd else None  # % of the window's capacity (2026-10-09)
        bp = collections.defaultdict(float)
        bm = collections.defaultdict(float)  # every model's usage (2026-10-13, the weeks section's «by model» view)
        lost = collections.defaultdict(float)  # what the old models cost beyond the newer ones (chart «مدل قدیمی در هفته‌های اخیر»)
        for r, _, c, lo_ in vis:
            n = names.get(r["proj"], short(r["proj"]))
            bp[n] += c
            bm[r["model"]] += c
            if lo_:
                lost[n] += lo_
        tot = sum(bp.values())
        lt = sum(lost.values())
        # real dollars per API-equivalent dollar in this window (2026-10-11): 1 % of its capacity costs its share of the
        # subscription ÷ 100, or ÷ what was used when more than the capacity was; the builder applies it (trend_real)
        wcost = subscription_cost(plan_segments(hist, wa, wb, settings, price)[0])
        used = sm["total"] / u if u else None
        per_w = wcost / max(100.0, used) if (wcost is not None and used is not None) else None
        out.append({"start": wa.strftime(FMT), "end": wb.strftime(FMT), "partial": wb > now,
                    "usd_per_pct": round(usd, 2) if u else None, "usd_per_capacity_pct": round(u, 4) if u else None,
                    "calibration": None if not u else {"official": "measured"}.get(sm["source"], sm["source"]),
                    "cost_usd": round(tot, 2), "pct_points": round(tot / u, 2) if u else None,
                    "limit_pct_points": round(tot / usd, 2) if u else None,
                    "resets": nres, "capacity_weeks": 1 + nres,
                    "by_project": {k: {"cost_usd": round(v, 2), "pct_points": round(v / u, 3) if u else None}
                                   for k, v in sorted(bp.items(), key=lambda kv: -kv[1])},
                    "by_model": {k: {"cost_usd": round(v, 2), "pct_points": round(v / u, 3) if u else None}
                                 for k, v in sorted(bm.items(), key=lambda kv: -kv[1])},
                    "lost_usd": round(lt, 2), "lost_pct_points": round(lt / u, 3) if u else None,
                    "lost_by_project": {k: {"cost_usd": round(v, 2), "pct_points": round(v / u, 3) if u else None}
                                        for k, v in sorted(lost.items(), key=lambda kv: -kv[1])},
                    "real_per_pct": round(per_w, 6) if per_w is not None else None,
                    "real_per_api": per_w / u if per_w is not None else None})
        if group:
            bg = collections.defaultdict(float)
            for r, _, c, _ in vis:
                bg[group(r)] += c
            out[-1]["by_group"] = {k: {"cost_usd": round(v, 2), "pct_points": round(v / u, 3) if u else None} for k, v in bg.items()}
    return out


def trend_real(weeks):
    """The windows of trend_weeks in real dollars, for a page whose money is real: each window's dollars at its own factor
    (a window with no factor, for want of a rate or a price, keeps API-equivalent dollars, `real` False)."""
    for w in weeks:
        f = w.get("real_per_api")
        w["real"] = f is not None
        if f is None:
            continue
        w["cost_usd"] = round(w["cost_usd"] * f, 2)
        w["lost_usd"] = round(w["lost_usd"] * f, 2)
        for key in ("by_project", "by_model", "lost_by_project", "by_group"):
            for x in (w.get(key) or {}).values():
                x["cost_usd"] = round(x["cost_usd"] * f, 2)
    return weeks


def scenario_rows(rows, names, wfun):
    """Per project, real and «what if» usage in API-equivalent dollars and, when every row has a weight, in % of the weekly
    limit; and which old model would have moved to which newer one."""
    have_w = wfun is not None and all(wfun(r) is not None for r in rows)
    by = collections.defaultdict(lambda: [0.0, 0.0, 0.0, 0.0])
    pairs = collections.defaultdict(lambda: [0, 0.0, 0.0])
    for r in rows:
        w = wfun(r) if have_w else 0.0
        b = by[names.get(r["proj"], short(r["proj"]))]
        b[0] += r["cost0"]
        b[1] += r["cs"]
        b[2] += r["cost0"] * w
        b[3] += r["cs"] * w
        if r["mn"]:
            z = pairs[(r["m0"], r["mn"])]
            z[0] += 1
            z[1] += r["cost0"] - r["cs"]
            z[2] += (r["cost0"] - r["cs"]) * w
    gap_usd = sum(b[0] - b[1] for b in by.values())
    gap_pct = sum(b[2] - b[3] for b in by.values()) if have_w else None
    projects = []
    for n, b in sorted(by.items(), key=lambda kv: -(kv[1][0] - kv[1][1])):
        g = (b[2] - b[3]) if have_w else (b[0] - b[1])
        tot = gap_pct if have_w else gap_usd
        projects.append({"name": n, "real_usd": round(b[0], 2), "new_usd": round(b[1], 2), "gap_usd": round(b[0] - b[1], 2),
                         "real_pct": round(b[2], 2) if have_w else None, "new_pct": round(b[3], 2) if have_w else None,
                         "gap_pct": round(b[2] - b[3], 2) if have_w else None, "share_of_gap": round(g / tot, 4) if tot and tot > 0 else 0})
    return {"by_project": projects, "gap_usd": round(gap_usd, 2), "gap_shown_pct": round(gap_pct, 2) if gap_pct is not None else None,
            "real_shown_pct": round(sum(b[2] for b in by.values()), 2) if have_w else None,
            "new_shown_pct": round(sum(b[3] for b in by.values()), 2) if have_w else None,
            "responses_moved": sum(z[0] for z in pairs.values()),
            "pairs": [{"from": a, "to": b, "responses": z[0], "gap_usd": round(z[1], 2), "gap_pct": round(z[2], 2) if have_w else None}
                      for (a, b), z in sorted(pairs.items(), key=lambda kv: -kv[1][1])]}


def scenario_limit(rows, events, start, end, now, upp, cost_range0, burn_new, hours_left, real_hit100, new_hit100):
    """When the weekly limit was reached (or is forecast to be), really and «what if». With a weekly-limit refusal in the
    window, the real meter stood at 100 % at the first one; the «what if» meter is the real one less what the newer models
    would have saved since the window began, so it reaches 100 % later, or not at all. Without one, both are forecasts."""
    if not upp:
        return None
    upto = min(end, now + timedelta(microseconds=1))
    hits = sorted(e["at"] for e in events if e["kind"] == "weekly" and start <= e["at"] < upto)
    if not hits:
        return {"real_at": real_hit100, "real_kind": "forecast" if real_hit100 else None,
                "new_at": new_hit100, "new_kind": "forecast" if new_hit100 else None}
    th = hits[0]
    m0 = 100 - cost_range0(start, th) / upp
    out = {"real_at": th.strftime(FMT), "real_kind": "hit", "new_at": None, "new_kind": None}
    acc = 0.0
    for r in rows:
        if not start <= r["ts"] < upto:
            continue
        acc += api(r, "cs")
        if m0 + acc / upp >= 100:
            out.update(new_at=r["ts"].strftime(FMT), new_kind="hit")
            return out
    m_now = m0 + acc / upp
    out["new_peak_pct"] = round(m_now, 1)
    if burn_new and hours_left > 0:
        h = (100 - m_now) / burn_new * 24
        if h < hours_left:
            out.update(new_at=(now + timedelta(hours=h)).strftime(FMT), new_kind="forecast")
    return out


def project_colors(conn, names):
    """Every project's colour slot, by first appearance in the ledger, so a project keeps its colour in every chart and period."""
    return {names.get(p, short(p)): i for i, (p,) in enumerate(conn.execute("SELECT project FROM responses GROUP BY project ORDER BY MIN(ts), project"))}


def build_data(conn, now, weeks_ago, live, settings, pricer, stats, extra_snap=None):
    pricer.learn(conn)
    scen = settings.get("scenario") == "new"  # the «what if» view: every response on the newest model already out then
    af = account_scope(conn, settings, now)  # one account's page when the ledger knows several (2026-10-07)
    if af.sel:
        live = live_for(conn, live, af)
        extra_snap = live if extra_snap is not None else None
        settings = dict(settings, _sessions=None)
    start, end, source, label, rolled = compute_window(now, weeks_ago, live, settings)
    prev_start = start - timedelta(days=7)
    real_now = now
    if weeks_ago:
        now = min(now, end)
    names = project_names(conn)

    snaps = load_snapshots(conn, af)
    if extra_snap and not any(s["fetched_ms"] == extra_snap["fetched_ms"] for s in snaps):
        snaps.append({k: extra_snap[k] for k in ("fetched_ms", "window_start", "window_end", "percent", "share", "rows")})
    snaps = [s for s in snaps if s["fetched_ms"] / 1000 <= real_now.timestamp()]

    # this window, the previous one and the window a window without an official number borrows its rate from; trend_weeks
    # reads the older windows of its chart itself. Until 2026-10-22 every window since the first official number was loaded,
    # so a build grew with the ledger's history. The window before the previous one is read for the comparison lines.
    load_from = min(x for x in (prev_start - timedelta(days=7), borrowed_from(snaps)) if x is not None)

    recs = []
    lo = to_utc_str(load_from - timedelta(hours=1))
    unknown = collections.Counter()
    for _, t, proj, sess, sub, _, speed, v, web, src, eff, th, skill, acct, ok, wi in load_rows(conn, pricer, scen, lo):
        if t < load_from or t > real_now or not af.ok(acct):
            continue
        recs.append(Rec.of(t, proj, sess, acct, v, ok, wi, sub, speed, src, eff, th, skill, web))
    recs.sort(key=lambda r: r["ts"])
    settings, showr = shown_rows(settings, recs, af)
    cur_all = [r for r in recs if start <= r["ts"] < end and r["ts"] <= now]
    vis = [r for r in cur_all if showr(r)]  # for the funds block
    cur = [r for r in cur_all if showr(r)]  # what the report shows; the limit, the rate and the forecast use cur_all
    prev = [r for r in recs if prev_start <= r["ts"] < start and showr(r)]
    for r in cur + prev:
        # "<synthetic>" marks Claude Code's own placeholder messages (no API call, zero tokens).
        if not r["ok"] and r["model"] != "<synthetic>":
            unknown[r["model"]] += 1

    # cumulative cost for calibration lookups: the real cost calibrates (and always does); the shown one draws the meter
    tss = [r["ts"] for r in recs]
    cum0, cumn = [0.0], [0.0]
    for r in recs:
        cum0.append(cum0[-1] + r["cost0"])
        cumn.append(cumn[-1] + r["cs"])

    def ranger(cm):
        return lambda a, b: cm[bisect.bisect_left(tss, b)] - cm[bisect.bisect_left(tss, a)]
    cost_range0, cost_range_new = ranger(cum0), ranger(cumn)
    cost_range = cost_range_new if scen else cost_range0

    events = load_limit_events(conn, min(prev_start, load_from), max(end, real_now) + timedelta(days=1), af)
    cal = calibrate(start, end, now, snaps, events, recs, cost_range0)
    in_win, valid_in, chosen, fallback = cal["in_win"], cal["valid_in"], cal["chosen"], cal["fallback"]
    usd_per_pct, spread = cal["usd_per_pct"], cal["spread"]
    # the window's capacity (2026-10-09): one weekly limit, plus one for each free reset used in it by now. The meter, the
    # estimate and the forecast stay in % of the weekly limit; every other % of the page is of this capacity (`ucap` per 1 %).
    kcap = 1 + len([x for x in cal["resets"] if x["resumed_at"] <= now])
    ucap = usd_per_pct * kcap if usd_per_pct else None
    hours_left = max(0.0, (end - now).total_seconds() / 3600)
    upto_ = min(end, now + timedelta(microseconds=1))
    base = max([start] + [x["resumed_at"] for x in cal["resets"] if x["resumed_at"] <= now])

    def saved(a):  # % points of the limit the newer models would not have used since `a`
        return (cost_range0(a, upto_) - cost_range_new(a, upto_)) / usd_per_pct if usd_per_pct else 0.0

    def outlook(nowp, key):
        last24 = sum(r[key] for r in cur_all if r["ts"] >= now - timedelta(hours=24))
        b_ = last24 / usd_per_pct if usd_per_pct else None
        ar = nowp + b_ * hours_left / 24 if (b_ is not None and nowp is not None) else None
        h100 = None
        if b_ and nowp is not None and nowp < 100:
            h = (100 - nowp) / b_ * 24
            if h < hours_left:
                h100 = (now + timedelta(hours=h)).strftime("%Y-%m-%d %H:%M")
        return b_, ar, h100

    # the meter really and «what if»: the same official number, less what the newer models would have saved since the
    # last reset (the estimate) or since the window began (what the window consumed)
    real = {"now": cal["now_pct"], "consumed": cal["consumed_pct"]}
    real["burn"], real["at_reset"], real["hit100"] = outlook(real["now"], "cost0")
    new = {"now": real["now"] - saved(base) if real["now"] is not None else None,
           "consumed": real["consumed"] - saved(start) if real["consumed"] is not None else None}
    new["burn"], new["at_reset"], new["hit100"] = outlook(new["now"], "cs")
    shown = new if scen else real
    now_pct, burn, at_reset, hit100, consumed = shown["now"], shown["burn"], shown["at_reset"], shown["hit100"], shown["consumed"]
    api_total = sum(r["cost"] for r in cur)
    # the subscription's share (Q1 of the plan) and, from it, real dollars for everything the page sums (2026-10-11): within one
    # window every record has the same rate, so a real dollar is `per_pct_usd / ucap` API-equivalent ones; the previous window
    # turns at its own rate (trend_weeks). The meter, burn and forecast above were worked out in API-equivalent dollars.
    segs, assumed = plan_segments(load_plan_history(conn, af), start, end, settings, account_price(settings, af))
    sub_cost = subscription_cost(segs)
    subscription = subscription_block(segs, assumed, sub_cost, consumed / kcap if consumed is not None else None, 100.0, api_total,
                                      api_total / ucap if ucap else 0)
    tw = trend_weeks(conn, real_now, live, settings, pricer, recs, snaps, end, showr, names, af=af, group=settings.get("group_of"))
    per_cap = subscription.get("per_pct_usd")
    real_money = bool(per_cap and ucap)
    pw = next((w for w in tw if w["start"] == prev_start.strftime(FMT)), None)
    if real_money:
        fac, fprev = per_cap / ucap, (pw or {}).get("real_per_api")
        to_real([r for r in recs if start <= r["ts"] < end], lambda r: fac)
        to_real([r for r in recs if prev_start <= r["ts"] < start], lambda r: fprev or fac)
        ucap = per_cap  # 1 % of the capacity, now in real dollars
        trend_real(tw)
    upp_s = ucap / kcap if ucap else None  # 1 % of the weekly limit in the page's dollars
    total_cost = sum(r["cost"] for r in cur)

    latest = in_win[-1] if in_win else None
    official = {"percent": latest["percent"] if latest else None,
                "fetched_at": fetched_local(latest).strftime(FMT) if latest else None,
                "claude_code_share_pct": latest["share"] if latest else None,
                "breakdown": latest["rows"] if latest else []}
    if latest is None and chosen is not None:
        official["stale_percent"] = chosen["percent"]
        official["stale_fetched_at"] = fetched_local(chosen).strftime(FMT)

    def tok(rs):
        t = [sum(r["v"][i] for r in rs) for i in range(5)]
        return {"input": t[0], "output": t[1], "cache_write_5m": t[2], "cache_write_1h": t[3], "cache_read": t[4], "total": sum(t)}

    prev_cost = sum(r["cost"] for r in prev)
    prev_by = collections.defaultdict(float)
    for r in prev:
        prev_by[r["proj"]] += r["cost"]

    pc = collections.defaultdict(list)
    for r in cur:
        pc[r["proj"]].append(r)
    projects = []
    for p, rs in sorted(pc.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        mc = collections.defaultdict(float)
        for r in rs:
            mc[r["model"]] += r["cost"]
        projects.append({
            "slug": p, "name": names.get(p, short(p)), "sessions": len({r["sess"] for r in rs}), "responses": len(rs),
            "tokens": tok(rs), "cost_usd": round(c, 2), "cost_share": round(c / total_cost, 4) if total_cost else 0,
            "est_pct_points": round(c / ucap, 2) if ucap else None,
            "subagent_cost_share": round(sum(r["cost"] for r in rs if r["sub"]) / c, 4) if c else 0,
            "token_share": None,
            "models_cost_usd": {k: round(v, 2) for k, v in sorted(mc.items(), key=lambda kv: -kv[1])},
            "prev_week_cost_usd": round(prev_by.get(p, 0), 2),
        })
    tt = tok(cur)["total"]
    for pr in projects:
        pr["token_share"] = round(pr["tokens"]["total"] / tt, 4) if tt else 0
    # Projects (on the central server: systems) that used something last week and nothing yet in this one.
    idle = [{"slug": p, "name": names.get(p, short(p)), "prev_week_cost_usd": round(v, 2)}
            for p, v in sorted(prev_by.items(), key=lambda kv: -kv[1]) if p not in pc and v >= 0.01]

    mdc = collections.defaultdict(list)
    for r in cur:
        mdc[r["model"]].append(r)
    models = []
    for mdl, rs in sorted(mdc.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        models.append({"model": mdl, "responses": len(rs), "tokens": tok(rs), "cost_usd": round(c, 2),
                       "cost_share": round(c / total_cost, 4) if total_cost else 0, "superseded_by": pricer.successor(mdl),
                       "provisional_price_of": pricer.provisional.get(norm_model(mdl))})

    days = []
    d = start
    while d < min(end, now):
        nd = min(d + timedelta(days=1), end)
        rs = [r for r in cur if d <= r["ts"] < nd]
        bp = collections.defaultdict(float)
        for r in rs:
            bp[names.get(r["proj"], short(r["proj"]))] += r["cost"]
        dc = sum(r["cost"] for r in rs)
        days.append({"from": d.strftime("%Y-%m-%d %H:%M"), "to": nd.strftime("%Y-%m-%d %H:%M"), "cost_usd": round(dc, 2),
                     "est_pct_points": round(dc / ucap, 2) if ucap else None,
                     "by_project_cost_usd": {k: round(v, 2) for k, v in bp.items()}})
        d = nd
    hours = [0.0] * 24
    day_hours = collections.OrderedDict()  # calendar date -> cost per local hour, for the day x hour heatmap
    d = start.replace(hour=0, minute=0, second=0, microsecond=0)
    while d < min(end, now):
        day_hours[d.strftime("%Y-%m-%d")] = [0.0] * 24
        d += timedelta(days=1)
    for r in cur:
        hours[r["ts"].hour] += r["cost"]
        k = r["ts"].strftime("%Y-%m-%d")
        if k in day_hours:
            day_hours[k][r["ts"].hour] += r["cost"]

    titles = dict((s, t) for s, t in conn.execute("SELECT session,title FROM session_titles"))
    sess = collections.defaultdict(list)
    for r in cur:
        sess[(r["proj"], r["sess"])].append(r)
    session_rows = []
    gof = settings.get("group_of")  # the central server's project of a record (a session belongs to one)
    for (p, s), rs in sorted(sess.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        session_rows.append({
            "project": names.get(p, short(p)), "session_id": s, "title": titles.get(s) or None, "group": gof(rs[0]) if gof else None,
            "first_activity": min(r["ts"] for r in rs).strftime("%Y-%m-%d %H:%M"),
            "last_activity": max(r["ts"] for r in rs).strftime("%Y-%m-%d %H:%M"), "cost_usd": round(c, 2),
            "responses": len(rs), "subagent_cost_share": round(sum(r["cost"] for r in rs if r["sub"]) / c, 4) if c else 0,
            "est_pct_points": round(c / ucap, 2) if ucap else None})

    # additive keys for the renderer (never change the values above)
    first_seen = {}
    for rank, (pslug,) in enumerate(conn.execute("SELECT project FROM responses GROUP BY project ORDER BY MIN(ts), project")):
        first_seen[pslug] = rank
    for pr in projects:
        pr["color_index"] = first_seen.get(pr["slug"], len(first_seen))
    comp = {"input": 0.0, "output": 0.0, "cache_write_5m": 0.0, "cache_write_1h": 0.0, "cache_read": 0.0}
    for r in cur:
        pm = pricer.models.get(r["model"])
        if pm is None:
            continue
        f = (pricer.fast if r["speed"] == "fast" else 1.0) * r.get("rf", 1.0)
        i_, o_, w5_, w1_, rd_ = r["v"]
        comp["input"] += i_ * pm["input"] * f / 1e6
        comp["output"] += o_ * pm["output"] * f / 1e6
        comp["cache_write_5m"] += w5_ * pm["input"] * pricer.m5 * f / 1e6
        comp["cache_write_1h"] += w1_ * pm["input"] * pricer.m1 * f / 1e6
        comp["cache_read"] += rd_ * pm["cache_read"] * f / 1e6
    local_tz = real_now.astimezone()
    elapsed_h = max((now - start).total_seconds() / 3600, 0.0)
    burn_avg = (sum(api(r) for r in cur_all) / usd_per_pct) / (elapsed_h / 24) if (usd_per_pct and elapsed_h > 0) else None
    prev_has = conn.execute("SELECT 1 FROM responses WHERE ts<? LIMIT 1", (to_utc_str(prev_start),)).fetchone() is not None

    # ---- additions of 2026-10
    for m in models:
        m["projects_cost_usd"] = {names.get(p, short(p)): round(sum(r["cost"] for r in rs if r["model"] == m["model"]), 2)
                                  for p, rs in pc.items() if any(r["model"] == m["model"] for r in rs)}
        m["projects_cost_usd"] = dict(sorted(m["projects_cost_usd"].items(), key=lambda kv: -kv[1]))
    tokens_breakdown = token_breakdown(cur, names, ucap)
    old_models = old_model_rows(cur, names, pricer, settings, ucap, total_cost)
    if subscription.get("per_pct_usd") is not None:
        for pr in projects:
            pr["real_cost_usd"] = round((pr["est_pct_points"] or 0) * subscription["per_pct_usd"], 2) if pr.get("est_pct_points") is not None else None
    validity = validity_block(cal, settings, pricer)
    win_events = [{"at": e["at"].strftime(FMT), "kind": e["kind"], "text": e["text"], "project": names.get(e["project"], short(e["project"] or ""))}
                  for e in events if start <= e["at"] < end and e["at"] <= real_now]

    data = {
        "generated_at": now.strftime(FMT) if weeks_ago == 0 else datetime.now().strftime(FMT),
        "window": {"start": start.strftime(FMT), "end": end.strftime(FMT), "source": source, "source_label": label,
                   "hours_left": round(hours_left, 1), "weeks_ago": weeks_ago, "rolled_weeks": rolled},
        "official": official,
        "calibration": {"usd_per_pct": round(usd_per_pct, 2) if usd_per_pct else None, "source": cal["source"],
                        "snapshots_used": len(valid_in), "spread": spread, "fallback_snapshot": fallback,
                        "snapshot_fetched_at": fetched_local(chosen).strftime(FMT) if chosen else None,
                        "snapshot_percent": chosen["percent"] if chosen else None},
        "estimate": {"now_pct": round(now_pct, 1) if now_pct is not None else None,
                     "burn_pct_per_day_last_24h": round(burn, 1) if burn is not None else None,
                     "at_reset_pct": round(at_reset, 1) if at_reset is not None else None, "hits_100_at": hit100},
        "totals": {"tokens": tok(cur), "cost_usd": round(total_cost, 2), "responses": len(cur), "sessions": len(sess),
                   "projects": len(projects), "api_usd": round(api_total, 2)},
        "money": money_block(real_money, segs, subscription, ucap, upp_s),
        "previous_week": {"start": prev_start.strftime(FMT), "cost_usd": round(prev_cost, 2), "tokens": tok(prev),
                          "projects": {names.get(p, short(p)): round(v, 2) for p, v in sorted(prev_by.items(), key=lambda kv: -kv[1])}},
        "projects": projects, "idle_projects": idle, "models": models, "days": days, "hours_cost_usd": [round(h, 2) for h in hours],
        "day_hour_cost_usd": [{"date": k, "hours": [round(h, 2) for h in v]} for k, v in day_hours.items()],
        "top_sessions": session_rows[:10],
        "unknown_models": dict(unknown),
        "prices": {"source": pricer.source, "provisional": dict(pricer.provisional)},
        "snapshots": [{"fetched_at": fetched_local(s).strftime(FMT), "percent": s["percent"], "claude_code_share_pct": s["share"]}
                      for s in in_win],
        "cost_by_token_type_usd": {k: round(v, 2) for k, v in comp.items()},
        "hours_info": {"index_zero_is": "local hour 00:00-00:59", "timezone": local_tz.tzname(),
                       "utc_offset_minutes": int(local_tz.utcoffset().total_seconds() // 60)},
        "window_extra": {"partial_last_day": bool(days) and datetime.strptime(days[-1]["to"], "%Y-%m-%d %H:%M") > now,
                         "elapsed_hours": round(elapsed_h, 1), "is_past_window": bool(weeks_ago),
                         "burn_pct_per_day_window_avg": round(burn_avg, 1) if burn_avg is not None else None,
                         "previous_week_end": start.strftime(FMT), "previous_week_has_data": prev_has},
        "technical": {},
        "files": [],
        "alerts": [],
        "kind": "weekly",
        "view": "full",
        "system": {"name": system_name(settings)},
        "subscription": subscription,
        "tokens_breakdown": tokens_breakdown,
        "old_models": old_models,
        "validity": validity,
        "limit_events": win_events,
        "_raw": {"cur": cur, "names": names, "session_rows": session_rows, "now_pct_exact": now_pct,
                 "burn_exact": burn, "hit100_exact": hit100, "at_reset_exact": at_reset},
    }
    data["chart_line"] = meter_line(start, min(end, now), [d["to"] for d in days], cal["resets"], cost_range, usd_per_pct)
    # the same meter on a fine grid, for the forecast chart's line and its shading against elapsed time (2026-10-10)
    _, fstep, fn = cum_grid(start, end, now)
    data["chart_fine"] = meter_line(start, min(end, now), [d["to"] for d in days], cal["resets"], cost_range, usd_per_pct,
                                    [start + timedelta(hours=fstep * (k + 1)) for k in range(fn)])
    done = [r for r in cal["resets"] if start < r["resumed_at"] <= min(end, now)]
    if done:
        # how much of the window came before the (last) mid-window reset
        at = done[-1]["resumed_at"]
        pre = [r for r in cur if r["ts"] < at]
        bp = collections.defaultdict(float)
        for r in pre:
            bp[names.get(r["proj"], short(r["proj"]))] += r["cost"]
        pc_ = sum(r["cost"] for r in pre)
        data["reset_split"] = {"at": at.strftime(FMT), "hit_at": done[-1]["hit_at"].strftime(FMT) if done[-1]["hit_at"] else None,
                               "cost_before_usd": round(pc_, 2), "share_before": round(pc_ / total_cost, 4) if total_cost else 0,
                               "responses_before": len(pre),
                               "projects_before_usd": {k: round(v, 2) for k, v in sorted(bp.items(), key=lambda kv: -kv[1])}}
    from . import efficiency
    data["efficiency"], data["_agent_runs"] = efficiency.analyze(
        conn, cur, names, titles, pricer, dict(settings, _money="real" if real_money else "api"), start, min(end, now) if weeks_ago == 0 else end, lambda r: weight(r, ucap),
        old_models=old_models, span_label=f"{start:%Y-%m-%d %H:%M} to {min(end, now):%Y-%m-%d %H:%M}")
    data["calibration"]["resets"] = resets_public(cal["resets"])
    data["calibration"]["observations"] = cal["observations"]
    data["estimate"]["window_consumed_pct"] = round(consumed, 1) if consumed is not None else None
    data["capacity"] = {"standard_pct": 100.0, "pct": 100.0 * kcap, "extra_pct": 100.0 * (kcap - 1), "standard_weeks": 1.0,
                        "weeks": float(kcap), "resets": kcap - 1, "usd_per_pct": round(ucap, 4) if ucap else None,
                        "consumed_pct": round(consumed / kcap, 1) if consumed is not None else None}
    # the «what if» view (2026-10-07): both sides in every page, so the real one can say what the newer models would have saved
    # and the «what if» one can show what was real behind it
    rnd = lambda v, d=1: round(v, d) if v is not None else None
    per_real = (subscription_block(segs, assumed, sub_cost, real["consumed"] / kcap if real["consumed"] is not None else None, 100.0, 0, 0)
                if scen else subscription).get("per_pct_usd")
    per_real = per_real / kcap if per_real is not None else None  # per weekly-limit point, the unit of the gap below
    sc = scenario_rows(cur, names, (lambda r: 1 / upp_s) if upp_s else None)
    gap = saved(start) if usd_per_pct else None
    el_days = elapsed_h / 24
    avg_real = (cost_range0(start, upto_) / usd_per_pct) / el_days if (usd_per_pct and el_days > 0) else None
    sc.update({"mode": "new" if scen else None, "kind": "window",
               "real": {k: rnd(real[k]) for k in ("now", "at_reset", "consumed", "burn")} | {"hit100": real["hit100"]},
               "new": {k: rnd(new[k]) for k in ("now", "at_reset", "consumed", "burn")} | {"hit100": new["hit100"]},
               "gap_pct_points": rnd(gap, 2), "gap_days_work": rnd(gap / avg_real, 2) if gap is not None and avg_real else None,
               "gap_days_limit": rnd(gap * 7 / 100, 2) if gap is not None else None, "burn_avg_real": rnd(avg_real),
               "per_pct_usd": per_real, "gap_usd_subscription": rnd(gap * per_real, 2) if gap is not None and per_real is not None else None,
               "limit": scenario_limit(cur_all, events, start, end, now, usd_per_pct, cost_range0, new["burn"], hours_left,
                                       real["hit100"], new["hit100"])})
    data["scenario"] = sc
    if scen:
        data["chart_line_real"] = meter_line(start, min(end, now), [d["to"] for d in days], cal["resets"], cost_range0, usd_per_pct)
    data["hidden"] = hidden_block(cur_all, showr, names, (lambda r: 1 / ucap) if ucap else None)
    data["only_projects"] = settings.get("only_projects")
    data["trend_weeks"] = tw
    # the previous window in % of its own capacity, at its own rate (until 2026-10-09 it was weighted at this window's rate);
    # in real dollars, 1 % of its capacity is what it cost (trend_weeks' real_per_pct), or this window's when it has none
    uprev = (pw or {}).get("real_per_pct" if real_money else "usd_per_capacity_pct") or ucap
    pv = lambda c: round(c / uprev, 2) if uprev else None
    data["previous_week"].update({"pct_points": pv(prev_cost), "usd_per_pct": round(uprev, 4) if uprev else None,
                                  "capacity_weeks": pw["capacity_weeks"] if pw else 1, "resets": pw["resets"] if pw else 0,
                                  "own_rate": bool(pw and pw.get("usd_per_capacity_pct"))})
    for pr in projects:
        pr["prev_pct_points"] = pv(pr["prev_week_cost_usd"])
    for pr in idle:
        pr["prev_pct_points"] = pv(pr["prev_week_cost_usd"])
    data["compare"] = compare_data(cur, start, end, now, names, lambda r: weight(r, ucap), prev, prev_start, start,
                                   (lambda r: 1 / uprev) if uprev else None)
    data["pace"] = pace_line(data["compare"])
    data["model_path"] = funds_path(cur, start, end, now, lambda r: r["model"], lambda r: weight(r, ucap))
    # the two windows before this one, each in % of its own capacity at its own rate, for the comparison lines (2026-10-24)
    data["earlier"] = []
    for k_ in (1, 2):
        a_ = start - timedelta(days=7 * k_)
        w_ = next((w for w in data["trend_weeks"] if w["start"] == a_.strftime(FMT)), None) or {}
        u_, ul_ = w_.get("usd_per_capacity_pct"), w_.get("usd_per_pct")
        data["earlier"].append(earlier_span(
            k_, [r for r in recs[bisect.bisect_left(tss, a_):bisect.bisect_left(tss, a_ + timedelta(days=7))] if showr(r)], a_, a_ + timedelta(days=7), names,
            (lambda r, u=u_: api(r) / u) if u_ else (lambda r: None), [(timedelta(days=i), timedelta(days=i + 1)) for i in range(7)],
            settings.get("group_of"), (lambda r, u=ul_: api(r) / u) if ul_ else None))
    data["project_colors"] = project_colors(conn, names)
    data["account"] = account_block(conn, af, settings)
    if settings.get("group_of"):
        prev_vis = [r for r in recs if prev_start <= r["ts"] < start and showr(r)]
        data["funds"] = funds_block(vis, prev_vis, settings, names,
                                    lambda r: weight(r, ucap if r["ts"] >= start else uprev), data["trend_weeks"])
        data["funds"]["path"] = funds_path(vis, start, end, now, settings["group_of"], lambda r: weight(r, ucap))
        pw = next((w for w in data["trend_weeks"] if w["start"] == prev_start.strftime(FMT)), None)
        if pw and data["funds"]["unit"] == "pct":  # the previous window in its own window's % points, not this one's rate
            for g in data["funds"]["groups"]:
                x = (pw.get("by_group") or {}).get(g["key"]) or {}
                g["prev_pct_points"] = x.get("pct_points") if x else 0
    return data


def money_block(real, segs, sub, per_cap, per_limit):
    """What the page's dollars are (2026-10-11): `real`, the subscription's share (to_real), or `api`, API-equivalent value,
    when the page has no price (`missing`: "price") or no rate to weigh the records by (`missing`: "rate")."""
    priced = bool(segs) and all(s_.get("monthly_usd") is not None for s_ in segs)
    return {"mode": "real" if real else "api", "missing": None if real else ("price" if not priced else "rate"),
            "per_capacity_pct": round(per_cap, 6) if real and per_cap else None,
            "per_limit_pct": round(per_limit, 6) if real and per_limit else None,
            "period_cost_usd": sub.get("period_cost_usd")}


def shown_rows(settings, recs, af):
    """(settings, shown): which loaded records a page shows: not those of a hidden project (hidden_projects), and with
    `settings["keep_row"]` only those it keeps (the viewers' «پروژه‌ها» picker, 2026-10-10: one or more chosen projects; set
    with `only_projects`, their names, for the page's note). The efficiency analysis reads tool calls, compactions and API
    errors by session, so with one account chosen or rows kept `_sessions` gets the sessions shown (a session belongs to one
    project). The limit, the rate and the forecast never use this: they are the account's."""
    hide = hidden_projects(settings)
    keep = settings.get("keep_row")
    if af.sel or keep:
        settings = dict(settings, _sessions={r["sess"] for r in recs if keep is None or keep(r)})
    if keep:
        return settings, lambda r: r["proj"] not in hide and keep(r)
    return settings, lambda r: r["proj"] not in hide


def funds_block(rows, prev_rows, settings, names, wfun, weeks):
    """Usage by group: `settings["group_of"]`, set by the central server, says which group a record belongs to; since
    2026-10-08 a group is a project, by the name given on the server's page /projects or its alias (the tab «پروژه‌ها»; until
    then a funding source). Optional: `group_names` names and orders the groups, `sub_of` splits each into named parts. In % of the weekly limit when every record has a rate (each its own window's on a period page), else
    API-equivalent dollars; shares are of API-equivalent dollars, as everywhere else."""
    g_of, sub_of = settings["group_of"], settings.get("sub_of") or (lambda r: None)
    order = list(settings.get("group_names") or {})
    have_w = all(wfun(r) is not None for r in rows + prev_rows)

    def agg(rs):
        out = {}
        for r in rs:
            g = g_of(r)
            b = out.setdefault(g, {"cost": 0.0, "pct": 0.0, "n": 0, "sess": set(), "sys": collections.defaultdict(float),
                                   "sub": collections.defaultdict(lambda: [0.0, 0.0, set()]), "last": None})
            p = r["cost"] * wfun(r) if have_w else 0.0
            b["cost"] += r["cost"]
            b["pct"] += p
            b["n"] += 1
            b["sess"].add(r["sess"])
            b["sys"][names.get(r["proj"], short(r["proj"]))] += p if have_w else r["cost"]
            s = sub_of(r)
            if s:
                x = b["sub"][s]
                x[0] += p if have_w else r["cost"]
                x[1] += r["cost"]
                x[2].add(names.get(r["proj"], short(r["proj"])))
            b["last"] = r["ts"] if b["last"] is None or r["ts"] > b["last"] else b["last"]
        return out
    cur, prev = agg(rows), agg(prev_rows)
    tot = sum(b["cost"] for b in cur.values())
    ptot = sum(b["cost"] for b in prev.values())
    keys = order + sorted(k for k in set(cur) | set(prev) if k not in order)
    groups = []
    for k in keys:
        b, pb = cur.get(k), prev.get(k)
        if not b and not pb:
            continue
        b = b or {"cost": 0.0, "pct": 0.0, "n": 0, "sess": set(), "sys": {}, "sub": {}, "last": None}
        groups.append({"key": k, "name": (settings.get("group_names") or {}).get(k, k), "slot": keys.index(k),
                       "cost_usd": round(b["cost"], 2), "pct_points": round(b["pct"], 3) if have_w else None,
                       "share": round(b["cost"] / tot, 4) if tot else 0, "responses": b["n"], "sessions": len(b["sess"]),
                       "last": b["last"].strftime(FMT) if b["last"] else None,
                       "prev_cost_usd": round(pb["cost"], 2) if pb else 0, "prev_pct_points": round(pb["pct"], 3) if pb and have_w else (0 if have_w else None),
                       "prev_share": round(pb["cost"] / ptot, 4) if pb and ptot else 0,
                       "by_system": {n: round(v, 3) for n, v in sorted((b["sys"] or (pb or {}).get("sys") or {}).items(), key=lambda kv: -kv[1])},
                       "by_project": [{"name": n, "value": round(x[0], 3), "cost_usd": round(x[1], 2), "systems": sorted(x[2])}
                                      for n, x in sorted(b["sub"].items(), key=lambda kv: -kv[1][0])]})
    return {"unit": "pct" if have_w else "usd", "groups": groups, "total_cost_usd": round(tot, 2),
            "total_pct_points": round(sum(g["pct_points"] or 0 for g in groups), 3) if have_w else None,
            "weeks": [{"start": w["start"], "end": w["end"], "partial": w["partial"], "calibration": w["calibration"],
                       "pct_points": w["pct_points"], "cost_usd": w["cost_usd"], "by_group": w.get("by_group") or {}} for w in weeks or []]}


def hidden_projects(settings):
    """Projects (ledger slugs) left out of what a report shows, though not out of the limit: the central server sets this
    for the projects a system marked as unrelated (central_exclude_projects); a system's own report sets nothing."""
    return set(settings.get("hide_projects") or ())


def hidden_block(rows, show, names, wfun):
    """What the report left out (hidden_projects, and what `keep_row` did not keep), so the page can say so: None when
    nothing in the span was left out."""
    hs = [r for r in rows if not show(r)]
    if not hs:
        return None
    by = collections.defaultdict(list)
    for r in hs:
        by[r["proj"]].append(r)
    have_w = wfun is not None and all(wfun(r) is not None for r in hs)

    def part(rs):
        c = sum(r["cost"] for r in rs)
        return {"cost_usd": round(c, 2), "pct_points": round(sum(r["cost"] * wfun(r) for r in rs), 2) if have_w else None,
                "responses": len(rs)}

    total = sum(r["cost"] for r in rows)
    out = part(hs)
    out["share_of_cost"] = round(out["cost_usd"] / total, 4) if total else 0
    out["projects"] = [dict(part(rs), name=names.get(p, short(p))) for p, rs in sorted(by.items(), key=lambda kv: -sum(r["cost"] for r in kv[1]))]
    return out


def meter_line(start, upto, day_ends, resets, cost_range, upp, extra=()):
    """The weekly meter as this system's records see it: % at each day boundary (and at each moment of `extra`), back to 0
    where the meter was reset."""
    if not upp:
        return None
    rs = [r["resumed_at"] for r in resets if start < r["resumed_at"] <= upto]
    pts = sorted({min(datetime.strptime(t, "%Y-%m-%d %H:%M"), upto) for t in day_ends} | set(rs) | {upto}
                 | {t for t in extra if start < t < upto})
    out = [[start.strftime(FMT), 0.0]]
    for t in pts:
        base = max([start] + [r for r in rs if r <= t])
        if t in rs:
            prev = max([start] + [r for r in rs if r < t])
            out.append([(t - timedelta(seconds=1)).strftime(FMT), round(cost_range(prev, t) / upp, 2)])
            out.append([t.strftime(FMT), 0.0])
            continue
        out.append([t.strftime(FMT), round(cost_range(base, t + timedelta(microseconds=1)) / upp, 2)])
    return out


def system_name(settings):
    import platform
    return (settings.get("system_name") or "").strip() or platform.node() or "this-system"


def weight(r, upp):
    """% of the limit per API-equivalent dollar for one record: its own window's rate in a monthly report, else the report's."""
    if "w" in r:
        return r["w"]
    return 1 / upp if upp else None


def token_breakdown(cur, names, upp):
    """Raw tokens next to their weight (API-equivalent cost and % of the limit), overall, per project and per model."""
    n = len(cur)
    vs, tcs = [r["v"] for r in cur], [r["tc"] for r in cur]
    toks = [sum(c) for c in zip(*vs)] or [0] * 5
    costs = [sum(c) for c in zip(*tcs)] or [0] * 5
    tt, ct = sum(toks), sum(costs)
    ws = [weight(r, upp) for r in cur]
    pts = [sum(tc[i] * w for tc, w in zip(tcs, ws)) for i in range(5)] if all(w is not None for w in ws) else [None] * 5
    by_type = [{"type": TOKEN_TYPES[i], "tokens": toks[i], "token_share": round(toks[i] / tt, 4) if tt else 0,
                "cost_usd": round(costs[i], 2), "cost_share": round(costs[i] / ct, 4) if ct else 0,
                "pct_points": round(pts[i], 2) if pts[i] is not None and cur else None} for i in range(5)]

    def split(key):
        out, tk = {}, {}
        for r, tc, v in zip(cur, tcs, vs):
            k = key(r)
            o = out.get(k)
            if o is None:
                o, t = out[k], tk[k] = [0.0] * 5, [0] * 5
            else:
                t = tk[k]
            for i in range(5):
                o[i] += tc[i]
                t[i] += v[i]
        return {k: {"cost_usd": {TOKEN_TYPES[i]: round(v[i], 2) for i in range(5)},
                    "tokens": {TOKEN_TYPES[i]: tk[k][i] for i in range(5)}}
                for k, v in sorted(out.items(), key=lambda kv: -sum(kv[1]))}

    ctx = sum(r["v"][0] + r["v"][2] + r["v"][3] + r["v"][4] for r in cur)
    wc = sum(r["tc"][2] + r["tc"][3] for r in cur)
    wsub = sum(r["tc"][2] + r["tc"][3] for r in cur if r["sub"])
    return {"by_type": by_type, "by_project": split(lambda r: names.get(r["proj"], short(r["proj"]))),
            "by_model": split(lambda r: r["model"]), "responses": n,
            "avg_context_tokens": round(ctx / n) if n else 0,
            "avg_output_tokens": round(toks[1] / n) if n else 0,
            "subagent_share_of_cache_write_cost": round(wsub / wc, 4) if wc else 0,
            "subagent_share_of_cost": round(sum(r["cost"] for r in cur if r["sub"]) / ct, 4) if ct else 0}


def ignored_old(settings, project, model):
    for x in settings.get("old_model_ignore") or []:
        s = str(x)
        if s in (project, f"{project}/{model}", dashed(project), f"{dashed(project)}/{model}"):
            return True
    return False


def old_model_rows(cur, names, pricer, settings, upp, total_cost):
    """Each (project, model) with responses sent while a newer model of the same family was already out: their cost, and
    that cost repriced on the newest such model."""
    acc = {}
    for r in cur:
        nxt = pricer.successor(r["model"], r["ts"])  # only what was already out when the response was sent
        if not nxt:
            continue
        k = (names.get(r["proj"], short(r["proj"])), r["model"])
        a = acc.setdefault(k, {"responses": 0, "cost": 0.0, "re": 0.0, "succ": nxt})
        if (model_version(nxt)[1] or (0, 0)) > (model_version(a["succ"])[1] or (0, 0)):
            a["succ"] = nxt
        re_ = pricer.cost(nxt, *r["v"], r["speed"])[0] * r.get("rf", 1.0)  # in the page's dollars (to_real)
        w = weight(r, upp)
        a["responses"] += 1
        a["cost"] += r["cost"]
        a["re"] += re_
        a["pts"] = None if (w is None or a.get("pts", 0) is None) else a.get("pts", 0) + (r["cost"] - re_) * w
    rows = []
    for (p, m), a in sorted(acc.items(), key=lambda kv: -(kv[1]["cost"] - kv[1]["re"])):
        sav = a["cost"] - a["re"]
        rows.append({"project": p, "model": m, "successor": a["succ"], "responses": a["responses"], "cost_usd": round(a["cost"], 2),
                     "repriced_usd": round(a["re"], 2), "saving_usd": round(sav, 2),
                     "saving_pct_points": round(a["pts"], 2) if a.get("pts") is not None else None,
                     "saving_share_of_total": round(sav / total_cost, 4) if total_cost else 0,
                     "ignored": ignored_old(settings, p, m)})
    return rows


def capacity_block(std, real, capw, a0, b0):
    """What 100 % means on a page (2026-10-09): the span's capacity in % of one weekly limit, standard (days ÷ 7) and real
    (a week more for each free reset used in a window it overlaps, by the part it overlaps), and the windows that added to it."""
    rw = [{"start": a.strftime(FMT), "end": b.strftime(FMT), "resets": k_ - 1,
           "extra_pct": round(max(0.0, (min(b, b0) - max(a, a0)).total_seconds()) / 86400 / 7 * 100 * (k_ - 1), 2)}
          for (a, b), k_ in sorted(capw.items()) if k_ > 1 and min(b, b0) > max(a, a0)]
    return {"standard_pct": round(std, 2), "pct": round(real, 2), "extra_pct": round(real - std, 2),
            "standard_weeks": round(std / 100, 2), "weeks": round(real / 100, 2), "resets": sum(w["resets"] for w in rw), "reset_windows": rw}


def subscription_block(segs, assumed, cost, consumed, capacity, api_value, attributed_pct):
    """Real cost (Q1 of the plan, 2026-10-05): 1 % of the period's capacity costs 1/capacity of what the subscription costs for
    the period; when more than the capacity was used (a reset in the window), the cost is shared by the use instead."""
    b = {"plans": clean_segs(segs), "plan_assumed_before_first_seen": assumed,
         "period_cost_usd": round(cost, 2) if cost is not None else None, "capacity_pct": capacity,
         "used_pct": round(consumed, 1) if consumed is not None else None, "api_value_usd": round(api_value, 2),
         "value_multiple": round(api_value / cost, 1) if cost else None, "per_pct_usd": None,
         "unused_pct": None, "unused_usd": None, "outside_records_usd": None}
    if cost is None or consumed is None:
        return b
    per = cost / max(capacity, consumed)
    b["per_pct_usd"] = round(per, 4)
    b["unused_pct"] = round(max(capacity - consumed, 0), 1)
    b["unused_usd"] = round(max(capacity - consumed, 0) * per, 2)
    b["outside_records_usd"] = round(max(cost - b["unused_usd"] - attributed_pct * per, 0), 2)
    return b


def outside_rise(bt):
    """How much of the official number's rise across the window's back-tested pairs this ledger's records explain, and how
    much came from usage it does not hold (another system on the account, a chat on claude.ai, Cowork), 2026-10-26: the
    owner saw the number rise by more than ten points while this system had spent almost nothing. Summed over the pairs, the
    rounding of each official number cancels out but for the first and the last. The rate of each pair is this ledger's
    own, which other systems' usage before it already lowers, so the part from elsewhere is if anything understated."""
    rows = [r for r in bt if "error_pts" in r]
    if not rows:
        return None
    rise = sum(r["actual"] - r["start_percent"] for r in rows)
    mine = sum(r["predicted"] - r["start_percent"] for r in rows)
    big = max(rows, key=lambda r: r["actual"] - r["predicted"])
    return {"from": rows[0]["from"], "to": rows[-1]["to"], "start_percent": rows[0]["start_percent"], "end_percent": rows[-1]["actual"],
            "rise_pts": round(rise, 1), "explained_pts": round(mine, 1),
            "other_pts": round(rise - mine, 1),
            "largest": {"from": big["from"], "to": big["to"], "start_percent": big["start_percent"], "actual": big["actual"],
                        "explained_pts": round(big["predicted"] - big["start_percent"], 1),
                        "other_pts": round(big["actual"] - big["predicted"], 1)}}


def central_url():
    """The central report this system sends to (data/central.json, made by central_sync.py --setup), or None."""
    try:
        with open(os.path.join(ROOT, "data", "central.json"), encoding="utf-8") as f:
            return (json.load(f).get("url") or "").rstrip("/") or None
    except Exception:
        return None


def validity_block(cal, settings, pricer):
    bt = [r for r in cal["backtest"] if "error_pts" in r]
    return {"systems_included": [system_name(settings)],
            "backtest": cal["backtest"],
            "backtest_mean_abs_error_pts": round(sum(abs(r["error_pts"]) for r in bt) / len(bt), 2) if bt else None,
            "outside": outside_rise(cal["backtest"]), "central_url": central_url(),
            "observations": cal["observations"], "resets": resets_public(cal["resets"]),
            "prices_source": pricer.source}


# ---------------------------------------------------------------- monthly report (billing period, Q3 of the plan)
def add_months(d, k):
    y, m = divmod(d.month - 1 + k, 12)
    y += d.year
    m += 1
    last = [31, 29 if (y % 4 == 0 and (y % 100 or y % 400 == 0)) else 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31][m - 1]
    return d.replace(year=y, month=m, day=min(d.day, last))


def billing_period(hist, now, months_ago, renews=None):
    """[start, end) of the billing month containing `now` (minus months_ago), anchored on the renewal date the owner gave
    (`renews`, 2026-10-11: Claude's billing page gave a renewal day a week after the day the subscription was made, so its
    start date is not always the billing day), else on the subscription's start date. A renewal given without a time takes the
    subscription's time of day."""
    sub = next((h["sub_created"] for h in reversed(hist) if h.get("sub_created")), None)
    if renews:
        if " " in renews.strip():
            a = datetime.strptime(renews.strip(), "%Y-%m-%d %H:%M")
        else:
            d = datetime.strptime(renews.strip(), "%Y-%m-%d")
            t = local(sub) if sub else d
            a = d.replace(hour=t.hour, minute=t.minute, second=t.second, microsecond=0)
        src = "renewal"
    elif sub:
        a, src = local(sub), "subscription"
    else:
        a, src = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0), "calendar"
    k = (now.year - a.year) * 12 + (now.month - a.month)
    if add_months(a, k) > now:
        k -= 1
    k -= months_ago
    return add_months(a, k), add_months(a, k + 1), src


def build_monthly(conn, now, months_ago, live, settings, pricer):
    af = account_scope(conn, settings, now)
    hist = load_plan_history(conn, af)  # each account's billing month starts on its own date
    renews = account_renewal(settings, af)
    ps, pe, anchor_src = billing_period(hist, now, months_ago, renews)
    pps, _, _ = billing_period(hist, now, months_ago + 1, renews)
    qqs, _, _ = billing_period(hist, now, months_ago + 2, renews)
    return build_period(conn, ps, pe, now, live, settings, pricer, "billing", prev=(pps, ps),
                        extra={"anchor": anchor_src, "months_ago": months_ago}, prev2=(qqs, pps))


def billing_months(conn, now, live, settings, pricer, key_of=None):
    """Every billing month of the page's account, newest first, from the one holding its first response to the current one,
    with each group's % of the month's capacity (`key_of(project)`, default the project; each response at the rate of its
    own Claude window, as build_period weighs it) and API dollars. Made on 2026-12-06 for the central report's /costs, where
    the owner splits each month's amount among the systems by their share of that month's usage. Nothing is hidden: rows a
    page would leave out (`hide_projects`) count here, since the capacity they used was paid for too. When a window of a
    month has no rate at all, that month's `pts` are None and its shares fall back to API dollars (`approx`)."""
    pricer.learn(conn)
    af = account_scope(conn, settings, now)
    if af.sel:
        live = live_for(conn, live, af)
    key_of = key_of or (lambda p: p)
    hist = load_plan_history(conn, af)
    renews = account_renewal(settings, af)
    price = account_price(settings, af)
    first = None
    for (t, acct) in conn.execute("SELECT MIN(ts), account FROM responses GROUP BY account"):
        if t and af.ok(acct):
            t = local(t)
            first = t if first is None or t < first else first
    if first is None:
        return {"account": af.id, "months": []}
    spans, k = [], 0
    while True:
        a, b, src = billing_period(hist, now, k, renews)
        spans.append((a, b, src))
        if a <= first or k > 120:
            break
        k += 1
    lo_need = spans[-1][0]
    ws0, _, _, _, _ = compute_window(now, 0, live, settings)
    k = math.floor((lo_need - ws0) / timedelta(days=7))
    windows = []
    while ws0 + timedelta(days=7 * k) < max(spans[0][1], now):
        windows.append((ws0 + timedelta(days=7 * k), ws0 + timedelta(days=7 * (k + 1))))
        k += 1
    snaps = [s for s in load_snapshots(conn, af) if fetched_local(s) <= now]
    lo = min(x for x in (lo_need, windows[0][0], borrowed_from(snaps)) if x is not None)
    recs = []
    for _, t, proj, sess, sub, _, speed, v, _, src, eff, th, skill, acct, ok, wi in load_rows(
            conn, pricer, False, to_utc_str(lo - timedelta(hours=1))):
        if t < lo or t > now or not af.ok(acct):
            continue
        recs.append(Rec.of(t, proj, sess, acct, v, ok, wi, sub, speed, src, eff, th, skill, full=False))
    recs.sort(key=lambda r: r["ts"])
    tss = [r["ts"] for r in recs]
    cum = [0.0]
    for r in recs:
        cum.append(cum[-1] + r["cost0"])

    def cost_range(a, b):
        return cum[bisect.bisect_left(tss, b)] - cum[bisect.bisect_left(tss, a)]

    events = load_limit_events(conn, lo, now + timedelta(days=1), af)
    capw = {}
    for a, b in windows:
        if b <= lo_need:
            continue
        cal = calibrate(a, b, now, snaps, events, recs, cost_range)
        u = cal["usd_per_pct"]
        capw[(a, b)] = 1 + len([x for x in cal["resets"] if x["resumed_at"] <= now])
        for r in recs[bisect.bisect_left(tss, a):bisect.bisect_left(tss, b)]:
            r["w"] = 1 / u if u else None  # % points of one weekly limit per API dollar
    months = []
    for a, b, src in spans:
        if a > now:
            continue
        std = (b - a).total_seconds() / 86400 / 7 * 100
        cap = max(std, sum(max(0.0, (min(y, b) - max(x, a)).total_seconds()) / 86400 / 7 * 100 * n for (x, y), n in capw.items()))
        rs_ = recs[bisect.bisect_left(tss, a):bisect.bisect_left(tss, b)]
        have_w = all(r.get("w") is not None for r in rs_)
        by = {}
        for r in rs_:
            e = by.setdefault(key_of(r["proj"]), {"pts": 0.0, "api_usd": 0.0, "responses": 0, "sessions": set()})
            e["api_usd"] += r["cost"]
            e["pts"] += r["cost"] * r["w"] * 100 / cap if have_w else 0.0
            e["responses"] += 1
            e["sessions"].add((r["proj"], r["sess"]))
        tot_pts = sum(e["pts"] for e in by.values())
        tot_api = sum(e["api_usd"] for e in by.values())
        rows = []
        for g, e in sorted(by.items(), key=lambda kv: -(kv[1]["pts"] if have_w else kv[1]["api_usd"])):
            base = (e["pts"] / tot_pts if tot_pts else 0.0) if have_w else (e["api_usd"] / tot_api if tot_api else 0.0)
            rows.append({"key": g, "pct_points": round(e["pts"], 3) if have_w else None, "share": base,
                         "api_usd": round(e["api_usd"], 2), "responses": e["responses"], "sessions": len(e["sessions"])})
        days = (b - a).total_seconds() / 86400
        months.append({"start": a.strftime(FMT), "end": b.strftime(FMT), "anchor": src, "partial": now < b,
                       "days": round(days, 2), "days_elapsed": round(max(0.0, (min(b, now) - a).total_seconds()) / 86400, 2),
                       "capacity_pct": round(cap, 2), "capacity_weeks": round(cap / 100, 3),
                       "pct_points": round(tot_pts, 3) if have_w else None, "api_usd": round(tot_api, 2), "approx": not have_w,
                       "plan_usd": subscription_cost(plan_segments(hist, a, b, settings, price)[0], days),
                       "rows": rows})
    return {"account": af.id, "months": months}


def period_bounds(ptype, now, offset=0, hist=None):
    """[start, end) and the previous period of the same kind for the period types the viewer offers (not the Claude window).
    `day` (2026-10-10, the owner's request): one calendar day from 00:00 to 24:00 local time, `offset` days back."""
    from . import jalali
    if ptype == "day":
        a = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=offset)
        return a, a + timedelta(days=1), (a - timedelta(days=1), a)
    if ptype == "billing":
        a, b, _ = billing_period(hist or [], now, offset)
        pa, _, _ = billing_period(hist or [], now, offset + 1)
        return a, b, (pa, a)
    if ptype == "shamsi_week":
        a, b = jalali.shamsi_week(now, offset)
        return a, b, (a - timedelta(days=7), a)
    if ptype == "shamsi_month":
        a, b = jalali.shamsi_month(now, offset)
        pa, _ = jalali.shamsi_month(now, offset + 1)
        return a, b, (pa, a)
    raise ValueError(ptype)


def custom_bounds(from_j, to_j):
    """Whole Jalali days, both ends included; the previous period is the same number of days just before."""
    from . import jalali
    a = jalali.jdate(*jalali.parse_jdate(from_j))
    b = jalali.jdate(*jalali.parse_jdate(to_j)) + timedelta(days=1)
    if b <= a:
        a, b = b - timedelta(days=1), a + timedelta(days=1)
    if (b - a).days > 400:
        raise ValueError("custom range longer than 400 days")
    return a, b, (a - (b - a), a)


def build_period(conn, ps, pe, now, live, settings, pricer, ptype, prev=None, extra=None, prev2=None):
    """Usage over any [ps, pe): a billing month, a Jalali week or month, or a custom range. Each response is turned into weekly
    limits with the rate of its own Claude window, so periods that cut across windows add up correctly, and then into % of
    the period's capacity (capacity_of; since 2026-10-09, before that every % was of one weekly limit). `prev2`, the period
    before `prev`, is read only for the comparison lines (`earlier`)."""
    pricer.learn(conn)
    scen = settings.get("scenario") == "new"
    af = account_scope(conn, settings, now)
    if af.sel:
        live = live_for(conn, live, af)
        settings = dict(settings, _sessions=None)
    hist = load_plan_history(conn, af)
    upto = min(pe, now)
    names = project_names(conn)
    pps, ppe = prev if prev else (ps, ps)
    qqs, qqe = prev2 if prev and prev2 else (pps, pps)
    lo_need = min(ps, pps, qqs)
    ws0, _, _, _, _ = compute_window(now, 0, live, settings)
    k = math.floor((lo_need - ws0) / timedelta(days=7))
    windows = []
    while ws0 + timedelta(days=7 * k) < pe:
        windows.append((ws0 + timedelta(days=7 * k), ws0 + timedelta(days=7 * (k + 1))))
        k += 1
    snaps = [s for s in load_snapshots(conn, af) if fetched_local(s) <= now]
    # the windows the period and the previous one touch, and the window a window without an official number borrows its rate
    # from (until 2026-10-22: every window since the first official number, see build_data)
    lo = min(x for x in (lo_need, windows[0][0], borrowed_from(snaps)) if x is not None)
    recs = []
    for _, t, proj, sess, sub, _, speed, v, _, src, eff, th, skill, acct, ok, wi in load_rows(
            conn, pricer, scen, to_utc_str(lo - timedelta(hours=1))):
        if t < lo or t > now or not af.ok(acct):
            continue
        recs.append(Rec.of(t, proj, sess, acct, v, ok, wi, sub, speed, src, eff, th, skill))
    recs.sort(key=lambda r: r["ts"])
    settings, showr = shown_rows(settings, recs, af)
    tss = [r["ts"] for r in recs]
    cum = [0.0]
    for r in recs:
        cum.append(cum[-1] + r["cost0"])  # the real cost calibrates each window, in the «what if» view too

    def cost_range(a, b):
        return cum[bisect.bisect_left(tss, b)] - cum[bisect.bisect_left(tss, a)]

    events = load_limit_events(conn, lo, max(pe, now) + timedelta(days=1), af)
    cur_all = [r for r in recs if ps <= r["ts"] < upto]
    cur = [r for r in cur_all if showr(r)]
    cts = [r["ts"] for r in cur]  # sorted: a window's or a day's records by bisection, not a pass over the period each (2026-10-22)

    def in_cur(a, b):
        return cur[bisect.bisect_left(cts, a):bisect.bisect_left(cts, b)]

    before = [r for r in recs if pps <= r["ts"] < min(ppe, now) and showr(r)]
    weeks = []
    capw = {}  # window -> its capacity in weekly limits: 1, plus 1 for each free reset used in it by now (2026-10-09)
    for a, b in windows:
        if b <= lo_need:
            continue
        cal = calibrate(a, b, now, snaps, events, recs, cost_range)
        u = cal["usd_per_pct"]
        nres = len([x for x in cal["resets"] if x["resumed_at"] <= now])
        capw[(a, b)] = 1 + nres
        src = None if not u else {"official": "measured"}.get(cal["source"], cal["source"])
        for r in recs[bisect.bisect_left(tss, a):bisect.bisect_left(tss, b)]:
            if pps <= r["ts"] < ppe or ps <= r["ts"] < pe or qqs <= r["ts"] < qqe:
                r["w"] = 1 / u if u else None  # weekly limits for now; turned into % of the period's capacity below
        if b <= ps:
            continue  # a window of the previous period only: its rate was needed, its row is not shown
        c = sum(r["cost"] for r in in_cur(a, b))
        weeks.append({"start": a.strftime(FMT), "end": b.strftime(FMT), "overlap_from": max(a, ps).strftime(FMT),
                      "overlap_to": min(b, pe).strftime(FMT), "cost_usd": round(c, 2),
                      "pct_points": round(c / u / (1 + nres), 2) if u else None, "limit_pct_points": round(c / u, 2) if u else None,
                      "usd_per_pct": round(u, 2) if u else None, "capacity_weeks": 1 + nres,
                      "calibration": src, "resets": nres,
                      "official_last": cal["chosen"]["percent"] if cal["chosen"] and not cal["fallback"] else None})

    def capacity_of(a0, b0):
        """(standard, real) capacity of [a0, b0) in % of one weekly limit: its days ÷ 7, and the same with each window's part
        counted once more for every free reset used in that window (the owner's choice, 2026-10-09)."""
        std = (b0 - a0).total_seconds() / 86400 / 7 * 100
        real = sum(max(0.0, (min(b, b0) - max(a, a0)).total_seconds()) / 86400 / 7 * 100 * k_ for (a, b), k_ in capw.items())
        return std, max(real, std)

    cap_std, cap = capacity_of(ps, pe)
    pcap_std, pcap = capacity_of(pps, ppe) if prev else (0.0, 0.0)
    qcap = capacity_of(qqs, qqe)[1] if qqe > qqs else 0.0
    limit_pts = sum(r["cost"] * r["w"] for r in cur) if all(r.get("w") is not None for r in cur) else None
    for r in recs:  # every percentage of the page is of the period's capacity (the owner's choice, 2026-10-09)
        if r.get("w") is None:
            continue
        if ps <= r["ts"] < pe:
            r["w"] *= 100 / cap
        elif pcap and pps <= r["ts"] < ppe:
            r["w"] *= 100 / pcap
        elif qcap and qqs <= r["ts"] < qqe:
            r["w"] *= 100 / qcap
    have_w = all(r.get("w") is not None for r in cur)

    def pts(rs):
        return sum(r["cost"] * r["w"] for r in rs) if have_w else None

    have_wb = all(r.get("w") is not None for r in before)

    def pts_b(rs):
        return sum(r["cost"] * r["w"] for r in rs) if have_wb else None

    # the subscription's share and real dollars (2026-10-11): 1 % of the period's capacity costs its share of the subscription
    # ÷ 100, so a record's real dollars are its % of the capacity times that; the previous period at its own price
    api_total = sum(r["cost"] for r in cur)
    pts0 = pts(cur)
    price = account_price(settings, af)
    segs, assumed = plan_segments(hist, ps, pe, settings, price)
    period_days = (pe - ps).total_seconds() / 86400
    sub_cost = subscription_cost(segs, period_days if ptype == "billing" else None)
    sub = subscription_block(segs, assumed, sub_cost, pts0, 100.0, api_total, pts0 or 0)
    per = sub.get("per_pct_usd")
    real_money = bool(per) and have_w
    if real_money:
        pper = per
        if prev:
            pc_ = subscription_cost(plan_segments(hist, pps, ppe, settings, price)[0],
                                    (ppe - pps).total_seconds() / 86400 if ptype == "billing" else None)
            pp0 = pts_b(before)
            pper = pc_ / max(100.0, pp0) if (pc_ is not None and pp0 is not None) else per
        # this period's records at its price, the previous one's at its own (one to_real per period, not one per record)
        for k_, inside in ((per, lambda t: ps <= t < pe), (pper, lambda t: not ps <= t < pe and pps <= t < ppe)):
            if not k_:
                continue
            rs_ = [r for r in recs if r.get("w") is not None and "rf" not in r and inside(r["ts"])]
            to_real(rs_, lambda r_: r_["w"] * k_)
            for r in rs_:
                r["w"] = 1 / k_
        for wk in weeks:  # «هفته‌های این بازه»: each window's part of the period, now in real dollars
            a_, b_ = datetime.strptime(wk["start"], FMT), datetime.strptime(wk["end"], FMT)
            wk["cost_usd"] = round(sum(r["cost"] for r in in_cur(a_, b_)), 2)

    total_cost = sum(r["cost"] for r in cur)
    total_pts = pts(cur)
    prev_by = collections.defaultdict(list)
    for r in before:
        prev_by[r["proj"]].append(r)
    pc = collections.defaultdict(list)
    for r in cur:
        pc[r["proj"]].append(r)
    first_seen = {p: i for i, (p,) in enumerate(conn.execute("SELECT project FROM responses GROUP BY project ORDER BY MIN(ts), project"))}
    projects = []
    for p, rs in sorted(pc.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        mc = collections.defaultdict(float)
        for r in rs:
            mc[r["model"]] += r["cost"]
        pp = pts(rs)
        pb = pts_b(prev_by.get(p, []))
        projects.append({"slug": p, "name": names.get(p, short(p)), "sessions": len({r["sess"] for r in rs}), "responses": len(rs),
                         "cost_usd": round(c, 2), "cost_share": round(c / total_cost, 4) if total_cost else 0,
                         "est_pct_points": round(pp, 2) if pp is not None else None,
                         "subagent_cost_share": round(sum(r["cost"] for r in rs if r["sub"]) / c, 4) if c else 0,
                         "models_cost_usd": {k: round(v, 2) for k, v in sorted(mc.items(), key=lambda kv: -kv[1])},
                         "prev_cost_usd": round(sum(r["cost"] for r in prev_by.get(p, [])), 2),
                         "prev_pct_points": round(pb, 2) if pb is not None else None,
                         "color_index": first_seen.get(p, len(first_seen))})
    idle = []
    for p, rs in sorted(prev_by.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        if p not in pc and c >= 0.01:
            pb = pts_b(rs)
            idle.append({"slug": p, "name": names.get(p, short(p)), "prev_cost_usd": round(c, 2),
                         "prev_pct_points": round(pb, 2) if pb is not None else None})
    mdc = collections.defaultdict(list)
    for r in cur:
        mdc[r["model"]].append(r)
    models = []
    for mdl, rs in sorted(mdc.items(), key=lambda kv: -sum(r["cost"] for r in kv[1])):
        c = sum(r["cost"] for r in rs)
        pj = collections.defaultdict(float)
        for r in rs:
            pj[names.get(r["proj"], short(r["proj"]))] += r["cost"]
        mp = pts(rs)
        models.append({"model": mdl, "responses": len(rs), "cost_usd": round(c, 2), "cost_share": round(c / total_cost, 4) if total_cost else 0,
                       "superseded_by": pricer.successor(mdl), "provisional_price_of": pricer.provisional.get(norm_model(mdl)),
                       "pct_points": round(mp, 2) if mp is not None else None,
                       "tokens": {TOKEN_TYPES[i]: sum(r["v"][i] for r in rs) for i in range(5)},
                       "projects_cost_usd": {k: round(v, 2) for k, v in sorted(pj.items(), key=lambda kv: -kv[1])}})
    days = []
    day_hours = []
    d = ps.replace(hour=0, minute=0, second=0, microsecond=0)
    while d < pe:
        nd = d + timedelta(days=1)
        rs = cur[bisect.bisect_left(cts, d):bisect.bisect_left(cts, nd)]
        bp = collections.defaultdict(float)
        hh = [0.0] * 24
        for r in rs:
            bp[names.get(r["proj"], short(r["proj"]))] += r["cost"]
            hh[r["ts"].hour] += r["cost"] * (r["w"] if have_w else 1)
        dp = pts(rs)
        days.append({"date": d.strftime("%Y-%m-%d"), "future": d > now, "cost_usd": round(sum(r["cost"] for r in rs), 2),
                     "pct_points": round(dp, 2) if dp is not None else None, "by_project_cost_usd": {k: round(v, 2) for k, v in bp.items()}})
        if d < upto:
            day_hours.append({"date": d.strftime("%Y-%m-%d"), "hours": [round(h, 3) for h in hh]})
        d = nd
    hours = [0.0] * 24
    hours_v = [0.0] * 24
    for r in cur:
        hours[r["ts"].hour] += r["cost"]
        hours_v[r["ts"].hour] += r["cost"] * (r["w"] if have_w else 1)
    titles = dict(conn.execute("SELECT session,title FROM session_titles"))
    sess = collections.defaultdict(list)
    for r in cur:
        sess[(r["proj"], r["sess"])].append(r)
    session_rows = []
    gof = settings.get("group_of")
    for (p, s), rs in sorted(sess.items(), key=lambda kv: -sum(r["cost"] for r in kv[1]))[:10]:
        c = sum(r["cost"] for r in rs)
        sp = pts(rs)
        session_rows.append({"project": names.get(p, short(p)), "session_id": s, "title": titles.get(s) or None,
                             "group": gof(rs[0]) if gof else None,
                             "first_activity": rs[0]["ts"].strftime("%Y-%m-%d %H:%M"), "last_activity": rs[-1]["ts"].strftime("%Y-%m-%d %H:%M"),
                             "cost_usd": round(c, 2), "responses": len(rs),
                             "subagent_cost_share": round(sum(r["cost"] for r in rs if r["sub"]) / c, 4) if c else 0,
                             "est_pct_points": round(sp, 2) if sp is not None else None})
    sc = scenario_rows(cur, names, lambda r: r.get("w"))
    per_real = (subscription_block(segs, assumed, sub_cost, sc["real_shown_pct"], 100.0, 0, 0) if scen else sub).get("per_pct_usd")
    gap = sc["gap_shown_pct"]
    sc.update({"mode": "new" if scen else None, "kind": "period", "capacity_pct": 100.0, "gap_pct_points": gap,
               "gap_share_of_capacity": round(gap / 100, 4) if gap is not None else None,
               "gap_days_limit": round(gap * cap / 100 * 7 / 100, 2) if gap is not None else None, "per_pct_usd": per_real,
               "gap_usd_subscription": round(gap * per_real, 2) if gap is not None and per_real is not None else None})
    if sub.get("per_pct_usd") is not None:
        for pr in projects:
            pr["real_cost_usd"] = round((pr["est_pct_points"] or 0) * sub["per_pct_usd"], 2)
    win_events = [{"at": e["at"].strftime(FMT), "kind": e["kind"], "text": e["text"], "project": names.get(e["project"], short(e["project"] or ""))}
                  for e in events if ps <= e["at"] < pe and e["at"] <= now]
    prev_pts = pts_b(before)
    from . import efficiency
    old_rows_ = old_model_rows(cur, names, pricer, settings, None, total_cost)
    eff, eff_runs = efficiency.analyze(conn, cur, names, titles, pricer, dict(settings, _money="real" if real_money else "api"), ps, upto, lambda r: r.get("w"), old_models=old_rows_,
                                       span_label=f"{ps:%Y-%m-%d %H:%M} to {upto:%Y-%m-%d %H:%M}")
    first = conn.execute("SELECT min(ts) FROM responses").fetchone()[0]
    period = {"type": ptype, "start": ps.strftime(FMT), "end": pe.strftime(FMT), "partial": now < pe,
              "ledger_first": local(first).strftime(FMT) if first else None,
              "days_total": round(period_days, 2), "days_elapsed": round(max(0, (upto - ps).total_seconds()) / 86400, 2)}
    period.update(extra or {})
    cmp_ = compare_data(cur, ps, pe, now, names, lambda r: r.get("w"), before if prev else None, pps, ppe, lambda r: r.get("w"))
    tw = trend_weeks(conn, now, live, settings, pricer, recs, snaps, pe, showr, names, af=af, group=settings.get("group_of"))
    extras = {"compare": cmp_, "pace": pace_line(cmp_), "trend_weeks": trend_real(tw) if real_money else tw,
              "model_path": funds_path(cur, ps, pe, now, lambda r: r["model"], lambda r: r.get("w")),
              "project_colors": project_colors(conn, names), "account": account_block(conn, af, settings)}
    # the two periods before this one, laid on its days for the comparison lines (2026-10-24)
    d0 = ps.replace(hour=0, minute=0, second=0, microsecond=0)
    day_offs = [(d0 + timedelta(days=i) - ps, d0 + timedelta(days=i + 1) - ps) for i in range(len(days))]
    extras["earlier"] = [earlier_span(k_, [r for r in recs[bisect.bisect_left(tss, a_):bisect.bisect_left(tss, b_)] if showr(r)], a_, b_, names,
                                      lambda r: r["cost"] * r["w"] if r.get("w") is not None else None, day_offs, settings.get("group_of"))
                         for k_, a_, b_ in ((1, pps, ppe), (2, qqs, qqe)) if b_ > a_]
    if settings.get("group_of"):
        fvis = [r for r in cur_all if showr(r)]
        extras["funds"] = funds_block(fvis, [r for r in recs if pps <= r["ts"] < min(ppe, now) and showr(r)] if prev else [],
                                      settings, names, lambda r: r.get("w"), extras["trend_weeks"])
        extras["funds"]["path"] = funds_path(fvis, ps, pe, now, settings["group_of"], lambda r: r.get("w"))
    return extras | {
        "kind": "period", "view": "full", "system": {"name": system_name(settings)},
        "generated_at": now.strftime(FMT),
        "period": period,
        "previous_period": {"start": pps.strftime(FMT), "end": ppe.strftime(FMT), "cost_usd": round(sum(r["cost"] for r in before), 2),
                            "pct_points": round(prev_pts, 2) if prev_pts is not None else None,
                            "capacity": capacity_block(pcap_std, pcap, capw, pps, ppe)} if prev else None,
        "subscription": sub, "equivalent_full_weeks": round(limit_pts / 100, 2) if limit_pts is not None else None,
        "capacity": capacity_block(cap_std, cap, capw, ps, pe),
        "weeks": weeks,
        "totals": {"tokens": {TOKEN_TYPES[i]: sum(r["v"][i] for r in cur) for i in range(5)}, "cost_usd": round(total_cost, 2),
                   "pct_points": round(total_pts, 2) if total_pts is not None else None, "responses": len(cur),
                   "sessions": len({(r["proj"], r["sess"]) for r in cur}), "projects": len(projects), "api_usd": round(api_total, 2)},
        "money": money_block(real_money, segs, sub, per, None),
        "projects": projects, "idle_projects": idle, "models": models, "days": days,
        "hours_cost_usd": [round(h, 2) for h in hours], "hours_values": [round(h, 3) for h in hours_v],
        "day_hour_values": day_hours, "day_hour_unit": "pct_points" if have_w else "usd",
        "top_sessions": session_rows,
        "tokens_breakdown": token_breakdown(cur, names, None),
        "old_models": old_rows_,
        "efficiency": eff, "_agent_runs": eff_runs,
        "limit_events": win_events,
        "prices": {"source": pricer.source, "provisional": dict(pricer.provisional)},
        "unknown_models": dict(collections.Counter(r["model"] for r in cur if not r["ok"] and r["model"] != "<synthetic>")),
        "files": [], "technical": {},
        "hidden": hidden_block(cur_all, showr, names, lambda r: r.get("w")),
        "only_projects": settings.get("only_projects"),
        "scenario": sc,
    }


PERIOD_DIRS = {"billing": ("monthly", "claude-monthly-summary"), "day": ("custom", "claude-period-summary"),
               "shamsi_week": ("custom", "claude-period-summary"),
               "shamsi_month": ("custom", "claude-period-summary"), "custom": ("custom", "claude-period-summary")}


def write_monthly(mdata, reports_dir, render=True):
    p = mdata["period"]
    a, b = datetime.strptime(p["start"], FMT), datetime.strptime(p["end"], FMT)
    sub, stem = PERIOD_DIRS[p.get("type", "billing")]
    folder = os.path.join(reports_dir, sub, f"{a:%Y-%m-%d_%H%M}_to_{b:%Y-%m-%d_%H%M}")
    os.makedirs(folder, exist_ok=True)
    mdata["files"] = write_agents_csv(mdata, folder) + ["report-data.json"]
    write_report_files(mdata, folder, stem, render)
    return folder


# ---------------------------------------------------------------- views for the report viewer and custom ranges
VIEW_TYPES = ("claude_week", "billing", "day", "shamsi_week", "shamsi_month", "custom")


def refresh_ledger(conn, live):
    """Read new log lines and the latest official number into the ledger (what the hourly run does, without files or alerts)."""
    stats = {}
    conn.execute("BEGIN IMMEDIATE")
    try:
        ingest(conn, stats)
        if live:
            record_snapshot(conn, live)
        record_account(conn, read_account())
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    return stats


def view_data(conn, ptype, now, live, settings, pricer, offset=0, from_j=None, to_j=None):
    """The data dict for one period, as the renderer takes it. offset = how many periods back (0 = the one containing now)."""
    offset = max(0, int(offset or 0))
    if ptype == "claude_week":
        data = build_data(conn, now, offset, live, settings, pricer, {}, extra_snap=live)
        data.pop("_raw", None)
        data.pop("_agent_runs", None)
        data["files"] = []
        data["alerts"] = []
        data["technical"] = {}
        return data
    if ptype == "billing":
        return build_monthly(conn, now, offset, live, settings, pricer)
    if ptype in ("day", "shamsi_week", "shamsi_month"):
        a, b, prev = period_bounds(ptype, now, offset)
        return build_period(conn, a, b, now, live, settings, pricer, ptype, prev=prev, extra={"offset": offset},
                            prev2=period_bounds(ptype, now, offset + 1)[2])
    if ptype == "custom":
        a, b, prev = custom_bounds(from_j, to_j)
        return build_period(conn, a, b, now, live, settings, pricer, "custom", prev=prev, extra={"from": from_j, "to": to_j},
                            prev2=(prev[0] - (b - a), prev[0]))
    raise ValueError(f"unknown period type {ptype!r}")


def run_custom(from_j, to_j, now_override=None, reports_dir=None, ledger=LEDGER):
    """--from/--to: a static report of whole Jalali days into reports/custom/."""
    settings = load_settings()
    pricer = Pricer(load_prices())
    live = read_live_snapshot()
    conn = open_ledger(ledger)
    try:
        refresh_ledger(conn, live if now_override is None else None)
        now = now_override or datetime.now()
        data = view_data(conn, "custom", now, live, settings, pricer, from_j=from_j, to_j=to_j)
    finally:
        conn.close()
    return data, write_monthly(data, reports_dir or os.path.join(ROOT, "reports"))


# ---------------------------------------------------------------- system view (no project or session names)
def system_view(public):
    """The same report with every project name, session title and path removed (Q5 of the plan): what may be shown to
    others, and what phase 2 sends to the central server."""
    v = json.loads(json.dumps({k: x for k, x in public.items() if not k.startswith("_")}, ensure_ascii=False))
    v["view"] = "system"
    v.pop("funds", None)
    if v.get("reset_split"):
        v["reset_split"]["projects_before_usd"] = {}
    ef = v.get("efficiency")
    if ef:
        from . import efficiency
        ef["problems"] = efficiency.problems_public(ef.get("problems") or [])
        ef["context"]["sessions_high_rows"] = []
        ef["compactions"]["by_project"] = []
        ef["agents"]["top_cost"] = []
        ef["agents"]["top_span"] = []
        ef["top_responses"] = [{k: x for k, x in r.items() if k not in ("project", "session_id", "title")} for r in ef.get("top_responses") or []]
        ef["cache_rebuilds"]["by_project"] = []
        ef["effort"]["by_project"] = []
        ef["tools"]["by_project"] = []
        ef["tools"]["api_errors"]["messages"] = []
        ef["activity"]["by_project"] = []
    v["projects"] = []
    v["idle_projects"] = []
    if v.get("only_projects"):
        v["only_projects"] = [None] * len(v["only_projects"])
    v["compare"] = None
    for e in v.get("earlier") or []:
        if e:
            e["projects"] = {}
            e.pop("groups", None)
    v["project_colors"] = {}
    for w in v.get("trend_weeks") or []:
        w["by_project"] = {}
        w["lost_by_project"] = {}
    if v.get("scenario"):
        v["scenario"]["by_project"] = []
    v["top_sessions"] = []
    for d in v.get("days") or []:
        d["by_project_cost_usd"] = {}
    for m in v.get("models") or []:
        m.pop("projects_cost_usd", None)
    if v.get("previous_week"):
        v["previous_week"]["projects"] = {}
    if v.get("tokens_breakdown"):
        v["tokens_breakdown"]["by_project"] = {}
    agg = {}
    for o in v.get("old_models") or []:
        if o.get("ignored"):
            continue
        a = agg.setdefault(o["model"], {"model": o["model"], "successor": o["successor"], "responses": 0, "cost_usd": 0.0,
                                        "repriced_usd": 0.0, "saving_usd": 0.0, "saving_pct_points": 0.0, "saving_share_of_total": 0.0,
                                        "ignored": False})
        for k in ("responses", "cost_usd", "repriced_usd", "saving_usd", "saving_pct_points", "saving_share_of_total"):
            a[k] = round(a[k] + (o.get(k) or 0), 4)
    v["old_models"] = sorted(agg.values(), key=lambda a: -a["saving_usd"])
    for e in v.get("limit_events") or []:
        e.pop("project", None)
    v.pop("unknown_models", None)
    v["technical"] = {k: x for k, x in (v.get("technical") or {}).items() if k in ("ledger_responses", "ledger_snapshots", "run_seconds")}
    return v


# ---------------------------------------------------------------- outputs
def write_csv(path, header, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        w.writerows(rows)


def write_outputs(data, reports_dir, render=True):
    raw = data["_raw"]
    cur, names = raw["cur"], raw["names"]
    start = datetime.strptime(data["window"]["start"], FMT)
    end = datetime.strptime(data["window"]["end"], FMT)
    folder = os.path.join(reports_dir, "weekly", f"{start:%Y-%m-%d_%H%M}_to_{end:%Y-%m-%d_%H%M}")
    os.makedirs(folder, exist_ok=True)
    written = []
    header = ["timestamp_local", "project", "short_name", "session", "is_subagent", "model", "input_tokens", "output_tokens",
              "cache_write_5m_tokens", "cache_write_1h_tokens", "cache_read_tokens", "total_tokens", "cost_usd", "api_value_usd"]

    # cost_usd: the page's dollars, the subscription's share when data["money"]["mode"] is "real" (2026-10-11)
    def row(r):
        return [r["ts"].strftime(FMT), r["proj"], names.get(r["proj"], short(r["proj"])), r["sess"], "yes" if r["sub"] else "no",
                r["model"], *r["v"], sum(r["v"]), f'{r["cost"]:.6f}', f'{api(r):.6f}']

    rows_all = [row(r) for r in cur]
    write_csv(os.path.join(folder, "all-projects.csv"), header, rows_all)
    written.append("all-projects.csv")
    by = collections.defaultdict(list)
    for r, rw in zip(cur, rows_all):
        by[r["proj"]].append(rw)
    for p, rws in by.items():
        fn = f"project-{fname(names.get(p, short(p)))}.csv"
        write_csv(os.path.join(folder, fn), header, rws)
        written.append(fn)
    write_csv(os.path.join(folder, "sessions.csv"),
              ["project", "session_id", "title", "first_activity", "last_activity", "cost_usd", "responses",
               "subagent_cost_share", "est_pct_points"],
              [[s["project"], s["session_id"], s["title"] or "", s["first_activity"], s["last_activity"], f'{s["cost_usd"]:.2f}',
                s["responses"], s["subagent_cost_share"], s["est_pct_points"] if s["est_pct_points"] is not None else ""]
               for s in raw["session_rows"]])
    written.append("sessions.csv")
    written += write_agents_csv(data, folder)
    # stale project csv from an earlier run of the same window is removed
    for fn in os.listdir(folder):
        if fn.startswith("project-") and fn.endswith(".csv") and fn not in written:
            os.remove(os.path.join(folder, fn))
    written += ["report-data.json"]
    data["files"] = written
    write_report_files(data, folder, "claude-weekly-summary", render)
    return folder


def write_agents_csv(data, folder):
    runs = data.get("_agent_runs")
    if runs is None:
        return []
    from . import efficiency
    write_csv(os.path.join(folder, "agents.csv"), efficiency.CSV_HEADER, efficiency.csv_rows(runs))
    return ["agents.csv"]


SUMMARY_FILES = ["system-summary.html", "system-summary.json"]
OLD_PAGES = ["efficiency.html", "system-efficiency.html"]  # separate efficiency pages before the topic tabs (2026-10-06)


def write_report_files(data, folder, stem, render=True):
    """report-data.json and the HTML page of the full report (topic tabs, the efficiency analysis included), then the system
    summary (json + page) beside them."""
    renderer = None
    try:
        from . import report_render as renderer
    except ImportError:
        out("WARNING: pulse/report_render.py not found: no summary written")
    pages = renderer is not None and render
    if pages:
        data["files"] += [f"{stem}.html"]
    data["files"] += [f for f in SUMMARY_FILES if f.endswith(".json") or pages]
    public = {k: v for k, v in data.items() if not k.startswith("_")}
    with open(os.path.join(folder, "report-data.json"), "w", encoding="utf-8") as f:
        json.dump(public, f, ensure_ascii=False, indent=1)
    sysv = system_view(public)
    sysv["files"] = [f for f in SUMMARY_FILES if f in data["files"]]
    with open(os.path.join(folder, "system-summary.json"), "w", encoding="utf-8") as f:
        json.dump(sysv, f, ensure_ascii=False, indent=1)
    if not pages:
        return
    for fn in OLD_PAGES:
        try:
            os.remove(os.path.join(folder, fn))
        except OSError:
            pass
    for doc, fn in ((public, f"{stem}.html"), (sysv, "system-summary.html")):
        try:
            text = renderer.render_html(doc)
            with open(os.path.join(folder, fn), "w", encoding="utf-8", newline="") as f:
                f.write(text)
        except Exception as ex:
            warn(f"render_html ({fn}) failed: {ex!r}")
            if fn in data["files"]:
                data["files"].remove(fn)


_quiet = [False]


def warn(msg):
    out(f"WARNING: {msg}", force=True)


def out(msg, force=False):
    try:
        import sys
        if sys.stdout is not None and (force or not _quiet[0]):
            print(msg)
    except Exception:
        pass


# ---------------------------------------------------------------- alerts / toast
def toast(title, text):
    """Show a Windows toast. Returns True on success; never raises."""
    try:
        esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        ps = (
            "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null\n"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null\n"
            "$x = New-Object Windows.Data.Xml.Dom.XmlDocument\n"
            f"$x.LoadXml('<toast><visual><binding template=\"ToastGeneric\"><text>{esc(title).replace(chr(39), chr(39) * 2)}</text>"
            f"<text>{esc(text).replace(chr(39), chr(39) * 2)}</text></binding></visual></toast>')\n"
            "$id = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'\n"
            "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show("
            "[Windows.UI.Notifications.ToastNotification]::new($x))\n"
        )
        enc = base64.b64encode(ps.encode("utf-16-le")).decode()
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        r = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
                           capture_output=True, timeout=60, creationflags=flags)
        return r.returncode == 0
    except Exception:
        return False


def process_alerts(conn, data, settings, enabled):
    """Fire each threshold / forecast alert once per window. Returns list of alert dicts."""
    fired = []
    if not enabled or not settings.get("alerts_enabled", True):
        return fired
    now_pct = data["_raw"]["now_pct_exact"]
    wend = data["window"]["end"]
    sent = {k for (k,) in conn.execute("SELECT kind FROM alerts_sent WHERE window_end=?", (wend,))}
    title = "مصرف هفتگی — ClaudePulse"
    todo = []
    if settings.get("old_model_alerts", True):
        thr = float(settings.get("old_model_min_pct_points", 1.0))
        for o in data.get("old_models") or []:
            kind = f"old-model:{o['project']}:{o['model']}"
            if o["ignored"] or (o["saving_pct_points"] or 0) < thr or kind in sent:
                continue
            todo.append((kind, f"پروژهٔ {o['project']} با مدل قدیمی {o['model']} کار می‌کند. با {o['successor']} حدود "
                               f"{o['saving_pct_points']:.0f}% از ظرفیت این هفته کمتر مصرف می‌شد."))
    for m, base in ((data.get("prices") or {}).get("provisional") or {}).items():
        kind = f"new-model:{m}"
        if not conn.execute("SELECT 1 FROM alerts_sent WHERE kind=?", (kind,)).fetchone():
            todo.append((kind, f"مدل تازهٔ {m} در کار دیده شد. قیمتش هنوز در prices.json نیست و تا آن وقت با قیمت {base} حساب می‌شود؛ "
                               f"مصرف مدل‌های قبلی همان خانواده از نخستین پاسخ آن قدیمی شمرده می‌شود."))
    if now_pct is None:
        todo_now = []
    else:
        todo_now = threshold_alerts(data, settings, sent, now_pct, wend)
    for kind, text in todo_now + todo:
        if text is None:
            conn.execute("INSERT OR IGNORE INTO alerts_sent VALUES (?,?,?,?)", (wend, kind, datetime.now().strftime(FMT), "superseded"))
            continue
        ok = toast(title, text)
        if ok:
            conn.execute("INSERT OR IGNORE INTO alerts_sent VALUES (?,?,?,?)", (wend, kind, datetime.now().strftime(FMT), text))
        fired.append({"kind": kind, "message": text, "delivered": ok})
    return fired


def threshold_alerts(data, settings, sent, now_pct, wend):
    todo = []
    crossed = sorted(t for t in settings.get("thresholds", []) if now_pct >= t)
    if crossed and f"threshold-{crossed[-1]}" not in sent:
        t = crossed[-1]
        todo.append((f"threshold-{t}", f"برآورد مصرف هفتگی به {now_pct:.0f}٪ رسید (آستانه {t}٪؛ بازنشانی {wend[5:16]})".replace("٪", "%")))
        for lower in crossed[:-1]:
            if f"threshold-{lower}" not in sent:
                todo.append((f"threshold-{lower}", None))
    h = data["estimate"]["hits_100_at"]
    if settings.get("forecast_alert", True) and h and "forecast" not in sent:
        todo.append(("forecast", f"با روند فعلی، سقف هفتگی حدود {h[5:]} و پیش از بازنشانی پر می‌شود (اکنون {now_pct:.0f}%)"))
    return todo


# ---------------------------------------------------------------- run log
def log_line(text):
    try:
        os.makedirs(os.path.dirname(RUNLOG), exist_ok=True)
        with open(RUNLOG, "a", encoding="utf-8") as f:
            f.write(text.rstrip("\n") + "\n")
        with open(RUNLOG, encoding="utf-8") as f:
            lines = f.read().split("\n")
        if len(lines) > 2200:
            with open(RUNLOG, "w", encoding="utf-8") as f:
                f.write("\n".join(lines[-2000:]))
    except Exception:
        pass


# ---------------------------------------------------------------- orchestration
def run(weeks_ago=0, now_override=None, alerts=True, reports_dir=None, ledger=LEDGER, months_ago=None):
    """Weekly report for `weeks_ago`, plus the monthly report of the current billing month when weeks_ago is 0.
    With months_ago set, the monthly report of that month is built instead of the weekly one."""
    t0 = time.time()
    settings = load_settings()
    pricer = Pricer(load_prices())
    live = read_live_snapshot(fetch=now_override is None and settings.get("fetch_usage", True))
    conn = open_ledger(ledger)
    cloud = fetch_cloud(conn) if now_override is None and settings.get("fetch_cloud", True) else None
    stats = {}
    mdata = None
    conn.execute("BEGIN IMMEDIATE")
    try:
        stats["limit_events_backfilled"] = backfill_limit_events(conn)
        ingest(conn, stats)
        store_cloud(conn, cloud, stats)
        if live and now_override is None:
            record_snapshot(conn, live)
        if now_override is None:
            record_account(conn, read_account())
        now = now_override or datetime.now()
        if months_ago is not None or weeks_ago == 0:
            mdata = build_monthly(conn, now, months_ago or 0, live, settings, pricer)
        if months_ago is not None:
            conn.execute("COMMIT")
            conn.close()
            mdata["technical"] = {"run_seconds": round(time.time() - t0, 2)}
            folder = write_monthly(mdata, os.path.join(reports_dir or os.path.join(ROOT, "reports")))
            return mdata, folder
        data = build_data(conn, now, weeks_ago, live, settings, pricer, stats, extra_snap=live)
        data["alerts"] = process_alerts(conn, data, settings, alerts and weeks_ago == 0 and now_override is None)
        stats["ledger_responses"] = conn.execute("SELECT count(*) FROM responses").fetchone()[0]
        stats["ledger_snapshots"] = conn.execute("SELECT count(*) FROM usage_snapshots").fetchone()[0]
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    changes = stats.pop("_changes", 0)
    stats["responses_updated"] = max(0, changes - stats["responses_added"])
    data["technical"] = dict(stats)
    data["technical"]["run_seconds"] = round(time.time() - t0, 2)
    folder = write_outputs(data, reports_dir or os.path.join(ROOT, "reports"))
    if mdata is not None:
        mdata["technical"] = {"run_seconds": round(time.time() - t0, 2)}
        data["monthly_folder"] = write_monthly(mdata, reports_dir or os.path.join(ROOT, "reports"))
    data["technical"]["run_seconds"] = round(time.time() - t0, 2)
    # rewrite json with the final run time
    public = {k: v for k, v in data.items() if not k.startswith("_")}
    with open(os.path.join(folder, "report-data.json"), "w", encoding="utf-8") as f:
        json.dump(public, f, ensure_ascii=False, indent=1)
    conn.close()
    return data, folder
