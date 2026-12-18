"""Central report: the local viewer's pages for the usage of every system together (docs/central.md).

  python central/central_server.py --data DIR [--host 0.0.0.0] [--port 8000]   (the service; on the server it runs in Docker)
  python central/central_server.py --data DIR --new-key owner|share|system [NAME]   (make a key and print it)
  python central/central_server.py --data DIR --list-keys

Each system sends its rows with central_sync.py to POST /api/push, with its own key; the server stores them in a ledger
of the same shape as a system's own, with the system's name where a system has the project. So the report, the period
picker and the topic tabs are the local viewer's own (report_server.py), and «پروژه‌ها» in them read «سیستم‌ها». The
official number comes from the latest one any system sent. Nothing here reads log files, and the ledger holds no project
name, folder path or session title: the systems never send them.

Signing in (2026-10-08, central_access.py): people sign in at /login with a user name and a password, and the owner manages
the viewers, the systems' keys and his own password on /access, «دسترسی‌ها». A viewer sees every system, or only one (then
no system select, no /systems, no other system's name). System keys (DIR/keys.json, «sys_…» since then) can only push.
Every signed-in person has /access, cut to what they may see (2026-10-08): a viewer of one system gets its other viewers and
its own row («دستور اتصال», «کلید تازه»), a viewer of every system only their own password.

  python central/central_server.py --data DIR --user NAME --owner           (make the owner, or give him a new password; prints it)
  python central/central_server.py --data DIR --user NAME [--scope SYSTEM]  (the same for a viewer)
  python central/central_server.py --data DIR --list-users | --del-user NAME

The old page keys still work until the owner revokes them on /access: owner keys see the report and /status, share keys
the report; both also see /systems, «وضعیت سیستم‌ها». Such a key is given once in the address (/?k=KEY), kept in a cookie,
and dropped from the address.

Several accounts (2026-10-07): every row carries the account it was sent with (a hash, the same on every system). Each
account has its own weekly window, official number, calibration, forecast and billing month, so a page shows one account,
chosen in the picker (?a=, default: the most used in the last 7 days); accounts get the names «حساب ۱», «حساب ۲» in order of
first use, and --name-account gives one another name (kept in DIR/account-names.json). Rows from a sync tool older than
accounts count as the default account's.

  python central/central_server.py --data DIR --accounts                  (every account: id, name, plan, systems)
  python central/central_server.py --data DIR --name-account ID "NAME"    (ID or its first characters; "" gives back «حساب n»)
  python central/central_server.py --data DIR --price-account ID USD      (monthly price of an account whose plan has none; 0 removes it)
  python central/central_server.py --data DIR --renews-account ID DATE    (next renewal from Claude's billing page, YYYY-MM-DD; "" removes it)

The pages' dollars are real cost: each project's share of the span's capacity times what the span cost (2026-10-11). An account
whose plan has no price (one made with --move-account, or a tier missing from report-settings.json plans) shows API-equivalent
value with a note until it is given a price. The billing month starts on the subscription's start date unless the account
is given its renewal date (2026-10-11), which can differ. Both are kept in DIR/account-settings.json.

A system's rows from before Claude Code recorded the account (about 2026-10-01) all went to the account it knew then. When
the owner knows a system worked on another account for a while, a rule moves that system's responses and limit refusals of
that span to an account of its own (2026-10-10; kept in DIR/account-rules.json and applied again to every push, since a
resent row would bring the old account back). The account's id is made from NAME, so two rules with one name are one account.

  python central/central_server.py --data DIR --move-account SYSTEM "YYYY-MM-DD HH:MM" "YYYY-MM-DD HH:MM" NAME   (local times, end excluded)
  python central/central_server.py --data DIR --drop-account-rule N       (N from --accounts; the rows go back to the default account)

Projects a system leaves out (central_sync.py --exclude) arrive as a hashed list of their sessions; every row of those
sessions is filed under «<system> · کنارگذاشته» instead of the system. The pages leave those rows out of everything they
show (the engine's hide_projects) but not out of the limit, the estimate and the forecast, and say how much was left out.
An owner can count them in again with ?x=all (the link in the picker); a share key always sees them left out.

Projects (central_funds.py): each system sends a salted hash of every session's project, shown as «پروژهٔ n» of that system.
On the page /projects (/funds until 2026-10-09), «نام‌گذاری پروژه‌ها», the owner names or leaves out any system's projects, and a viewer of one system only
that system's (2026-10-08); the report's tab «پروژه‌ها», which every viewer sees, gives each project's share of the usage and
its % of the weekly limit. The funding sources that sat above the projects until 2026-10-08 were dropped at the owner's word.
The picker «پروژه» (2026-10-10, report_server.project_pick) limits a page to one or more projects (?p=, ids of their names
joined by "."): every figure is then theirs, while the limit, the estimate and the forecast stay the account's.
"""
import argparse
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import traceback
import urllib.parse
import zlib
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # central_access, central_funds
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # pulse/, report_server
import central_access as ca  # noqa: E402
import central_funds as cf  # noqa: E402
import central_costs as cc  # noqa: E402
from pulse import report_render as rr  # noqa: E402
import report_server as rs  # noqa: E402
from pulse import usage_engine as eng  # noqa: E402

MAX_BODY = 8 * 1024 * 1024        # compressed
MAX_JSON = 64 * 1024 * 1024       # after decompression
COOKIE = "radar_k"
PUSH = {"seq": 0, "min_ts": None, "snap": False}
SEEN = {"seq": 0}
PUSH_LOCK = threading.Lock()
KEYS_FILE = [None]

# What a system sends for each table (central_sync.TABLES), and how a row is stored. `project` is added from the key. The
# last column `account` came on 2026-10-07: a row one value shorter is from an older sync tool and is stored without it.
# A row sent again gives the stored one its account (the one-time resend of central_sync.py).
TABLES = {
    "plan_history": ("observed_utc, account_uuid, tier, org_type, subscription_created_at, account",
                     "ON CONFLICT(observed_utc) DO UPDATE SET account=COALESCE(excluded.account, account), account_uuid=excluded.account_uuid", False),
    "usage_snapshots": ("fetched_ms, fetched_utc, window_start, window_end, percent, claude_code_share, raw, account",
                        "ON CONFLICT(fetched_ms) DO UPDATE SET account=COALESCE(account, excluded.account)", False),
    "limit_events": ("key, ts, kind, text, session, account", "ON CONFLICT(key) DO UPDATE SET account=COALESCE(excluded.account, account)", True),
    "agent_runs": ("source, session, agent_id, agent_type, requested_model, tool_use_id, shape, depth", "OR REPLACE", True),
    "session_events": ("key, ts, session, is_subagent, kind, a, b, c, text", "OR IGNORE", True),
    "responses": ("key, ts, session, is_subagent, model, speed, input, output, cache_write_5m, cache_write_1h, cache_read, "
                  "web_search, web_fetch, source, effort, thinking, skill, agent, account", None, True),
    "tool_calls": ("id, ts, session, is_subagent, source, name, response_key, is_error, lines_add, lines_rm", "OR REPLACE", True),
}
TS_COL = {"limit_events": 1, "session_events": 1, "responses": 1, "tool_calls": 1}
RULES_FILE = [None]     # DIR/account-rules.json: spans of a system that belong to another account (2026-10-10)
RULE_TABLES = ("responses", "limit_events")  # the account tables with a system and a time; snapshots and plans carry neither
MARK = " · کنارگذاشته"  # suffix of the ledger «project» that holds a system's left-out rows
EXCL = {}               # system -> set of hashed sessions it leaves out (loaded from the ledger on first use)
ROLE = threading.local()  # v: owner|share, scope: the one system a viewer sees, user, via: session|key


def names_of(role, scope, user):
    """Whose projects this person names on /projects: None for the owner (every system's), else one system's name, or None
    when they may name none: a viewer of one system that system, a viewer of every system the one chosen for them on /access
    (`own`, 2026-10-09)."""
    if role == "owner":
        return None
    return scope or (user or {}).get("own") or None


def may_name(role, scope, user):
    return role == "owner" or bool(names_of(role, scope, user))

# The pages say «پروژه» where the central ledger has a system, and «همین رایانه» where it has every system that reports.
WORDS = [("پروژه‌ای", "سیستمی"), ("پروژهٔ", "سیستم"), ("پروژه", "سیستم"),
         ("همین رایانه", "سیستم‌های متصل به مرکز"), ("این رایانه", "سیستم‌های متصل به مرکز"), ("همین سیستم", "سیستم‌های متصل به مرکز")]


# ---------------------------------------------------------------- keys
def load_keys():
    k = eng.load_json(KEYS_FILE[0], None) or {}
    return {"owner": list(k.get("owner") or []), "share": list(k.get("share") or []), "systems": dict(k.get("systems") or {})}


def save_keys(k):
    tmp = KEYS_FILE[0] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(k, f, ensure_ascii=False, indent=1)
    os.replace(tmp, KEYS_FILE[0])


def role_of(key):
    """'owner', 'share', ('system', name) or None. Every key is compared, in constant time."""
    if not key:
        return None
    k = load_keys()
    found = None
    for x in k["owner"]:
        if hmac.compare_digest(x, key):
            found = "owner"
    for x in k["share"]:
        if hmac.compare_digest(x, key) and not found:
            found = "share"
    for x, name in k["systems"].items():
        if hmac.compare_digest(x, key) and not found:
            found = ("system", name)
    return found


def ensure_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS excluded_sessions (project TEXT, session TEXT, PRIMARY KEY (project, session))")
    cf.ensure_schema(conn)


def client_excl(conn, system):
    """The sessions the system itself leaves out (central_sync.py --exclude)."""
    return {r[0] for r in conn.execute("SELECT session FROM excluded_sessions WHERE project=?", (system,))}


def excl_set(conn, system):
    """Every session of `system` filed as left out: the system's own list and the projects left out in the panel /projects."""
    if system not in EXCL:
        EXCL[system] = client_excl(conn, system) | cf.panel_sessions(conn, cf.load(), system)
    return EXCL[system]


def refile(conn, system, sessions):
    """Inside the caller's transaction: file every row of `system` under the system or under «<system> · کنارگذاشته», by
    whether its session is in `sessions`."""
    sx = system + MARK
    conn.execute("CREATE TEMP TABLE IF NOT EXISTS _ex (session TEXT PRIMARY KEY)")
    conn.execute("DELETE FROM temp._ex")
    conn.executemany("INSERT OR IGNORE INTO temp._ex VALUES (?)", [(x,) for x in sessions])
    for t in ("responses", "tool_calls", "agent_runs", "session_events", "limit_events"):
        conn.execute(f"UPDATE {t} SET project = CASE WHEN session IN (SELECT session FROM temp._ex) THEN ? ELSE ? END "
                     "WHERE project IN (?, ?)", (sx, system, system, sx))


# ---------------------------------------------------------------- the ledger as the viewer sees it
def central_live():
    """The latest official number any system sent, shaped like eng.read_live_snapshot()."""
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        r = conn.execute("SELECT fetched_ms, window_start, window_end, percent, claude_code_share, raw, account FROM usage_snapshots "
                         "ORDER BY fetched_ms DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    return eng.snap_dict(*r) if r else None  # a page of another account takes that account's newest (eng.live_for)


def central_refresh(force=False):
    """In place of the viewer's refresh(): nothing to read from logs; mark what the pushes since the last call reach."""
    stamp = rs.settings_stamp()
    if stamp != rs.STATE["stamp"]:
        rs.CACHE.clear()
        rs.STATE["stamp"] = stamp
        rs.STATE["marks"] += 1
    with PUSH_LOCK:
        seq, mts, snap = PUSH["seq"], PUSH["min_ts"], PUSH["snap"]
        PUSH["min_ts"], PUSH["snap"] = None, False
    rs.STATE["refreshed"] = time.time()
    if seq == SEEN["seq"]:
        return
    SEEN["seq"] = seq
    rs.STATE["marks"] += 1  # a build running now may have missed these pushes: it is stored as dirty
    for k, e in rs.CACHE.items():
        if snap and (k[0] == "claude_week" or e["current"]):
            e["dirty"] = True
        if mts and e["end"] and e["end"] > eng.local(mts):
            e["dirty"] = True


PROJECTS = {"seq": None, "list": []}


def projects_all():
    """Every project in the central ledger (each system, and `<system> · کنارگذاشته`). A page asks several times, so the
    list is kept until the next push (2026-10-07: each ask scanned the whole responses table)."""
    with PUSH_LOCK:
        seq = PUSH["seq"]
    if PROJECTS["seq"] == seq:
        return list(PROJECTS["list"])
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        out = [r[0] for r in conn.execute("SELECT DISTINCT project FROM responses ORDER BY project")]
    finally:
        conn.close()
    PROJECTS.update(seq=seq, list=out)
    return list(out)


def systems():
    return sorted({p[:-len(MARK)] if p.endswith(MARK) else p for p in projects_all()})


# ---------------------------------------------------------------- system groups (2026-11-19)
# The owner asked for two systems that are one machine's work (e.g. PC-A and PC-B) to read as one system, «PC», in every
# report, settable and reversible. A group is applied while a page is built, never to the ledger: the build's connection gets
# temporary views of the five tables with a `project` column, which show each member's rows under the group's name (and its
# left-out rows under «<group> · کنارگذاشته»), so every query of the engine and the efficiency analysis sees one system with
# no change of theirs. The ledger keeps each system's rows as sent, so removing a group restores the pages at once. A page
# limited to one member system (a viewer whose scope is that system, or `?s=PC-A` typed by hand) is built without the
# grouping, so a viewer of one system still sees only that system. Kept in DIR/system-groups.json: {"groups": {name: [systems]}}.
GROUPS_FILE = [None]
GROUP_TABLES = ("responses", "tool_calls", "agent_runs", "session_events", "limit_events")
GROUP_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]{0,31}$")
BUILD = threading.local()  # .groups: the {system: group} a build about to open its connection should read through


def load_groups():
    """{group: [member systems]}, each system in one group at most, and only groups of two systems or more."""
    raw = (eng.load_json(GROUPS_FILE[0], None) or {}).get("groups") or {}
    out, seen = {}, set()
    for g, ms in sorted(raw.items()):
        ms = [m for m in dict.fromkeys(ms or []) if isinstance(m, str) and m and m not in seen and m != g]
        if isinstance(g, str) and GROUP_NAME_RE.match(g) and len(ms) >= 2:
            out[g] = ms
            seen.update(ms)
    return out


def groups_stamp():
    try:
        return os.path.getmtime(GROUPS_FILE[0])
    except (OSError, TypeError):
        return None


def member_of():
    """{member system: its group}."""
    return {m: g for g, ms in load_groups().items() for m in ms}


def grouped(sy=None):
    """Whether a page limited to `sy` (None: every system) is built with the groups: always, unless it is limited to one
    member of a group."""
    mo = member_of()
    return bool(mo) and sy not in mo


def gproj(p, mo):
    """A ledger «project» (a system, or a system's left-out rows) as the groups show it."""
    base, tail = (p[:-len(MARK)], MARK) if p.endswith(MARK) else (p, "")
    return mo.get(base, base) + tail


def shown_systems(sy=None):
    """The systems a page limited to `sy` names: with the groups, each group once in place of its members."""
    if not grouped(sy):
        return systems()
    mo = member_of()
    return sorted({mo.get(s, s) for s in systems()})


def group_views(conn, mo):
    """Temporary views that shadow the tables with a `project` column on this connection only (an unqualified table name
    finds the temp schema first), showing every member's rows under its group. rowid is kept as a last column for the
    queries that read it."""
    lit = lambda s: "'" + s.replace("'", "''") + "'"
    case = "CASE project " + " ".join(f"WHEN {lit(p)} THEN {lit(gproj(p, mo))}" for m in mo for p in (m, m + MARK)) + " ELSE project END"
    for t in GROUP_TABLES:
        cols = [r[1] for r in conn.execute(f"PRAGMA main.table_info({t})")]
        sel = ", ".join(f"{case} AS project" if c == "project" else c for c in cols)
        conn.execute(f"DROP VIEW IF EXISTS temp.{t}")
        conn.execute(f"CREATE TEMP VIEW {t} AS SELECT {sel}, rowid AS rowid FROM main.{t}")


_mirror_conn = eng.mirror_conn


def central_mirror_conn(conn, path):
    """The build's connection (report_server.compute): read through the groups when its settings asked for them."""
    mo = getattr(BUILD, "groups", None)
    BUILD.groups = None
    if mo:
        group_views(conn, mo)
    return _mirror_conn(conn, path)


def save_groups(form):
    """The groups form of /projects (the owner only): rows `gname_i` with checkboxes `gm_i_k` (value: a system). An empty
    name removes the row. Returns an error text, or None once saved."""
    sy = set(systems()) | set(load_keys()["systems"].values())
    out, seen, i = {}, set(), 0
    while f"gname_{i}" in form:
        g = (form.get(f"gname_{i}") or "").strip()
        ms = [v for k, v in sorted(form.items()) if k.startswith(f"gm_{i}_") and v in sy]
        i += 1
        if not g:  # an empty name removes the group, whatever its boxes say
            continue
        if not GROUP_NAME_RE.match(g):
            return f"نام گروه «{g}» باید با حرف یا رقم لاتین آغاز شود و فقط حرف و رقم لاتین، فاصله، نقطه، خط تیره و زیرخط داشته باشد (تا ۳۲ نویسه)."
        if g in out or g in sy:
            return f"نام «{g}» نام سیستم یا گروه دیگری است."
        if len(ms) < 2:
            return f"گروه «{g}» دست‌کم دو سیستم لازم دارد."
        both = seen & set(ms)
        if both:
            return f"سیستم «{sorted(both)[0]}» در دو گروه آمده است؛ هر سیستم فقط در یک گروه می‌تواند باشد."
        seen.update(ms)
        out[g] = ms
    with rs.LOCK:
        save_json(GROUPS_FILE[0], {"groups": out})
        rs.CACHE.clear()
        rs.STATE["marks"] += 1
        rs.STATE["stamp"] = rs.settings_stamp()
    with PUSH_LOCK:
        PUSH["seq"] += 1
    rs.WAKE.set()
    return None


PLIST = {}  # with the groups or without: {"stamp", "list"}


def resolver():
    with PUSH_LOCK:
        seq = PUSH["seq"]
    return cf.resolver(lambda: eng.open_ledger(rs.LEDGER[0]), seq, load_groups())


def project_list(grp=False):
    """Every project of the central ledger as the report names it (cf.Resolver.sub: the name given on /projects, else
    «SYS · پروژهٔ n»; the same name on two systems is one project), newest use first, for the picker «پروژه» (2026-10-10):
    {id, key, name, systems, shown (the systems where it is not left out), last}. Kept until the next push or naming. With
    `grp`, as a page built with the system groups names them («PC · پروژهٔ n», systems by their group)."""
    with PUSH_LOCK:
        seq = PUSH["seq"]
    mo = member_of() if grp else {}
    st = (seq, cf.stamp(), groups_stamp(), bool(mo))
    if PLIST.get(bool(mo), {}).get("stamp") == st:
        return PLIST[bool(mo)]["list"]
    R = resolver()
    out = []
    if R.smap:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            rows = conn.execute("SELECT project, session, MAX(ts) FROM responses GROUP BY project, session").fetchall()
        finally:
            conn.close()
        by = {}
        for proj, sess, ts in rows:
            proj = gproj(proj, mo) if mo else proj
            name = R.sub({"proj": proj, "sess": sess})
            sy = R.base(proj)
            e = by.setdefault(name, {"id": rs.pid(name), "key": name, "name": name, "systems": set(), "shown": set(), "last": ""})
            e["systems"].add(sy)
            if not proj.endswith(MARK):
                e["shown"].add(sy)
            e["last"] = max(e["last"], ts or "")
        out = sorted(by.values(), key=lambda e: e["last"], reverse=True)
    PLIST[bool(mo)] = {"stamp": st, "list": out}
    return out


def allowed_projects(sy=None, x=None):
    """The projects a page may offer: those of the one system it shows (a viewer's scope, or `?s=`), and only where they are
    not left out unless the left-out projects are counted in. Each gets `sub`, its systems, when its name does not say them
    (never for a viewer of one system, who is not told the other systems' names)."""
    scope = getattr(ROLE, "scope", None)
    want = scope or sy
    out = []
    for e in project_list(grouped(want)):
        where = e["systems"] if x == "all" else e["shown"]
        if not where or (want and want not in where):
            continue
        say = not scope and not any(e["name"].startswith(w + " · ") for w in where)
        out.append(dict(e, sub="، ".join(sorted(where)) if say else None))
    return out


def central_pick_items(key):
    x, sy = vparts(key[4])[:2] if key else (None, None)
    return allowed_projects(sy, x)


def central_variant(params):
    """(x, s, m, a, p): «all» when the left-out projects are counted in, the one system the page is limited to (`?s=`,
    2026-10-07), «new» for the «what if» view (`?m=new`, the same day), the account when it is not the default one (`?a=`,
    the same day), and the projects the page is limited to (`?p=`, ids joined by ".", 2026-10-10; only those the page may
    offer); None for the default page (every system and project, left-out projects left out, real models, the default
    account)."""
    x = "all" if params.get("x") == "all" else None
    sy = params.get("s")
    sy = sy if sy and (sy in systems() or sy in load_groups()) else None  # a group's name too (2026-11-19)
    m = "new" if params.get("m") == "new" else None
    a = rs.chosen_account(params)
    p = None
    if params.get("p"):
        ids = {e["id"] for e in allowed_projects(sy, x)}
        p = tuple(sorted({i for i in params["p"].split(".") if i in ids})) or None
    return (x, sy, m, a, p) if x or sy or m or a or p else None


def vparts(var):
    """A variant as (x, s, m, a, p); a key saved before the «what if» view, the accounts or the projects picker reads with None
    for what it lacks, and one saved while the funding sources existed (a name as its fifth part) loses that part."""
    v = tuple(var or ())[:5]
    if len(v) == 5 and not isinstance(v[4], tuple):
        v = v[:4]
    return v + (None,) * (5 - len(v))


def var_params(var):
    x, sy, m, a, p = vparts(var)
    return {"x": x, "s": sy, "m": m, "a": a, "p": ".".join(p) if p else None}


def var_account(var):
    return vparts(var)[3]


def central_settings_for(var):
    """The left-out projects are hidden unless counted in; with one system chosen, every other system is hidden too. The
    limit, the official number, the estimate and the forecast stay the account's: the engine hides rows only from what a page
    shows. Once systems have sent their projects, every build says which project each response belongs to, by the name given
    on /projects or the alias (`group_of`, the engine's funds_block: the tab «پروژه‌ها»)."""
    x, sy, m, a, chosen = vparts(var)
    s = eng.load_settings()
    if m == "new":
        s["scenario"] = "new"
    rs.set_account(s, a)
    grp = grouped(sy)
    mo = member_of() if grp else {}
    BUILD.groups = mo or None  # the build opens its connection right after this (report_server.compute): see central_mirror_conn
    hide = []
    for p in sorted({gproj(p, mo) for p in projects_all()}):
        base = p[:-len(MARK)] if p.endswith(MARK) else p
        if (sy and base != sy) or (x != "all" and p.endswith(MARK)):
            hide.append(p)
    if hide:
        s["hide_projects"] = hide
    R = resolver()
    if R.smap:
        s["group_of"] = R.sub
    if chosen:  # the picker «پروژه» (2026-10-10): only the chosen projects' records are shown
        sel = [e for e in project_list(grp) if e["id"] in chosen]
        names = {e["name"] for e in sel}
        memo = {}

        def keep(r):
            k = (r["proj"], r["sess"])
            v = memo.get(k)
            if v is None:
                v = memo[k] = R.sub(r) in names
            return v
        s["keep_row"] = keep
        s["only_projects"] = [e["name"] for e in sel]
    return s


_settings_stamp = rs.settings_stamp


def central_settings_stamp():
    """The viewer's stamp (prices, settings), funds.json and the system groups: a change to any of them rebuilds every page."""
    return _settings_stamp() + (cf.stamp(), groups_stamp())


_page_data = rs.page_data


def central_page_data(params, now):
    data, key, error = _page_data(params, now)
    x, only = vparts(key[4])[:2]
    sy = shown_systems(only)
    data["central"] = {"systems": sy, "excluded_counted": x == "all", "only": only,
                       "can_name": may_name(getattr(ROLE, "v", None), getattr(ROLE, "scope", None), getattr(ROLE, "user", None))}  # may open /projects
    if isinstance(data.get("validity"), dict):
        data["validity"] = dict(data["validity"], systems_included=sy)
    scope = getattr(ROLE, "scope", None)
    if scope:  # a viewer who sees one system (2026-10-08): not even the other systems' names
        data["central"]["systems"] = [scope]
        if isinstance(data.get("validity"), dict):
            data["validity"]["systems_included"] = [scope]
    if data.get("hidden"):  # a copy: the dict in the cache must not change
        data["hidden"] = dict(data["hidden"], projects=[dict(p, system=p["name"][:-len(MARK)] if p["name"].endswith(MARK) else p["name"],
                                                             unrelated=p["name"].endswith(MARK))
                                                        for p in data["hidden"]["projects"]])
        if scope:
            data["hidden"]["projects"] = []
    return data, key, error


def central_dl_message(fname):
    return ('<div class="dlmsg" id="dlmsg" role="status" hidden><button type="button" class="x" aria-label="بستن پیام" title="بستن">×</button>'
            f'<p>این گزارش، با همهٔ زبانه‌ها و بی‌نوار بالا، در فایل <bdi>{html.escape(fname)}</bdi> در پوشهٔ دانلود مرورگر ذخیره می‌شود '
            'و بی‌این سرور هم باز می‌شود.</p></div>')


_nav_html = rs.nav_html


def central_nav_html(params, key, now, fname, error=None):
    # no «خلاصهٔ سیستم» toggle: the central ledger has no project names to hide, and hiding systems would leave nothing
    out = re.sub(r'<a class="tog sv"[^>]*>.*?</a>', "", _nav_html(params, key, now, fname, error), count=1)
    x, only = vparts(key[4])[:2]
    sy = shown_systems()  # a group once, in place of its members (2026-11-19)
    if only and only not in sy:  # a member typed by hand (?s=PC-A) stays selectable while it is shown
        sy = sorted(sy + [only])
    owner = getattr(ROLE, "v", None) == "owner"
    scope = getattr(ROLE, "scope", None)
    if len(sy) > 1 and not scope:  # suggestion 5 (2026-10-07): one system's report; the select is a set of links, so changing it keeps the period,
        # and the form carries `s` as a hidden input, so changing the type keeps the system; first in the «نما» row since 2026-10-13
        cur = rs.same_period(key, "full")
        opts = [("", "همهٔ سیستم‌ها")] + [(n, n) for n in sy]
        o = "".join(f'<option value="{html.escape(rs.q(dict(cur, s=v or None), "/"))}"{" selected" if (v or None) == only else ""}>{html.escape(lab)}</option>'
                    for v, lab in opts)
        keep = "(/^#tab-[a-z]+$/.test(location.hash)?location.hash:'')"
        pick = (f'<label class="syspick" style="display:inline-flex;gap:8px;align-items:center"><span class="lab">سیستم</span>'
                f'<select aria-label="سیستم" onchange="location.href=this.value+{keep}">{o}</select></label>')
        out = out.replace("<!--sys-->", pick, 1)
    if owner and any(p.endswith(MARK) for p in projects_all()):
        on = x != "all"
        href = rs.q(dict(rs.same_period(key, "full"), x=None if not on else "all"), "/")
        tip = ("روشن: مصرف پروژه‌هایی که سیستم‌ها غیرمرتبط اعلام کرده‌اند در سهم‌ها شمرده نمی‌شود. با کلیک شمرده می‌شود."
               if on else "خاموش: مصرف پروژه‌های غیرمرتبط هم شمرده می‌شود. با کلیک کنار گذاشته می‌شود.")
        link = (f'<!--keep--><a class="tog xt" href="{html.escape(href)}" title="{html.escape(tip)}">'
                f'{"☑" if on else "☐"} کنار گذاشتن نتایج پروژه‌های غیرمرتبط</a><!--/keep-->')
        out = out.replace("<!--r2-->", link, 1)
    return out.replace("<!--site-->", site_links(), 1)


def site_links(here=None):
    """The site's other pages, the user and «خروج», on the left of the site line (2026-10-13, row 26 of the site plan; from
    2026-10-08 a third row of the picker «صفحه‌ها»). `here`: the page shown, marked and not a link to itself."""
    owner = getattr(ROLE, "v", None) == "owner"
    scope = getattr(ROLE, "scope", None)
    user = getattr(ROLE, "user", None)
    via = getattr(ROLE, "via", None)
    mine = names_of(getattr(ROLE, "v", None), scope, user)
    cur = lambda p: ' aria-current="page"' if p == here else ""
    funds = ('<!--keep--><a class="sl" href="/projects"' + cur("/projects") + ' title="'
             + ("نام دادن به پروژه‌های هر سیستم و کنار گذاشتن پروژه‌های غیرمرتبط" if owner else
                f"نام دادن به پروژه‌های {html.escape(mine or '')} و کنار گذاشتن پروژه‌های غیرمرتبط")
             + '">نام‌گذاری پروژه‌ها</a><!--/keep-->' if owner or mine else "")
    tip = ("بیننده‌ها، کلید سیستم‌ها و گذرواژهٔ شما" if owner else "گذرواژهٔ شما، بیننده‌ها و کلید این سیستم" if scope else "گذرواژهٔ شما")
    access = f'<a class="sl" href="/access"{cur("/access")} title="{tip}">دسترسی‌ها</a>' if owner or via == "session" else ""
    name = (user or {}).get("name") if via == "session" else None
    who = f'<span class="who" title="نام کاربری شما">{html.escape(name)}</span>' if name else ""
    logout = '<a class="sl" href="/logout" title="خروج از گزارش در این مرورگر">خروج</a>' if via == "session" else ""
    costs = f'<a class="sl" href="/costs"{cur("/costs")} title="سهم هر سیستم از مبلغ هر ماه اشتراک، به دلار و تومان">هزینهٔ سیستم‌ها</a>'
    return ("" if scope else systems_link(here == "/systems")) + costs + funds + access + who + logout


def central_active_filters(key, view):
    """The phone's «فیلترها (n)»: a viewer's forced system is not a choice they made, so it is not counted."""
    p = var_params(key[4])
    if getattr(ROLE, "scope", None):
        p = dict(p, s=None)
    return sum(1 for v in p.values() if v)


_file_name = rs.file_name


def central_file_name(data, key, view):
    only = vparts(key[4])[1]
    name = _file_name(data, key, view)
    if only:
        name = name[:-5] + "-" + re.sub(r"[^A-Za-z0-9_-]", "_", only) + ".html"
    return name


_render = rs.render


def central_render(params, download=False):
    params = {k: v for k, v in params.items() if k not in ("view", "k")}
    out, fname = _render(params, download)
    only = vparts(central_variant(params))[1]
    if only:  # the line under the heading says it too, so a saved or printed page cannot be taken for the whole account
        out = rs.chip(out, f"فقط سیستم «{html.escape(only)}»")
    parts = re.split(r"(<!--keep-->.*?<!--/keep-->)", out, flags=re.S)
    for i in range(0, len(parts), 2):  # odd parts are kept as written: they mean «project», not «system»
        for a, b in WORDS:
            parts[i] = parts[i].replace(a, b)
    return "".join(parts), fname


def empty_page():
    return ("<!doctype html><html lang=fa dir=rtl><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{rr.SITE_NAME}</title><style>@font-face{{font-family:Vazirmatn;src:url(/font/vazirmatn.woff2) format('woff2');font-weight:100 900;font-display:swap}}body{{font-family:Vazirmatn,Tahoma,sans-serif;max-width:640px;margin:60px auto;padding:0 16px;"
            "line-height:2;background:#fff;color:#111}@media (prefers-color-scheme:dark){body{background:#111;color:#eee}}</style>"
            f"<h1>{rr.SITE_NAME}</h1><p>هنوز گزارشی از سیستم‌ها نرسیده است. هر سیستم پس از نصب ارسال، "
            "چند دقیقه بعد در این صفحه ظاهر می‌شود.</p></html>")


def locked_page(msg="این صفحه برای دسترسی شما باز نیست."):
    return ("<!doctype html><html lang=fa dir=rtl><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>{rr.SITE_NAME}</title><style>@font-face{{font-family:Vazirmatn;src:url(/font/vazirmatn.woff2) format('woff2');font-weight:100 900;font-display:swap}}body{{font-family:Vazirmatn,Tahoma,sans-serif;max-width:640px;margin:60px auto;padding:0 16px;"
            "line-height:2;background:#fff;color:#111}@media (prefers-color-scheme:dark){body{background:#111;color:#eee}}</style>"
            f"<h1>{rr.SITE_NAME}</h1><p>{html.escape(msg)}</p><p><a href='/'>بازگشت به گزارش</a></p></html>")


# ---------------------------------------------------------------- receiving rows
def read_body(handler):
    n = int(handler.headers.get("Content-Length") or 0)
    if n <= 0 or n > MAX_BODY:
        raise ValueError("body size")
    body = handler.rfile.read(n)
    if (handler.headers.get("Content-Encoding") or "").lower() == "gzip":
        d = zlib.decompressobj(16 + zlib.MAX_WBITS)
        body = d.decompress(body, MAX_JSON)
        if d.unconsumed_tail:
            raise ValueError("body too large")
    return json.loads(body.decode("utf-8"))


def note_push(st, nbytes, client):
    """Count what a push weighed (its compressed body), by hour for the last 48 hours: bytes, posts, and a mask of the 5-minute
    slots that had a push, so /systems can say how much each system sends a day and per run (2026-10-07). `client`: the
    version of the system's sync tool (eng.SYNC_VERSION there), absent before 2026-10-07."""
    now = datetime.now(timezone.utc)
    hk = now.strftime("%Y-%m-%dT%H")
    bh = st.get("bytes_h") or {}
    b = bh.get(hk) or [0, 0, 0]
    b[0] += int(nbytes or 0)
    b[1] += 1
    b[2] |= 1 << (now.minute // 5)
    bh[hk] = b
    cut = (now - timedelta(hours=48)).strftime("%Y-%m-%dT%H")
    st["bytes_h"] = {k: v for k, v in bh.items() if k >= cut}
    if client:
        st["client"] = str(client)[:40]


def store_excluded(system, rows, nproj, nbytes=0, client=None):
    """A system's list of left-out sessions: replace it, and file every row of the system under the right side again."""
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != 1 or not isinstance(r[0], str) or len(r[0]) > 64 for r in rows):
        raise ValueError("excluded_sessions: each row must be one session hash")
    new = {r[0] for r in rows}
    with rs.LOCK:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            before = excl_set(conn, system)
            if new != client_excl(conn, system):
                conn.execute("DELETE FROM excluded_sessions WHERE project=?", (system,))
                conn.executemany("INSERT INTO excluded_sessions VALUES (?,?)", [(system, x) for x in sorted(new)])
            union = new | cf.panel_sessions(conn, cf.load(), system)
            if union != before:
                refile(conn, system, union)
            st = json.loads((conn.execute("SELECT value FROM meta WHERE key=?", ("push:" + system,)).fetchone() or ["{}"])[0])
            st["excluded_projects"] = int(nproj or 0)
            st["excluded_sessions"] = len(new)
            note_push(st, nbytes, client)
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("push:" + system, json.dumps(st)))
            conn.execute("COMMIT")
            EXCL[system] = union
        except BaseException:
            conn.execute("ROLLBACK")
            EXCL.pop(system, None)
            raise
        finally:
            conn.close()
    with PUSH_LOCK:
        PUSH["seq"] += 1
        PUSH["snap"] = True  # every period may change: dirty them all
        PUSH["min_ts"] = "2000-01-01T00:00:00.000Z"
    return len(new)


def store_names(system, rows, nbytes=0, client=None):
    """The names a system gives its own projects (2026-10-13, row 35 of the site plan, central_sync.py --name): the report
    shows them in place of «پروژهٔ n», after any name given on /projects."""
    with rs.LOCK:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            changed = cf.store_sent_names(conn, system, rows)
            st = json.loads((conn.execute("SELECT value FROM meta WHERE key=?", ("push:" + system,)).fetchone() or ["{}"])[0])
            st["project_names"] = len(rows)
            note_push(st, nbytes, client)
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("push:" + system, json.dumps(st)))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    with PUSH_LOCK:
        PUSH["seq"] += 1
        if changed:  # a name is on every page that shows the project
            PUSH["snap"] = True
            PUSH["min_ts"] = "2000-01-01T00:00:00.000Z"
    return len(rows)


def store_projects(system, rows, nbytes=0, client=None):
    """A system's sessions with the hash of their project (2026-10-07): which sessions are one project, for the page /projects and
    the tab «پروژه‌ها». A session of a project left out on /projects is filed as left out at once."""
    with rs.LOCK:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            before = excl_set(conn, system)
            n, first = cf.store_session_projects(conn, system, rows)
            c = cf.load()
            union = client_excl(conn, system) | cf.panel_sessions(conn, c, system)
            moved = union != before
            if moved:
                refile(conn, system, union)
            st = json.loads((conn.execute("SELECT value FROM meta WHERE key=?", ("push:" + system,)).fetchone() or ["{}"])[0])
            st["session_projects"] = st.get("session_projects", 0) + n
            note_push(st, nbytes, client)
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("push:" + system, json.dumps(st)))
            conn.execute("COMMIT")
            EXCL[system] = union
        except BaseException:
            conn.execute("ROLLBACK")
            EXCL.pop(system, None)
            raise
        finally:
            conn.close()
    with PUSH_LOCK:
        PUSH["seq"] += 1
        if moved:
            PUSH["snap"] = True
            PUSH["min_ts"] = "2000-01-01T00:00:00.000Z"
        elif first and (PUSH["min_ts"] is None or first < PUSH["min_ts"]):
            PUSH["min_ts"] = first  # those responses may now belong to another project
    return n


def save_funds(form, scope=None):
    """The page /projects was posted: save it, file the projects left out there, and build every page again. A viewer of one
    system (`scope`) changes only that system's projects."""
    sy = [scope] if scope else systems()
    new = cf.apply_form(form, sy)
    with rs.LOCK:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            before = {x: excl_set(conn, x) for x in sy}
            cf.save(new)
            after = {}
            for x in sy:
                after[x] = client_excl(conn, x) | cf.panel_sessions(conn, new, x)
                if after[x] != before[x]:
                    refile(conn, x, after[x])
            conn.execute("COMMIT")
            EXCL.update(after)
        except BaseException:
            conn.execute("ROLLBACK")
            EXCL.clear()
            raise
        finally:
            conn.close()
        rs.CACHE.clear()
        rs.STATE["marks"] += 1
        rs.STATE["stamp"] = rs.settings_stamp()
    with PUSH_LOCK:
        PUSH["seq"] += 1
    rs.WAKE.set()


def save_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def account_rules():
    return (eng.load_json(RULES_FILE[0], {}) or {}).get("rules") or []


def rule_accounts():
    return {r["account"] for r in account_rules()}


def mark_api_once(conn):
    """Once per ledger (2026-10-18): give every response already stored paid from API credit its own account (eng.mark_api;
    each push does the same for the sessions it brings)."""
    if conn.execute("SELECT 1 FROM meta WHERE key='api_v1'").fetchone():
        return None
    conn.execute("BEGIN IMMEDIATE")
    try:
        n = eng.mark_api(conn, keep=rule_accounts())
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('api_v1', ?)", (datetime.now().strftime(eng.FMT),))
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    return n


def rule_span(r):
    """A rule's [from, to) as the ledger writes times (UTC, microseconds)."""
    return tuple(eng.to_utc_str(datetime.strptime(r[k], "%Y-%m-%d %H:%M:%S")) for k in ("from", "to"))


def apply_account_rules(conn, system=None, tables=RULE_TABLES, rules=None):
    """Give the rows of each rule's system and span the rule's account (a system's left-out rows too). Returns the rows changed."""
    n = 0
    for r in account_rules() if rules is None else rules:
        if system is not None and r["system"] != system:
            continue
        a, b = rule_span(r)
        for t in tables:
            n += conn.execute(f"UPDATE {t} SET account=? WHERE (project=? OR project=?) AND ts>=? AND ts<? AND account IS NOT ?",
                              (r["account"], r["system"], r["system"] + MARK, a, b, r["account"])).rowcount
    return n


def store(system, table, rows, nbytes=0, client=None):
    cols, conflict, has_project = TABLES[table]
    names = [c.strip() for c in cols.split(",")]
    n = len(names)
    if isinstance(rows, list) and names[-1] == "account":
        rows = [r + [None] if isinstance(r, list) and len(r) == n - 1 else r for r in rows]  # a sync tool older than accounts
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != n for r in rows):
        raise ValueError(f"{table}: each row must have {n} values")
    for r in rows:
        for v in r:
            if not (v is None or isinstance(v, (int, float, str))) or (isinstance(v, str) and len(v) > 200_000):
                raise ValueError(f"{table}: bad value")
    ti = TS_COL.get(table)
    mts = min((r[ti] for r in rows if r[ti]), default=None) if ti is not None else None
    with rs.LOCK:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            ensure_schema(conn)
            ex = excl_set(conn, system)
            si = names.index("session") if "session" in names else None
            proj = (lambda r: system + MARK if si is not None and r[si] in ex else system)
            if table == "responses":
                sql, data = eng.UPSERT, [(r[0], r[1], proj(r), *r[2:]) for r in rows]
            else:
                allc = names + (["project"] if has_project else [])
                if conflict.startswith("ON CONFLICT"):
                    sql = f"INSERT INTO {table} ({', '.join(allc)}) VALUES ({','.join('?' * len(allc))}) {conflict}"
                else:
                    sql = f"INSERT {conflict} INTO {table} ({', '.join(allc)}) VALUES ({','.join('?' * len(allc))})"
                data = [tuple(r) + ((proj(r),) if has_project else ()) for r in rows]
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(sql, data)
            if table == "responses":  # usage paid from API credit gets its own account, whatever the system sent
                eng.mark_api(conn, {r[si] for r in rows}, keep=rule_accounts())
            if table in RULE_TABLES:  # a resent row brings back the account the system knew; the owner's rule wins
                apply_account_rules(conn, system, (table,))
            st = json.loads((conn.execute("SELECT value FROM meta WHERE key=?", ("push:" + system,)).fetchone() or ["{}"])[0])
            st["last_push_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            st[table] = st.get(table, 0) + len(rows)
            note_push(st, nbytes, client)
            if table == "usage_snapshots" and rows:  # which system sent the newest official number
                st["last_snapshot_ms"] = max([st.get("last_snapshot_ms") or 0] + [r[0] for r in rows if isinstance(r[0], int)])
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("push:" + system, json.dumps(st)))
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
    with PUSH_LOCK:
        PUSH["seq"] += 1
        if mts and (PUSH["min_ts"] is None or mts < PUSH["min_ts"]):
            PUSH["min_ts"] = mts
        if table in ("usage_snapshots", "plan_history"):
            PUSH["snap"] = True
    return len(rows)


def push_status():
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        return {r[0][5:]: json.loads(r[1]) for r in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'push:%'")}
    finally:
        conn.close()


# ---------------------------------------------------------------- «وضعیت سیستم‌ها» (/systems)
ACTIVE_MIN = 15        # a system sends every 5 minutes; after three missed runs it is no longer «فعال»
QUIET_MIN = 24 * 60    # up to a day without contact: switched off or asleep; after that: «قطع»
SYS_STATE = {"ok": ("●", "فعال", "ok"), "quiet": ("◐", "ساکت", "warn"), "off": ("✕", "قطع", "crit"),
             "never": ("○", "هنوز وصل نشده", "neutral"), "revoked": ("○", "کلیدش باطل شده", "neutral")}


def _utc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def _loc(t):
    return t.astimezone().replace(tzinfo=None)


def ago(minutes):
    m = int(max(minutes, 0))
    if m < 1:
        return "همین حالا"
    if m < 60:
        return f"{rr.fa(m)} دقیقه پیش"
    h, m = divmod(m, 60)
    if h < 24:
        return f"{rr.fa(h)} ساعت" + (f" و {rr.fa(m)} دقیقه" if m else "") + " پیش"
    d, h = divmod(h, 24)
    return f"{rr.fa(d)} روز" + (f" و {rr.fa(h)} ساعت" if h else "") + " پیش"


def systems_status(now_utc=None):
    """What /systems shows: every system named in keys.json or in the ledger, with its last push (meta push:<system>), its
    first and last response, and its responses in the current Claude window; plus the newest official number."""
    now_utc = now_utc or datetime.now(timezone.utc)
    pushes = push_status()
    live = central_live()
    win = None
    if live and live.get("window_end"):
        we = _utc(live["window_end"])
        while we <= now_utc:
            we += timedelta(days=7)
        win = (we - timedelta(days=7), we)
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        rows = conn.execute("SELECT project, COUNT(*), COUNT(DISTINCT session), MIN(ts), MAX(ts) FROM responses GROUP BY project").fetchall()
        in_win = dict(conn.execute("SELECT project, COUNT(*) FROM responses WHERE ts>=? GROUP BY project",
                                   (win[0].strftime("%Y-%m-%dT%H:%M:%S"),)).fetchall()) if win else {}
        by_acct = conn.execute("SELECT project, account, MIN(ts), MAX(ts) FROM responses GROUP BY project, account").fetchall()
        anames = eng.account_names(conn)
        since_q = lambda projs, a, after: conn.execute(
            f"SELECT MIN(ts) FROM responses WHERE project IN ({','.join('?' * len(projs))}) AND account IS ? AND ts>?", (*projs, a, after)).fetchone()[0]
        accts = {}  # system -> (account, since, name); the account of its newest response, since its last change
        per = {}
        for proj, a, lo, hi in by_acct:
            per.setdefault(proj[:-len(MARK)] if proj.endswith(MARK) else proj, []).append((a, lo, hi))
        for name, xs in per.items():
            a, lo, hi = max(xs, key=lambda x: x[2])
            other = max((x[2] for x in xs if x[0] != a), default=None)
            since = since_q([name, name + MARK], a, other) if other else lo
            accts[name] = (a, since, anames.get(a) if a else None, len({x[0] for x in xs}))
    finally:
        conn.close()
    sy = {}

    def entry(name):
        return sy.setdefault(name, {"name": name, "responses": 0, "sessions": 0, "first": None, "last": None, "in_window": 0,
                                    "excluded_responses": 0, "push": None, "excluded_projects": 0, "registered": False,
                                    "last_snapshot_ms": None, "bytes_24": 0, "posts_24": 0, "runs_24": 0, "client": None,
                                    "account": None})
    for proj, n, ns, a, b in rows:
        hidden = proj.endswith(MARK)
        e = entry(proj[:-len(MARK)] if hidden else proj)
        e["responses"] += n
        e["sessions"] += ns
        e["first"] = min(x for x in (e["first"], a) if x)
        e["last"] = max(x for x in (e["last"], b) if x)
        if hidden:
            e["excluded_responses"] += n
        else:
            e["in_window"] += in_win.get(proj, 0)
    for name in load_keys()["systems"].values():
        entry(name)["registered"] = True
    for name, acc in accts.items():
        entry(name)["account"] = acc
    fc = cf.load()
    for name, st in pushes.items():
        e = entry(name)
        e["push"] = st.get("last_push_utc")
        e["excluded_projects"] = (st.get("excluded_projects") or 0) + len(cf.panel_excluded(fc, name))
        e["last_snapshot_ms"] = st.get("last_snapshot_ms")
        e["client"] = st.get("client")
        cut = (now_utc - timedelta(hours=24)).strftime("%Y-%m-%dT%H")
        for hk, (nb, npost, mask) in (st.get("bytes_h") or {}).items():
            if hk > cut:  # the last 24 whole and partial hours
                e["bytes_24"] += nb
                e["posts_24"] += npost
                e["runs_24"] += bin(mask).count("1")
    for e in sy.values():
        pt = _utc(e["push"])
        e["push_min"] = (now_utc - pt).total_seconds() / 60 if pt else None
        e["last_min"] = (now_utc - _utc(e["last"])).total_seconds() / 60 if e["last"] else None
        e["state"] = ("revoked" if not e["registered"] else "never" if pt is None else "ok" if e["push_min"] <= ACTIVE_MIN
                      else "quiet" if e["push_min"] <= QUIET_MIN else "off")
    order = {"ok": 0, "quiet": 1, "off": 2, "never": 3, "revoked": 4}
    out = sorted(sy.values(), key=lambda e: (order[e["state"]], e["name"].lower()))
    snap_from = next((e["name"] for e in out if live and e["last_snapshot_ms"] == live["fetched_ms"]), None)
    built = [e["built"] for k, e in list(rs.CACHE.items()) if k[1] == 0 and e.get("current")]
    return {"now": now_utc, "systems": out, "live": live, "snap_from": snap_from, "window": win, "built": max(built) if built else None}


SYS_CSS = """<style>
:root{--page:#f5f6f8;--surface:#ffffff;--ink:#14171c;--ink2:#3d4450;--muted:#646b77;--border:#e1e4e9;
 --ok:#17703a;--ok-bg:#e5f3ea;--warn:#8a5a00;--warn-bg:#fdf1d3;--crit:#a8231a;--crit-bg:#fbe9e7;--neutral:#545b66;--neutral-bg:#eceef1}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){--page:#111317;--surface:#1a1d23;--ink:#eceef2;--ink2:#c3c8d1;
 --muted:#9198a3;--border:#2c3038;--ok:#6fd08f;--ok-bg:#16301f;--warn:#f0c062;--warn-bg:#352a10;--crit:#f2867c;--crit-bg:#3a1a17;--neutral:#aab0ba;--neutral-bg:#252931}}
:root[data-theme="dark"]{--page:#111317;--surface:#1a1d23;--ink:#eceef2;--ink2:#c3c8d1;--muted:#9198a3;--border:#2c3038;--ok:#6fd08f;--ok-bg:#16301f;
 --warn:#f0c062;--warn-bg:#352a10;--crit:#f2867c;--crit-bg:#3a1a17;--neutral:#aab0ba;--neutral-bg:#252931}
*{box-sizing:border-box}
body{margin:0;background:var(--page);color:var(--ink);font-family:Vazirmatn,Tahoma,sans-serif;line-height:1.8;font-size:15.5px}
.wrap{max-width:1240px;margin:0 auto;padding:22px 16px 48px}
h1{font-size:1.45rem;margin:0 0 2px}
.sub{color:var(--muted);margin:0 0 16px;font-size:.92rem}
.verdict{background:var(--surface);border:1px solid var(--border);border-inline-start:5px solid var(--b);border-radius:12px;padding:12px 18px;margin:0 0 18px}
.verdict p{margin:0}.verdict p+p{margin-top:4px;color:var(--ink2);font-size:.95rem}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(230px,1fr));gap:12px;margin:0 0 18px}
.tile{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:12px 16px}
.tl{color:var(--muted);font-size:.85rem}.tv{font-size:1.35rem;font-weight:800;margin:2px 0}.ts{color:var(--ink2);font-size:.86rem}
section{background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:16px 18px;margin:0 0 18px}
h2{font-size:1.1rem;margin:0 0 8px}
table{width:100%;border-collapse:collapse;font-size:.93rem}
th{color:var(--muted);font-weight:600;font-size:.82rem;text-align:start;padding:6px 8px;border-bottom:1px solid var(--border)}
td{padding:10px 8px;border-bottom:1px solid var(--border);vertical-align:top}
tr:last-child td{border-bottom:0}
td.n{font-variant-numeric:tabular-nums;white-space:nowrap}
.nm{font-weight:800;font-size:1.02rem;margin-inline-end:8px}
.rel{display:block;color:var(--muted);font-size:.82rem}
.badge{display:inline-flex;gap:5px;align-items:center;border-radius:999px;padding:1px 10px;font-size:.82rem;font-weight:700;white-space:nowrap;color:var(--c);background:var(--bg)}
.ok{--c:var(--ok);--bg:var(--ok-bg)}.warn{--c:var(--warn);--bg:var(--warn-bg)}.crit{--c:var(--crit);--bg:var(--crit-bg)}.neutral{--c:var(--neutral);--bg:var(--neutral-bg)}
.none{color:var(--muted)}
ul.notes{margin:0;padding-inline-start:20px;color:var(--ink2);font-size:.92rem}ul.notes li{margin:4px 0}
bdi.lat{unicode-bidi:isolate}
code{font-family:Consolas,monospace;direction:ltr;unicode-bidi:isolate;font-size:.86em;background:var(--neutral-bg);padding:0 5px;border-radius:4px}
@media (max-width:760px){
 thead{display:none}table,tbody,tr,td{display:block;width:100%}
 tr{border-bottom:1px solid var(--border);padding:8px 0}tr:last-child{border-bottom:0}
 td,tr:last-child td{border:0;padding:3px 0;display:flex;gap:12px;justify-content:space-between;align-items:baseline}
 td::before{content:attr(data-label);color:var(--muted);font-size:.82rem;flex:none}
 td.first{justify-content:flex-start;align-items:center;padding-bottom:6px}td.first::before{content:none}
 td .v{text-align:end}
}
</style>"""

SYS_JS = """<script>
(function(){
 function f(x){return String(x).replace(/[0-9]/g,function(d){return "۰۱۲۳۴۵۶۷۸۹"[d]})}
 function ago(ms){var m=Math.floor((Date.now()-ms)/60000);if(m<1)return "همین حالا";
  if(m<60)return f(m)+" دقیقه پیش";var h=Math.floor(m/60);m%=60;
  if(h<24)return f(h)+" ساعت"+(m?" و "+f(m)+" دقیقه":"")+" پیش";var d=Math.floor(h/24);h%=24;
  return f(d)+" روز"+(h?" و "+f(h)+" ساعت":"")+" پیش"}
 setInterval(function(){document.querySelectorAll("[data-t]").forEach(function(e){e.textContent=ago(+e.dataset.t)})},20000);
 var at=Date.now();
 setInterval(function(){if(!document.hidden&&Date.now()-at>60000)location.reload()},5000);
})();
</script>"""


def size(n):
    """'۱٫۲ مگابایت': a byte count in Persian, one decimal from kilobytes up."""
    n = float(n or 0)
    if n < 1024:
        return f"{rr.fa(n, 0)} بایت"
    if n < 1024 * 1024:
        return f"{rr.fa(n / 1024, 1 if n < 100 * 1024 else 0)} کیلوبایت"
    if n < 1024 ** 3:
        return f"{rr.fa(n / 1024 / 1024, 1)} مگابایت"
    return f"{rr.fa(n / 1024 ** 3, 2)} گیگابایت"


def systems_page(now_utc=None):
    S = systems_status(now_utc)
    now = S["now"]
    esc, fa = rr.esc, rr.fa

    def rel(t):
        return f'<span data-t="{int(t.timestamp() * 1000)}">{ago((now - t).total_seconds() / 60)}</span>'

    def at(t):
        return f"{rr.jdm(_loc(t))}، ساعت {rr.hm(_loc(t))}"

    def when(utc_s):
        t = _utc(utc_s)
        if not t:
            return '<span class="none">—</span>'
        return f'{at(t)}<span class="rel" data-t="{int(t.timestamp() * 1000)}">{ago((now - t).total_seconds() / 60)}</span>'

    def nm(e):
        return f'<bdi class="lat">{esc(e["name"])}</bdi>'

    sy = S["systems"]
    reg = [e for e in sy if e["registered"]]
    ok = [e for e in reg if e["state"] == "ok"]
    lines = []
    for e in reg:
        if e["state"] == "quiet":
            lines.append(f"سیستم {nm(e)} ساکت است: آخرین تماسش {ago(e['push_min'])} بود. معمولاً یعنی آن رایانه خاموش یا در خواب است؛ "
                         "با روشن شدنش، مصرف همین فاصله هم فرستاده می‌شود.")
        elif e["state"] == "off":
            lines.append(f"سیستم {nm(e)} بیش از یک روز است که چیزی نفرستاده است (آخرین تماس {ago(e['push_min'])}). ارسال خودکار آن سیستم باید بررسی شود.")
        elif e["state"] == "never":
            lines.append(f"سیستم {nm(e)} کلید دارد، ولی هنوز هیچ داده‌ای نفرستاده است.")
    stale = [e for e in reg if e["state"] in ("ok", "quiet") and (e["client"] or "") < eng.SYNC_VERSION]
    if stale:
        lines.append(("سیستم " if len(stale) == 1 else "سیستم‌های ") + " و ".join(nm(e) for e in stale) + (" نسخهٔ کهنهٔ ابزار ارسال را دارد" if len(stale) == 1 else " نسخهٔ کهنهٔ ابزار ارسال را دارند")
                     + "؛ کار می‌کند، ولی بهبودهای تازه تا یک بار در پوشهٔ ابزار <code>git pull</code> زده نشود به آن نمی‌رسد. "
                     "نسخه‌های پیش از ۲۶ آذر ۱۴۰۵ عدد رسمی و نشست‌های ابری را با ورود Claude Code از Anthropic می‌گرفتند، که خلاف شرایط Anthropic است؛ "
                     "به‌روز کردن این سیستم‌ها مهم است.")
    if not reg:
        head, band = "هنوز هیچ سیستمی به این سامانه وصل نشده است.", "neutral"
    elif len(ok) == len(reg):
        head = (f"همهٔ {fa(len(reg))} سیستم فعال‌اند: هر کدام در {fa(ACTIVE_MIN)} دقیقهٔ گذشته داده فرستاده است."
                if len(reg) > 1 else f"تنها سیستم وصل‌شده فعال است و در {fa(ACTIVE_MIN)} دقیقهٔ گذشته داده فرستاده است.")
        band = "ok"
    else:
        head = f"{fa(len(ok))} سیستم از {fa(len(reg))} فعال است."
        band = "crit" if any(e["state"] == "off" for e in reg) else "warn"
    verdict = f'<div class="verdict" style="--b:var(--{band})"><p><b>{head}</b></p>' + "".join(f"<p>{x}</p>" for x in lines) + "</div>"

    def tile(label, value, sub):
        return f'<div class="tile"><div class="tl">{label}</div><div class="tv">{value}</div><div class="ts">{sub}</div></div>'
    tiles = ""
    # how long the push sizes have been measured (since 2026-10-07): the day and month figures are scaled up from that
    keys_h = [hk for st in push_status().values() for hk in (st.get("bytes_h") or {})]
    cov_h = 24.0
    if keys_h:
        first = datetime.strptime(min(keys_h), "%Y-%m-%dT%H").replace(tzinfo=timezone.utc)
        cov_h = min(24.0, max((now - first).total_seconds() / 3600, 0.25))
    lp = max((e for e in sy if e["push"]), key=lambda e: e["push"], default=None)
    if lp:
        t = _utc(lp["push"])
        tiles += tile("آخرین دریافت سامانه", rel(t), f"از {nm(lp)}، {at(t)}")
    lu = max((e for e in sy if e["last"]), key=lambda e: e["last"], default=None)
    if lu:
        t = _utc(lu["last"])
        tiles += tile("تازه‌ترین مصرف ثبت‌شده", rel(t), f"آخرین پاسخ Claude Code، روی {nm(lu)}، {at(t)}")
    lv = S["live"]
    if lv:
        t = datetime.fromtimestamp(lv["fetched_ms"] / 1000, timezone.utc)
        cur = bool(S["window"]) and _utc(lv["window_end"]) >= S["window"][1] - timedelta(minutes=5)
        frm = f"، از {nm({'name': S['snap_from']})}" if S["snap_from"] else ""
        tiles += tile("آخرین عدد رسمی Claude", f"{fa(lv['percent'] or 0)}٪",
                      f"{at(t)}{frm}، {rel(t)}" + ("" if cur else "؛ مربوط به پنجرهٔ هفتگی پیشین است و برای پنجرهٔ جاری هنوز عددی نرسیده است"))
    if S["built"]:
        tiles += tile("ساخت گزارش جاری", rel(datetime.fromtimestamp(S["built"], timezone.utc)),
                      "صفحهٔ گزارش پس از هر دریافت تازه، در چند دقیقه دوباره ساخته می‌شود")
    tb = sum(e["bytes_24"] for e in sy)
    if keys_h and cov_h < 1:  # too short to scale up to a day: say what has come so far
        tiles += tile("حجم دریافت", size(tb), f"از همهٔ سیستم‌ها در {fa(cov_h * 60, 0)} دقیقهٔ گذشته؛ برآورد روزانه پس از یک ساعت اندازه‌گیری می‌آید")
    elif keys_h:
        per_day = tb * 24 / cov_h
        tiles += tile("حجم دریافت روزانه (برآورد)", size(per_day),
                      f"از همهٔ سیستم‌ها؛ حدود {size(per_day * 30)} در ماه"
                      + ("" if cov_h >= 24 else f"؛ از {fa(cov_h, 1)} ساعت اندازه‌گیری‌شده"))

    def vol(e):
        if not e["posts_24"]:
            return '<span class="none">—</span>'
        per_run = f'<span class="rel">حدود {size(e["bytes_24"] / max(e["runs_24"], 1))} در هر ارسال</span>'
        if cov_h < 1:
            return f'{size(e["bytes_24"])}<span class="rel">در {fa(cov_h * 60, 0)} دقیقهٔ گذشته</span>{per_run}'
        return f'{size(e["bytes_24"] * 24 / cov_h)}{per_run}'

    def ver(e):
        if not e["registered"] or e["state"] == "never":
            return '<span class="none">—</span>'
        if not e["client"]:
            return '<span class="badge warn">کهنه</span><span class="rel">پیش از ۱۵ مهر ۱۴۰۵؛ git pull لازم است</span>'
        if e["client"] < eng.SYNC_VERSION:
            return f'<span class="badge warn">کهنه</span><span class="rel">git pull لازم است</span>'
        return '<span class="badge ok">به‌روز</span>'

    def acct(e):
        if not e["account"]:
            return '<span class="none">—</span>'
        a, since, name, n = e["account"]
        if not a:  # every row of this system came from a sync tool older than accounts
            return '<span class="none">نامشخص</span><span class="rel">ابزار ارسالش کهنه است</span>'
        t = _utc(since) if since else None
        return f'{esc(name)}' + (f'<span class="rel">از {at(t)}</span>' if t and n > 1 else "")

    win = S["window"]
    wl = f" (از {rr.jdm(_loc(win[0]))}، {rr.hm(_loc(win[0]))})" if win else ""
    rows = ""
    for e in sy:
        ic, lab, cls = SYS_STATE[e["state"]]
        inw = ((f"{fa(e['in_window'])} پاسخ" if e["in_window"] else '<span class="none">مصرفی ندارد</span>')
               if e["responses"] else '<span class="none">—</span>')
        ex = ((f"{fa(e['excluded_projects'])} پروژه" + (f'<span class="rel">{fa(e["excluded_responses"])} پاسخ</span>' if e["excluded_responses"] else ""))
              if e["excluded_projects"] else '<span class="none">ندارد</span>')
        first = _loc(_utc(e["first"])) if e["first"] else None
        fy = f"{rr.jdm(first)} {fa(rr.g2j(first.year, first.month, first.day)[0], 0, False)}" if first else "—"
        rows += (f'<tr><td class="first"><span class="nm">{nm(e)}</span><span class="badge {cls}">{ic} {lab}</span></td>'
                 f'<td data-label="حساب"><span class="v">{acct(e)}</span></td>'
                 f'<td data-label="آخرین تماس"><span class="v">{when(e["push"])}</span></td>'
                 f'<td data-label="آخرین مصرف Claude Code"><span class="v">{when(e["last"])}</span></td>'
                 f'<td class="n" data-label="در پنجرهٔ جاری"><span class="v">{inw}</span></td>'
                 f'<td class="n" data-label="داده از"><span class="v">{fy}</span></td>'
                 f'<td class="n" data-label="پاسخ‌ها"><span class="v">{fa(e["responses"]) if e["responses"] else "—"}</span></td>'
                 f'<td class="n" data-label="نشست‌ها"><span class="v">{fa(e["sessions"]) if e["sessions"] else "—"}</span></td>'
                 f'<td class="n" data-label="پروژهٔ کنارگذاشته"><span class="v">{ex}</span></td>'
                 f'<td class="n" data-label="حجم ارسال روزانه"><span class="v">{vol(e)}</span></td>'
                 f'<td data-label="نسخهٔ ابزار"><span class="v">{ver(e)}</span></td></tr>')
    table = (f'<section><h2>سیستم‌ها</h2><table><thead><tr><th>سیستم</th><th>حساب</th><th>آخرین تماس</th><th>آخرین مصرف Claude Code</th>'
             f'<th>در پنجرهٔ جاری{wl}</th><th>داده از</th><th>پاسخ‌ها</th><th>نشست‌ها</th><th>پروژهٔ کنارگذاشته</th><th>حجم ارسال روزانه</th><th>نسخهٔ ابزار</th></tr></thead>'
             f'<tbody>{rows}</tbody></table></section>')
    notes = ('<section><h2>این ستون‌ها چه می‌گویند</h2><ul class="notes">'
             '<li><b>حساب</b> حساب Claude است که سیستم آخرین پاسخش را با آن گرفته است، با نامی که در سامانه دارد. '
             'هر حساب سقف هفتگی، عدد رسمی و پیش‌بینی خودش را دارد و گزارش هر حساب جداست؛ حساب را در نوار بالای گزارش انتخاب کنید. '
             'اگر سیستمی با بیش از یک حساب کار کرده باشد، زمان آغاز حساب کنونی‌اش هم آمده است. «نامشخص» یعنی ابزار ارسال آن سیستم '
             'کهنه‌تر از آن است که حساب را بفرستد.</li>'
             '<li><b>آخرین تماس</b> زمانی است که سیستم آخرین بار به سامانه داده فرستاد. هر سیستم روشن هر ۵ دقیقه می‌فرستد، حتی وقتی مصرف تازه‌ای ندارد. '
             f'تا {fa(ACTIVE_MIN)} دقیقه پس از آن «فعال» است، تا یک روز «ساکت» (معمولاً خاموش یا در خواب)، و پس از آن «قطع».</li>'
             '<li><b>آخرین مصرف Claude Code</b> زمان آخرین پاسخی است که Claude Code روی آن سیستم گرفته است. سیستم فعال ممکن است ساعت‌ها مصرف نداشته باشد: '
             'روشن است و می‌فرستد، ولی کسی روی آن با Claude Code کار نکرده است.</li>'
             '<li><b>در پنجرهٔ جاری</b> شمار پاسخ‌های سیستم از آغاز پنجرهٔ هفتگی کنونی Claude است. سیستمی که در این پنجره مصرفی ندارد، '
             'در بخش «سهم سیستم‌ها» با مصرف صفر و عدد هفتهٔ قبلش می‌آید.</li>'
             '<li><b>آخرین عدد رسمی Claude</b> درصد سقف هفتگی است که Claude Code یکی از سیستم‌ها آخرین بار از Anthropic گرفته و فرستاده است. '
             'برآورد گزارش از همین عدد و مصرف پس از آن ساخته می‌شود.</li>'
             '<li><b>حجم ارسال روزانه</b> اندازهٔ فشردهٔ داده‌ای است که هر سیستم در یک روز به سامانه می‌فرستد، از روی ارسال‌های ۲۴ ساعت گذشته '
             '(برای روزی که کامل اندازه‌گیری نشده، به یک روز کامل برگردانده شده است). سربار HTTPS چند درصد به آن می‌افزاید. '
             'سیستمی که بیشتر روشن است یا بیشتر کار می‌کند، بیشتر می‌فرستد.</li>'
             '<li><b>نسخهٔ ابزار</b> نسخهٔ ابزار ارسال روی هر سیستم است. «کهنه» یعنی بهبودهای تازهٔ ابزار هنوز به آن سیستم نرسیده است؛ '
             'در پوشهٔ ابزار روی همان سیستم یک بار دستور <code>git pull</code> زده شود، از نوبت بعدی ارسال اثر می‌کند.</li>'
             '<li>زمان‌ها به وقت تهران است. این صفحه تا وقتی باز است، هر دقیقه خودش را تازه می‌کند.</li></ul></section>')
    nav = rs.NAV_CSS + rs.site_bar(site_links("/systems"))  # row 33 of the site plan: the site line in place of «بازگشت»
    ln = _loc(now)
    return ("<!doctype html><html lang=fa dir=rtl><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>وضعیت سیستم‌ها | {rr.SITE_NAME}</title>{rr.font_css(rs.FONT_URL)}{SYS_CSS}</head><body><div class=wrap>{nav}"
            f'<h1>وضعیت سیستم‌ها</h1><p class="sub">هر سیستم کی آخرین بار به سامانه رسید، و دادهٔ سامانه تا چه زمانی است. {rr.jfull(ln)}، ساعت {rr.hm(ln)}</p>'
            f'{verdict}<div class="tiles">{tiles}</div>{table}{notes}</div>{SYS_JS}</body></html>')


def funds_page(params, scope=None, gerr=None):
    """«نام‌گذاری پروژه‌ها» (/projects; /funds until 2026-10-09): every system's projects for the owner, one system's for a
    viewer who may name it (2026-10-08)."""
    msg = "saved" if params.get("saved") else None
    nav = rs.NAV_CSS + rs.site_bar(site_links("/projects"))
    top = "" if scope else groups_form(gerr, params.get("gsaved"))
    R = resolver()
    gnum = {(sy, p): (g, n) for (g, sy, p), n in R.galias.items() if g in R.groups and sy in R.groups[g]}
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        return cf.panel_page(conn, ([scope] if scope in systems() else []) if scope else systems(), datetime.now(), SYS_CSS, nav, msg, scope,
                             top=top, gnum=gnum)
    finally:
        conn.close()


GROUPS_CSS = """<style>
.gp .grow{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;padding:10px 0;border-top:1px solid var(--border)}
.gp .grow:first-of-type{border-top:0}
.gp .gn{width:11em;max-width:100%;direction:ltr;text-align:left}
.gp .gms{display:flex;flex-wrap:wrap;gap:6px 16px}
.gp label{display:inline-flex;gap:5px;align-items:center;white-space:nowrap}
.gp .lat{direction:ltr;unicode-bidi:isolate}
.gp .gsave{margin-top:10px}
.gp .gsave button{font:inherit;font-weight:700;padding:7px 20px;border-radius:9px;border:0;background:#1d4f91;color:#fff;cursor:pointer}
</style>"""


def groups_form(err=None, saved=None):
    """The owner's «گروه سیستم‌ها» on /projects (2026-11-19): one row per group, a name and a box per system, and an empty row
    for a new group; a form of its own, so saving it leaves the projects' unsaved edits alone and the other way round."""
    esc = html.escape
    G = load_groups()
    names = all_system_names()
    rows = list(G.items()) + [("", [])]
    body = ""
    for i, (g, ms) in enumerate(rows):
        boxes = "".join(f'<label><input type="checkbox" name="gm_{i}_{k}" value="{esc(n)}"{" checked" if n in ms else ""}>'
                        f'<span class="lat">{esc(n)}</span></label>' for k, n in enumerate(names))
        body += (f'<div class="grow"><input type="text" class="gn" name="gname_{i}" value="{esc(g)}" maxlength="32" '
                 f'placeholder="{"نام گروه تازه" if not g else ""}" aria-label="نام گروه"><span class="gms">{boxes}</span></div>')
    note = ""
    if err:
        note = f'<div class="fp-msg err">{esc(err)}</div>'
    elif saved:
        note = '<div class="fp-msg ok">گروه‌ها ذخیره شد. صفحه‌های گزارش با آن‌ها از نو ساخته می‌شوند؛ نخستین بار چند ثانیه طول می‌کشد.</div>'
    now = ("اکنون: " + "؛ ".join(f'<bdi dir="ltr" class="lat">{esc(g)} = {esc(" + ".join(ms))}</bdi>' for g, ms in G.items()) + "."
           ) if G else "اکنون هیچ گروهی ساخته نشده است."
    return (f'{GROUPS_CSS}<section class="gp" id="groups"><h2>گروه سیستم‌ها</h2>{note}'
            '<p class="hint">چند سیستم را می‌توان در همهٔ گزارش‌ها یک سیستم دید. نام گروه در زبانهٔ سیستم‌ها، مسیرها، جدول‌ها، سهم‌ها و فهرست «سیستم» '
            'جای سیستم‌هایش را می‌گیرد و پروژه‌های بی‌نام آن «گروه · پروژهٔ n» می‌شوند؛ سقف، برآورد و پیش‌بینی همان حساب است. '
            'دفتر ثبت دست نمی‌خورد: با خالی کردن نام گروه و ذخیره، همه‌چیز مثل پیش می‌شود. بیننده‌ای که فقط یک سیستم را می‌بیند، همچنان فقط همان را می‌بیند. '
            f'هر گروه دست‌کم دو سیستم دارد و هر سیستم فقط در یک گروه است. {now}</p>'
            f'<form method="post" action="/projects"><input type="hidden" name="do" value="groups">{body}'
            '<div class="gsave"><button type="submit">ذخیرهٔ گروه‌ها</button></div></form></section>')


def costs_months(a):
    """(billing_months of account `a` (None: the default) as the page's viewer sees it, the one system they are limited to or
    None). Systems in a group are counted as the group, unless the viewer sees one member only; a system's left-out rows
    count toward it."""
    scope = getattr(ROLE, "scope", None)
    mo = member_of() if grouped(scope) else {}
    key_of = lambda p: (lambda b: mo.get(b, b))(p[:-len(MARK)] if p.endswith(MARK) else p)
    s = eng.load_settings()
    rs.set_account(s, a)
    st = central_settings_stamp()
    ckey = (a, tuple(sorted(mo.items())))

    def compute():
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            return eng.billing_months(conn, datetime.now(), central_live(), s, eng.Pricer(eng.load_prices()), key_of)
        finally:
            conn.close()
    return cc.months_of(compute, ckey, st, rs.ONE), scope  # one heavy build at a time, as the report pages


def costs_page(params, err=None, form=None):
    a = rs.chosen_account(params)
    res, scope = costs_months(a)
    v = rs.accounts()
    accts = ([dict(x, href="/costs" + ("" if x["id"] == v["default"] else "?a=" + urllib.parse.quote(x["id"]))) for x in v["accounts"]]
             if len(v["ids"]) > 1 else [])
    nav = rs.NAV_CSS + rs.site_bar(site_links("/costs"))
    return cc.page(cc.view(res, scope), SYS_CSS, nav, owner=getattr(ROLE, "v", None) == "owner", scope=scope, account=a,
                   accounts=accts, current=a or v["default"], saved=bool(params.get("saved")), err=err, form=form)


def all_system_names():
    return sorted(set(systems()) | set(load_keys()["systems"].values()))


def access_who(role, scope):
    """How much of /access a person sees (central_access.access_page): "owner", "scoped" (a viewer of one system), "viewer"."""
    return "owner" if role == "owner" else "scoped" if scope else "viewer"


def access_page(params, user, via, base, role="owner", scope=None):
    who = access_who(role, scope)
    k = load_keys()
    pushes = push_status()
    by = {n: x for x, n in k["systems"].items()}
    names = all_system_names() if who == "owner" else [scope] if who == "scoped" else []
    S = [{"name": n, "key": by.get(n), "last": _utc((pushes.get(n) or {}).get("last_push_utc"))} for n in names]
    nav = rs.NAV_CSS + rs.site_bar(site_links("/access"))
    return ca.access_page(SYS_CSS, nav, user, via, S, len(k["owner"]) + len(k["share"]), base, ago, ca.take_flash(params.get("m")),
                          who=who, scope=scope)


def safe_next(n):
    """Where to go after signing in: a path on this site only."""
    n = n or "/"
    if not n.startswith("/") or n.startswith("//") or "\\" in n or any(c in n for c in "\r\n") or n.startswith(("/login", "/logout")):
        return "/"
    return n


PAGES = ("/", "/index.html", "/download", "/status", "/systems", "/projects", "/funds", "/access", "/costs")


SYSPOP_CSS = """<style>
.sysw{position:relative;display:inline-flex}
.syspop{position:absolute;top:100%;inset-inline-start:0;padding-top:8px;z-index:1000;display:none;min-width:250px}
.sysw:hover .syspop,.sysw:focus-within .syspop{display:block}
.syspop .card{--sp-bg:#ffffff;--sp-ink:#14171c;--sp-mut:#646b77;--sp-line:#e6e8ec;background:var(--sp-bg);color:var(--sp-ink);border-radius:12px;
 box-shadow:0 10px 30px rgba(10,20,40,.28),0 0 0 1px rgba(10,20,40,.06);padding:10px 12px 8px;font-size:.88rem;line-height:1.7;position:relative}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .syspop .card{--sp-bg:#1f232a;--sp-ink:#eceef2;--sp-mut:#9aa1ac;--sp-line:#30353e}}
:root[data-theme="dark"] .syspop .card{--sp-bg:#1f232a;--sp-ink:#eceef2;--sp-mut:#9aa1ac;--sp-line:#30353e}
.syspop .card::before{content:"";position:absolute;top:-6px;inset-inline-start:22px;width:12px;height:12px;background:var(--sp-bg);transform:rotate(45deg);
 box-shadow:-1px -1px 0 rgba(10,20,40,.06)}
.syspop .hd{font-weight:700;color:var(--sp-mut);font-size:.8rem;margin-bottom:4px}
.syspop .r{display:flex;align-items:center;gap:8px;padding:4px 0;border-top:1px solid var(--sp-line);white-space:nowrap}
.syspop .r:first-of-type{border-top:0}
.syspop .d{width:9px;height:9px;border-radius:50%;flex:none}
.syspop .d.ok{background:#2fae5f}.syspop .d.warn{background:#e0a31c}.syspop .d.crit{background:#d6453a}.syspop .d.neutral{background:#9aa1ac}
.syspop .n{font-weight:700;direction:ltr;unicode-bidi:isolate}
.syspop .t{margin-inline-start:auto;color:var(--sp-mut);padding-inline-start:14px}
.syspop .ft{color:var(--sp-mut);font-size:.76rem;margin-top:4px;border-top:1px solid var(--sp-line);padding-top:5px}
</style>"""


def systems_link(here=False):
    """The picker's link to /systems, with how many of the systems are active; hovering it (or focusing it) opens a small card
    under it with each system's state and how long ago it last sent (2026-10-08)."""
    try:
        S = [e for e in systems_status()["systems"] if e["registered"]]
    except Exception:
        return ""
    ok = sum(e["state"] == "ok" for e in S)
    dot = "#2fae5f" if ok == len(S) else "#e0a31c"
    cur = ' aria-current="page"' if here else ""
    rows = ""
    for e in S:
        _, label, cls = SYS_STATE[e["state"]]
        when = ago(e["push_min"]) if e["push_min"] is not None else label
        rows += (f'<div class="r" title="{html.escape(label)}"><span class="d {cls}" aria-hidden="true"></span>'
                 f'<span class="n">{html.escape(e["name"])}</span><span class="t">{when}</span></div>')
    pop = (f'<div class="syspop" role="tooltip" id="syspop"><div class="card"><div class="hd">آخرین ارسال هر سیستم</div>{rows}'
           f'<div class="ft">هر سیستم هر ۵ دقیقه می‌فرستد؛ برای جزئیات کلیک کنید.</div></div></div>') if S else ""
    return (f'{SYSPOP_CSS}<span class="sysw"><a class="sl" href="/systems"{cur} aria-describedby="syspop">'
            f'<span style="color:{dot}" aria-hidden="true">●</span> وضعیت سیستم‌ها ({rr.fa(ok)} از {rr.fa(len(S))} فعال)</a>{pop}</span>')


# ---------------------------------------------------------------- HTTP
class Handler(rs.Handler):
    server_version = "ClaudePulse"
    sys_version = ""

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):  # headers: a dict, or pairs when a name repeats
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers.items() if isinstance(headers, dict) else headers or ()):
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cookie(self, name):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return urllib.parse.unquote(v)
        return None

    def _cookie_key(self):
        return self._cookie(COOKIE)

    def _base(self):
        """This site's address as a browser sees it: https behind the CDN, http on 127.0.0.1 (the SSH tunnel, a test)."""
        host = self.headers.get("Host") or "localhost"
        local = host.split(":")[0] in ("127.0.0.1", "localhost", "[") or host.startswith("[")
        return ("http://" if local else "https://") + host

    def _set_cookie(self, name, value, age):
        ck = f"{name}={urllib.parse.quote(value)}; Path=/; Max-Age={age}; HttpOnly; SameSite=Lax"
        return ck + ("; Secure" if self._base().startswith("https:") else "")

    def _ip(self):
        return (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or self.client_address[0]

    def _same_origin(self):
        origin = self.headers.get("Origin")
        return not (origin and origin != "null" and urllib.parse.urlsplit(origin).netloc != (self.headers.get("Host") or ""))

    def _form(self, limit):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > limit:
            raise ValueError("form size")
        return {k: v[-1] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True).items()}

    def _auth(self):
        """(role, scope, user, via): a signed-in user; else an old page key in its cookie; else Nones."""
        u = ca.who(self._cookie(ca.COOKIE))
        if u:
            return ("owner" if u["role"] == "owner" else "share"), (u.get("scope") if u["role"] != "owner" else None), u, "session"
        r = role_of(self._cookie_key())
        if r in ("owner", "share"):
            return r, None, None, "key"
        return None, None, None, None

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/healthz":
            return self._send(200, "ok", "text/plain; charset=utf-8")
        if u.path == rs.FONT_URL:
            return rs.send_font(self)
        params = rs.qparams(u.query)
        if u.path == "/login":
            nxt = safe_next(params.get("next"))
            if self._auth()[0]:
                return self._send(303, "", headers={"Location": nxt})
            return self._send(200, ca.login_page(SYS_CSS, nxt=nxt))
        if u.path == "/logout":
            ca.end(self._cookie(ca.COOKIE))
            return self._send(303, "", headers=[("Location", "/login"), ("Set-Cookie", self._set_cookie(ca.COOKIE, "", 0)),
                                                ("Set-Cookie", self._set_cookie(COOKIE, "", 0))])
        if "k" in params:  # an old link with a key: keep the key in a cookie and take it out of the address
            role = role_of(params["k"])
            rest = urllib.parse.urlencode({k: v for k, v in params.items() if k != "k"})
            loc = u.path + ("?" + rest if rest else "")
            if role in ("owner", "share"):
                return self._send(302, "", headers={"Location": loc, "Set-Cookie": self._set_cookie(COOKIE, params["k"], 31536000)})
            msg = (f"این کلید ارسال سیستم «{role[1]}» است، نه کلید دیدن گزارش: ابزار ارسال روی آن سیستم با آن داده می‌فرستد. "
                   "برای دیدن گزارش با نام کاربری و گذرواژه وارد شوید." if isinstance(role, tuple) else
                   "این پیوند دیگر کار نمی‌کند. با نام کاربری و گذرواژه وارد شوید.")
            return self._send(403, ca.login_page(SYS_CSS, msg=msg, nxt=safe_next(loc)))
        role, scope, user, via = self._auth()
        if not role:
            if u.path in PAGES:
                nxt = "" if self.path in ("/", "/index.html") else "?next=" + urllib.parse.quote(self.path, safe="")
                return self._send(303, "", headers={"Location": "/login" + nxt})
            return self._send(404, "")
        ROLE.v, ROLE.scope, ROLE.user, ROLE.via = role, scope, user, via
        if u.path == "/access":  # everyone signed in with a password, each seeing only what they may (2026-10-08)
            if role != "owner" and via != "session":
                return self._send(403, locked_page())
            return self._send(200, access_page(params, user, via, self._base(), role, scope))
        if u.path == "/costs":  # «هزینهٔ سیستم‌ها» (2026-12-06): every viewer; a viewer of one system sees only that system
            return self._send(200, costs_page(params))
        if u.path == "/funds":  # the page's address until 2026-10-09
            return self._send(301, "", headers={"Location": "/projects" + ("?" + u.query if u.query else "")})
        if u.path == "/projects":  # «نام‌گذاری پروژه‌ها»: the owner every system's projects, a viewer the one system they may name
            if role == "owner":
                return self._send(200, funds_page(params))
            mine = names_of(role, scope, user)
            if not mine:
                return self._send(403, locked_page())
            return self._send(200, funds_page(params, mine))
        if scope:  # a viewer of one system: every page is that system's, and the pages about all systems are closed
            if u.path in ("/status", "/systems"):
                return self._send(403, locked_page())
            if scope not in systems():
                return self._send(200, empty_page())
            rest = {k: v for k, v in params.items() if k not in ("x", "s")}
            rest["s"] = scope
            self.path = u.path + "?" + urllib.parse.urlencode(rest)
        elif role != "owner" and "x" in params:  # only the owner may count the left-out projects in
            rest = urllib.parse.urlencode({k: v for k, v in params.items() if k != "x"})
            self.path = u.path + ("?" + rest if rest else "")
        if u.path == "/status":
            if role != "owner":
                return self._send(403, locked_page())
            with rs.LOCK:
                st = {"systems": push_status(), "memory": rs.mem_status(), "cache": [{"key": list(k), "end": str(e["end"]), "current": e["current"],
                                                           "dirty": e["dirty"], "built": time.ctime(e["built"])} for k, e in rs.CACHE.items()]}
            return self._send(200, json.dumps(st, ensure_ascii=False, indent=1), "application/json; charset=utf-8")
        if u.path == "/systems":
            with rs.LOCK:
                page = systems_page()
            return self._send(200, page)
        if u.path in ("/", "/index.html", "/download") and not systems():
            return self._send(200, empty_page())
        return super().do_GET()

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path in ("/projects", "/funds"):
            return self.post_funds()
        if u.path == "/costs":
            return self.post_costs()
        if u.path == "/login":
            return self.post_login()
        if u.path == "/access":
            return self.post_access()
        if u.path != "/api/push":
            return self._send(404, "")
        auth = self.headers.get("Authorization") or ""
        role = role_of(auth[7:] if auth.startswith("Bearer ") else None)
        if not (isinstance(role, tuple) and role[0] == "system"):
            return self._send(401, json.dumps({"ok": False, "error": "key"}), "application/json")
        try:
            nb = int(self.headers.get("Content-Length") or 0)
            p = read_body(self)
            if p.get("table") == "excluded_sessions":
                n = store_excluded(role[1], p.get("rows") or [], p.get("projects"), nb, p.get("client"))
            elif p.get("table") == "session_projects":
                n = store_projects(role[1], p.get("rows") or [], nb, p.get("client"))
            elif p.get("table") == "project_names":
                n = store_names(role[1], p.get("rows") or [], nb, p.get("client"))
            elif p.get("table") not in TABLES:
                raise ValueError("table")
            else:
                n = store(role[1], p["table"], p.get("rows") or [], nb, p.get("client"))
        except (ValueError, KeyError, json.JSONDecodeError, zlib.error) as e:
            return self._send(400, json.dumps({"ok": False, "error": str(e)}), "application/json")
        except Exception:
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central push FAILED\n{traceback.format_exc()}")
            return self._send(500, json.dumps({"ok": False, "error": "server"}), "application/json")
        return self._send(200, json.dumps({"ok": True, "system": role[1], "stored": n}, ensure_ascii=False), "application/json; charset=utf-8")

    def post_login(self):
        if not self._same_origin():
            return self._send(403, locked_page())
        try:
            form = self._form(64 * 1024)
        except ValueError:
            return self._send(400, "")
        nxt, name, pw = safe_next(form.get("next")), (form.get("u") or "").strip(), form.get("p") or ""
        r = role_of(pw.strip())
        if r:  # a key in the password box: say what it is
            msg = (f"این کلید ارسال سیستم «{r[1]}» است، نه گذرواژه. با نام کاربری و گذرواژهٔ خودتان وارد شوید." if isinstance(r, tuple)
                   else "این کلید یک پیوند قدیمی است، نه گذرواژه. با نام کاربری و گذرواژهٔ خودتان وارد شوید.")
            return self._send(200, ca.login_page(SYS_CSS, msg=msg, nxt=nxt, name=name))
        token, err = ca.login(name, pw, self._ip())
        if not token:
            return self._send(200, ca.login_page(SYS_CSS, msg=err, nxt=nxt, name=name))
        return self._send(303, "", headers={"Location": nxt, "Set-Cookie": self._set_cookie(ca.COOKIE, token, ca.DAYS * 86400)})

    def post_access(self):
        """One action of /access (central_access.apply), then back to the page with its one-time message."""
        role, scope, user, via = self._auth()
        if not role or not self._same_origin() or (role != "owner" and via != "session"):
            return self._send(403, locked_page())
        try:
            form = self._form(64 * 1024)
            kind, body = ca.apply(form, user, via, load_keys, save_keys, all_system_names(), self._base(), access_who(role, scope), scope)
        except ValueError:
            return self._send(400, "")
        except Exception:
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central access FAILED\n{traceback.format_exc()}")
            return self._send(500, locked_page("کار انجام نشد؛ خطای سرور در گزارش اجرا ثبت شد."))
        return self._send(303, "", headers={"Location": "/access?m=" + ca.flash(kind, body)})

    def post_costs(self):
        """The owner's amounts and rates on /costs; back to the page with a message, or the page with the error and nothing saved."""
        role, scope, user, via = self._auth()
        if role != "owner" or not self._same_origin():
            return self._send(403, locked_page())
        try:
            form = self._form(256 * 1024)
        except ValueError:
            return self._send(400, "")
        ROLE.v, ROLE.scope, ROLE.user, ROLE.via = role, scope, user, via
        a = rs.chosen_account({"a": form.get("a")})
        try:
            res = costs_months(a)[0]  # its account is the one the page showed (the default resolved to its id)
            labels = {cc.month_key(m): cc.label(datetime.strptime(m["start"], eng.FMT), datetime.strptime(m["end"], eng.FMT))
                      for m in res["months"]}
            err = cc.apply(form, res["account"], labels)
        except Exception:
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central costs save FAILED\n{traceback.format_exc()}")
            return self._send(500, locked_page("کار انجام نشد؛ خطای سرور در گزارش اجرا ثبت شد."))
        if err:
            return self._send(200, costs_page({"a": a} if a else {}, err=err, form=form))
        return self._send(303, "", headers={"Location": "/costs?" + urllib.parse.urlencode(dict({"saved": "1"}, **({"a": a} if a else {})))})

    def post_funds(self):
        """The form of /projects: the owner, or a viewer for the one system they may name. The cookies are SameSite=Lax, so
        another site cannot post it, and a browser's Origin, when sent, must be this host."""
        role, scope, user = self._auth()[:3]
        mine = names_of(role, scope, user)
        if not (role == "owner" or mine) or not self._same_origin():
            return self._send(403, locked_page())
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 2 * 1024 * 1024:
            return self._send(400, "")
        form = {k: v[-1] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode("utf-8", "replace"), keep_blank_values=True).items()}
        if form.get("do") == "groups":  # «گروه سیستم‌ها» (2026-11-19): the owner only
            if role != "owner":
                return self._send(403, locked_page())
            try:
                err = save_groups(form)
            except Exception:
                eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central groups save FAILED\n{traceback.format_exc()}")
                return self._send(500, locked_page())
            if err:
                ROLE.v, ROLE.scope, ROLE.user, ROLE.via = self._auth()
                return self._send(200, funds_page({}, gerr=err))
            return self._send(303, "", headers={"Location": "/projects?gsaved=1#groups"})
        try:
            save_funds(form, None if role == "owner" else mine)
        except Exception:
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central funds save FAILED\n{traceback.format_exc()}")
            return self._send(500, locked_page())
        return self._send(303, "", headers={"Location": "/projects?saved=1"})


def setup(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    rs.LEDGER[0] = os.path.join(data_dir, "central-ledger.sqlite")
    eng.LEDGER = rs.LEDGER[0]
    eng.RUNLOG = os.path.join(data_dir, "run-log.txt")
    own = os.path.join(data_dir, "report-settings.json")
    if os.path.exists(own):
        eng.SETTINGS_FILE = own
    KEYS_FILE[0] = os.path.join(data_dir, "keys.json")
    ca.USERS[0] = os.path.join(data_dir, "users.json")
    ca.SESS[0] = os.path.join(data_dir, "sessions.json")
    eng.ACCOUNT_NAMES_FILE = os.path.join(data_dir, "account-names.json")
    eng.ACCOUNT_SETTINGS_FILE = os.path.join(data_dir, "account-settings.json")
    RULES_FILE[0] = os.path.join(data_dir, "account-rules.json")
    cf.FILE[0] = os.path.join(data_dir, "funds.json")
    cc.FILE[0] = os.path.join(data_dir, "month-costs.json")
    cc.FONT_URL[0] = rs.FONT_URL
    cf.MARK[0] = MARK
    GROUPS_FILE[0] = os.path.join(data_dir, "system-groups.json")
    eng.mirror_conn = central_mirror_conn
    rs.settings_stamp = central_settings_stamp
    # every push (each system's, every 5 minutes) makes the current pages stale, and rebuilding them all at once kept one core
    # busy 38 % of the day (2026-10-22): a page someone is viewing is rebuilt at most every 10 minutes, one nobody is
    # viewing once an hour, and such a page stays servable for 75 minutes, so a visitor still gets one at once
    rs.ACTIVE_GAP, rs.IDLE_GAP, rs.STALE_MAX = 10 * 60, 60 * 60, 75 * 60
    eng.read_live_snapshot = central_live
    rs.refresh = central_refresh
    rs.page_data = central_page_data
    rs.dl_message = central_dl_message
    rs.nav_html = central_nav_html
    rs.render = central_render
    rs.variant = central_variant
    rs.settings_for = central_settings_for
    rs.var_params = var_params
    rs.var_account = var_account
    rs.var_projects = lambda var: vparts(var)[4]
    rs.no_projects = lambda var: vparts(var)[:4] + (None,) if any(vparts(var)[:4]) else None
    rs.pick_items = central_pick_items
    rs.file_name = central_file_name
    rs.active_filters = central_active_filters


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="folder for the central ledger, keys.json and an optional report-settings.json")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--new-key", choices=["owner", "share", "system"])
    ap.add_argument("name", nargs="?", help="with --new-key system: the system's name as the report shows it")
    ap.add_argument("--list-keys", action="store_true")
    ap.add_argument("--user", metavar="NAME", help="make a user who signs in with a password, or give one a new password; prints it")
    ap.add_argument("--owner", action="store_true", help="with --user: the owner (sees everything, manages /access)")
    ap.add_argument("--scope", metavar="SYSTEM", help="with --user: a viewer who sees only this system")
    ap.add_argument("--del-user", metavar="NAME")
    ap.add_argument("--list-users", action="store_true")
    ap.add_argument("--accounts", action="store_true", help="list every account: id, name, plan, systems")
    ap.add_argument("--name-account", nargs=2, metavar=("ID", "NAME"), help='name an account; "" gives back its automatic name')
    ap.add_argument("--price-account", nargs=2, metavar=("ID", "USD"), help="monthly price of an account whose plan has none; 0 removes it")
    ap.add_argument("--renews-account", nargs=2, metavar=("ID", "DATE"), help="next renewal date from Claude's billing page (YYYY-MM-DD); an empty DATE removes it")
    ap.add_argument("--move-account", nargs=4, metavar=("SYSTEM", "FROM", "TO", "NAME"),
                    help="move a system's rows of [FROM, TO) (local 'YYYY-MM-DD HH:MM') to the account NAME")
    ap.add_argument("--drop-account-rule", type=int, metavar="N", help="remove rule N (see --accounts)")
    ap.add_argument("--no-prewarm", action="store_true")
    a = ap.parse_args(argv)
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    setup(a.data)
    if a.new_key:
        k = load_keys()
        key = {"owner": "own_", "share": "view_", "system": "sys_"}[a.new_key] + secrets.token_urlsafe(24)
        if a.new_key == "system":
            if not a.name:
                ap.error("--new-key system needs the system's name")
            if a.name in k["systems"].values():
                ap.error(f"a system named {a.name!r} already has a key")
            k["systems"][key] = a.name
        else:
            k[a.new_key].append(key)
        save_keys(k)
        print(key)
        return 0
    if a.user:
        name = a.user.strip().lower()
        if not ca.NAME_RE.match(name):
            ap.error("a user name is 2-32 of a-z 0-9 . _ - and starts with a letter or digit")
        print(ca.set_user(name, "owner" if a.owner else "viewer", None if a.owner else a.scope))
        return 0
    if a.del_user:
        ca.delete_user(a.del_user)
        print("deleted " + a.del_user)
        return 0
    if a.list_users:
        for n, x in sorted(ca.users().items()):
            print(f"{n}  {x['role']}  {x.get('scope') or 'every system'}  seen {x.get('seen') or 'never'}")
        return 0
    if a.move_account or a.drop_account_rule:
        rules = account_rules()
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            conn.execute("BEGIN IMMEDIATE")
            if a.move_account:
                sy, fr, to, nm = a.move_account
                fr, to = (datetime.strptime(x.strip() + (":00" if len(x.strip()) == 16 else ""), "%Y-%m-%d %H:%M:%S") for x in (fr, to))
                if to <= fr:
                    ap.error("TO must be after FROM")
                if not nm.strip():
                    ap.error("NAME is empty")
                aid = hashlib.sha256(("claude-manual:" + nm.strip()).encode()).hexdigest()[:16]
                rule = {"system": sy, "from": f"{fr:%Y-%m-%d %H:%M:%S}", "to": f"{to:%Y-%m-%d %H:%M:%S}", "account": aid, "name": nm.strip()}
                if rule not in rules:
                    rules.append(rule)
                n = apply_account_rules(conn, rules=[rule])
                own = eng.load_json(eng.ACCOUNT_NAMES_FILE, {}) or {}
                own[aid] = nm.strip()
                save_json(eng.ACCOUNT_NAMES_FILE, own)
                print(f"{n:,} rows of {sy} from {rule['from']} to {rule['to']} now belong to {aid} «{nm.strip()}»")
            else:
                if not 1 <= a.drop_account_rule <= len(rules):
                    ap.error(f"there are {len(rules)} rules")
                rule = rules.pop(a.drop_account_rule - 1)
                x, y = rule_span(rule)
                n = sum(conn.execute(f"UPDATE {t} SET account=NULL WHERE (project=? OR project=?) AND ts>=? AND ts<? AND account=?",
                                     (rule["system"], rule["system"] + MARK, x, y, rule["account"])).rowcount for t in RULE_TABLES)
                n -= apply_account_rules(conn, rules=rules)  # rows another rule still covers keep its account
                print(f"rule removed; {n:,} rows count as the default account's again")
            save_json(RULES_FILE[0], {"rules": rules})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        print("restart the server so the pages are built again")
        return 0
    if a.accounts or a.name_account or a.price_account or a.renews_account:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            if a.name_account:
                print("named " + eng.save_account_name(conn, a.name_account[0], a.name_account[1]))
            if a.price_account:
                print("priced " + eng.save_account_setting(conn, a.price_account[0], "price", float(a.price_account[1])))
            if a.renews_account:
                print("renewal set for " + eng.save_account_setting(conn, a.renews_account[0], "renews", a.renews_account[1]))
            st = eng.load_settings()
            given, renews = st.get("account_prices") or {}, st.get("account_renews") or {}
            ov = eng.accounts_overview(conn, st)
            for x in ov["accounts"]:
                sy = sorted({p[:-len(MARK)] if p.endswith(MARK) else p for (p,) in
                             conn.execute("SELECT DISTINCT project FROM responses WHERE account=?", (x["id"],))})
                gp = (f"  price {given[x['id']]} $/month (given)" if x["id"] in given else "") + (f"  renews {renews[x['id']]}" if x["id"] in renews else "")
                print(f"{x['id']}  {x['name']}{'  (default)' if x['default'] else ''}  plan {x['plan'] or '?'}{gp}  "
                      f"since {x['sub_created'] or '?'}  {x['responses']:,} responses  systems: {', '.join(sy)}")
            for i, r in enumerate(account_rules(), 1):
                print(f"rule {i}: {r['system']} from {r['from']} to {r['to']} -> {r['account']} «{r.get('name', '')}»")
            n0 = conn.execute("SELECT COUNT(*) FROM responses WHERE account IS NULL").fetchone()[0]
            if n0:
                print(f"{n0:,} responses without an account (older sync tools); they count as the default account's")
        finally:
            conn.close()
        return 0
    if a.list_keys:
        k = load_keys()
        print(json.dumps({"owner": len(k["owner"]), "share": len(k["share"]), "systems": sorted(k["systems"].values())}, ensure_ascii=False))
        return 0
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        ensure_schema(conn)
        n = mark_api_once(conn)
    finally:
        conn.close()
    if n is not None:
        eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} {n:,} responses marked as paid from API credit (once)")
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central server listening on {a.host}:{a.port}")
    if not a.no_prewarm:
        rs.load_cache()
        rs.NO_BG[0] = False
        threading.Thread(target=central_background, name="prewarm", daemon=True).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


def central_background():
    # the viewer's own loop, but only once some system has sent something
    while not systems():
        time.sleep(30)
    rs.background()


if __name__ == "__main__":
    sys.exit(main())
