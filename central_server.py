"""Central report: the local viewer's pages for the usage of every system together (phase 2 of
docs/central-usage-and-budgets-plan.md).

  python central_server.py --data DIR [--host 0.0.0.0] [--port 8000]   (the service; on the server it runs in Docker)
  python central_server.py --data DIR --new-key owner|share|system [NAME]   (make a key and print it)
  python central_server.py --data DIR --list-keys

Each system sends its rows with central_sync.py to POST /api/push, with its own key; the server stores them in a ledger
of the same shape as a system's own, with the system's name where a system has the project. So the report, the period
picker and the topic tabs are the local viewer's own (report_server.py), and «پروژه‌ها» in them read «سیستم‌ها». The
official number comes from the latest one any system sent. Nothing here reads log files, and the ledger holds no project
name, folder path or session title: the systems never send them.

Keys (DIR/keys.json): owner keys see the report and /status; share keys see the report; a system key can only push.
A page key is given once in the address (/?k=KEY), kept in a cookie, and dropped from the address.

Projects a system leaves out (central_sync.py --exclude) arrive as a hashed list of their sessions; every row of those
sessions is filed under «<system> · کنارگذاشته» instead of the system. The pages leave those rows out of everything they
show (the engine's hide_projects) but not out of the limit, the estimate and the forecast, and say how much was left out.
An owner can count them in again with ?x=all (the link in the picker); a share key always sees them left out.
"""
import argparse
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
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import report_server as rs  # noqa: E402
import usage_engine as eng  # noqa: E402

MAX_BODY = 8 * 1024 * 1024        # compressed
MAX_JSON = 64 * 1024 * 1024       # after decompression
COOKIE = "radar_k"
PUSH = {"seq": 0, "min_ts": None, "snap": False}
SEEN = {"seq": 0}
PUSH_LOCK = threading.Lock()
KEYS_FILE = [None]

# What a system sends for each table (central_sync.TABLES), and how a row is stored. `project` is added from the key.
TABLES = {
    "plan_history": ("observed_utc, account_uuid, tier, org_type, subscription_created_at", "OR IGNORE", False),
    "usage_snapshots": ("fetched_ms, fetched_utc, window_start, window_end, percent, claude_code_share, raw", "OR IGNORE", False),
    "limit_events": ("key, ts, kind, text, session", "OR IGNORE", True),
    "agent_runs": ("source, session, agent_id, agent_type, requested_model, tool_use_id, shape, depth", "OR REPLACE", True),
    "session_events": ("key, ts, session, is_subagent, kind, a, b, c, text", "OR IGNORE", True),
    "responses": ("key, ts, session, is_subagent, model, speed, input, output, cache_write_5m, cache_write_1h, cache_read, "
                  "web_search, web_fetch, source, effort, thinking, skill, agent", None, True),
    "tool_calls": ("id, ts, session, is_subagent, source, name, response_key, is_error, lines_add, lines_rm", "OR REPLACE", True),
}
TS_COL = {"limit_events": 1, "session_events": 1, "responses": 1, "tool_calls": 1}
MARK = " · کنارگذاشته"  # suffix of the ledger «project» that holds a system's left-out rows
EXCL = {}               # system -> set of hashed sessions it leaves out (loaded from the ledger on first use)
ROLE = threading.local()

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


def excl_set(conn, system):
    if system not in EXCL:
        EXCL[system] = {r[0] for r in conn.execute("SELECT session FROM excluded_sessions WHERE project=?", (system,))}
    return EXCL[system]


# ---------------------------------------------------------------- the ledger as the viewer sees it
def central_live():
    """The latest official number any system sent, shaped like eng.read_live_snapshot()."""
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        r = conn.execute("SELECT fetched_ms, window_start, window_end, percent, claude_code_share, raw FROM usage_snapshots "
                         "ORDER BY fetched_ms DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if not r:
        return None
    try:
        raw = json.loads(r[5] or "{}")
        rows = raw["utilization"]["seven_day_breakdown"].get("rows") or []
    except Exception:
        raw, rows = {}, []
    return {"fetched_ms": r[0], "window_start": r[1], "window_end": r[2], "percent": r[3], "share": r[4], "raw": raw, "rows": rows}


def central_refresh(force=False):
    """In place of the viewer's refresh(): nothing to read from logs; mark what the pushes since the last call reach."""
    stamp = rs.settings_stamp()
    if stamp != rs.STATE["stamp"]:
        rs.CACHE.clear()
        rs.STATE["stamp"] = stamp
    with PUSH_LOCK:
        seq, mts, snap = PUSH["seq"], PUSH["min_ts"], PUSH["snap"]
        PUSH["min_ts"], PUSH["snap"] = None, False
    rs.STATE["refreshed"] = time.time()
    if seq == SEEN["seq"]:
        return
    SEEN["seq"] = seq
    for k, e in rs.CACHE.items():
        if snap and (k[0] == "claude_week" or e["current"]):
            e["dirty"] = True
        if mts and e["end"] and e["end"] > eng.local(mts):
            e["dirty"] = True


def projects_all():
    conn = eng.open_ledger(rs.LEDGER[0])
    try:
        return [r[0] for r in conn.execute("SELECT DISTINCT project FROM responses ORDER BY project")]
    finally:
        conn.close()


def systems():
    return sorted({p[:-len(MARK)] if p.endswith(MARK) else p for p in projects_all()})


def central_variant(params):
    return "all" if params.get("x") == "all" else None


def central_settings_for(var):
    s = eng.load_settings()
    if var != "all":
        s["hide_projects"] = [p for p in projects_all() if p.endswith(MARK)]
    return s


_page_data = rs.page_data


def central_page_data(params, now):
    data, key, error = _page_data(params, now)
    sy = systems()
    data["central"] = {"systems": sy, "excluded_counted": key[4] == "all"}
    if isinstance(data.get("validity"), dict):
        data["validity"] = dict(data["validity"], systems_included=sy)
    if data.get("hidden"):  # a copy: the dict in the cache must not change
        data["hidden"] = dict(data["hidden"], projects=[dict(p, system=p["name"][:-len(MARK)] if p["name"].endswith(MARK) else p["name"])
                                                        for p in data["hidden"]["projects"]])
    return data, key, error


def central_dl_message(fname):
    return ('<div class="dlmsg" id="dlmsg" role="status" hidden><button type="button" class="x" aria-label="بستن پیام" title="بستن">×</button>'
            f'<p>این گزارش، با همهٔ زبانه‌ها و بی‌نوار بالا، در فایل <bdi>{html.escape(fname)}</bdi> در پوشهٔ دانلود مرورگر ذخیره می‌شود '
            'و بی‌این سرور هم باز می‌شود.</p></div>')


_nav_html = rs.nav_html


def central_nav_html(params, key, now, fname, error=None):
    # no «خلاصهٔ سیستم» toggle: the central ledger has no project names to hide, and hiding systems would leave nothing
    out = re.sub(r'<a class="tog"[^>]*>.*?</a>', "", _nav_html(params, key, now, fname, error), count=1)
    if getattr(ROLE, "v", None) == "owner" and any(p.endswith(MARK) for p in projects_all()):
        on = key[4] != "all"
        href = rs.q(dict(rs.same_period(key, "full"), x=None if not on else "all"), "/")
        tip = ("روشن: مصرف پروژه‌هایی که سیستم‌ها غیرمرتبط اعلام کرده‌اند در سهم‌ها شمرده نمی‌شود. با کلیک شمرده می‌شود."
               if on else "خاموش: مصرف پروژه‌های غیرمرتبط هم شمرده می‌شود. با کلیک کنار گذاشته می‌شود.")
        link = (f'<!--keep--><a class="tog xt" href="{html.escape(href)}" title="{html.escape(tip)}">'
                f'{"☑" if on else "☐"} کنار گذاشتن نتایج پروژه‌های غیرمرتبط</a><!--/keep-->')
        out = out.replace('<span class="sp"></span>', '<span class="sp"></span>' + link, 1)
    return out


_render = rs.render


def central_render(params, download=False):
    params = {k: v for k, v in params.items() if k not in ("view", "k")}
    out, fname = _render(params, download)
    parts = re.split(r"(<!--keep-->.*?<!--/keep-->)", out, flags=re.S)
    for i in range(0, len(parts), 2):  # odd parts are kept as written: they mean «project», not «system»
        for a, b in WORDS:
            parts[i] = parts[i].replace(a, b)
    return "".join(parts), fname


def empty_page():
    return ("<!doctype html><html lang=fa dir=rtl><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>گزارش مرکزی</title><style>@font-face{font-family:Vazirmatn;src:url(/font/vazirmatn.woff2) format('woff2');font-weight:100 900;font-display:swap}body{font-family:Vazirmatn,Tahoma,sans-serif;max-width:640px;margin:60px auto;padding:0 16px;"
            "line-height:2;background:#fff;color:#111}@media (prefers-color-scheme:dark){body{background:#111;color:#eee}}</style>"
            "<h1>گزارش مرکزی مصرف Claude</h1><p>هنوز گزارشی از سیستم‌ها نرسیده است. هر سیستم پس از نصب ارسال، "
            "چند دقیقه بعد در این صفحه ظاهر می‌شود.</p></html>")


def locked_page():
    return ("<!doctype html><html lang=fa dir=rtl><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>گزارش مرکزی</title><style>@font-face{font-family:Vazirmatn;src:url(/font/vazirmatn.woff2) format('woff2');font-weight:100 900;font-display:swap}body{font-family:Vazirmatn,Tahoma,sans-serif;max-width:640px;margin:60px auto;padding:0 16px;"
            "line-height:2;background:#fff;color:#111}@media (prefers-color-scheme:dark){body{background:#111;color:#eee}}</style>"
            "<h1>گزارش مرکزی مصرف Claude</h1><p>این صفحه فقط با پیوندی باز می‌شود که کلید دارد. "
            "اگر پیوند را دارید، آن را کامل باز کنید.</p></html>")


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


def store_excluded(system, rows, nproj):
    """A system's list of left-out sessions: replace it, and file every row of the system under the right side again."""
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != 1 or not isinstance(r[0], str) or len(r[0]) > 64 for r in rows):
        raise ValueError("excluded_sessions: each row must be one session hash")
    new = {r[0] for r in rows}
    sx = system + MARK
    with rs.LOCK:
        conn = eng.open_ledger(rs.LEDGER[0])
        try:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            if new != excl_set(conn, system):
                conn.execute("DELETE FROM excluded_sessions WHERE project=?", (system,))
                conn.executemany("INSERT INTO excluded_sessions VALUES (?,?)", [(system, x) for x in sorted(new)])
                for t in ("responses", "tool_calls", "agent_runs", "session_events", "limit_events"):
                    conn.execute(f"UPDATE {t} SET project = CASE WHEN session IN (SELECT session FROM excluded_sessions WHERE project=?) "
                                 "THEN ? ELSE ? END WHERE project IN (?, ?)", (system, sx, system, system, sx))
            st = json.loads((conn.execute("SELECT value FROM meta WHERE key=?", ("push:" + system,)).fetchone() or ["{}"])[0])
            st["excluded_projects"] = int(nproj or 0)
            st["excluded_sessions"] = len(new)
            conn.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", ("push:" + system, json.dumps(st)))
            conn.execute("COMMIT")
            EXCL[system] = new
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


def store(system, table, rows):
    cols, conflict, has_project = TABLES[table]
    names = [c.strip() for c in cols.split(",")]
    n = len(names)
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
                sql = f"INSERT {conflict} INTO {table} ({', '.join(allc)}) VALUES ({','.join('?' * len(allc))})"
                data = [tuple(r) + ((proj(r),) if has_project else ()) for r in rows]
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(sql, data)
            st = json.loads((conn.execute("SELECT value FROM meta WHERE key=?", ("push:" + system,)).fetchone() or ["{}"])[0])
            st["last_push_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            st[table] = st.get(table, 0) + len(rows)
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


# ---------------------------------------------------------------- HTTP
class Handler(rs.Handler):
    server_version = "radar"
    sys_version = ""

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cookie_key(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return urllib.parse.unquote(v)
        return None

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path == "/healthz":
            return self._send(200, "ok", "text/plain; charset=utf-8")
        if u.path == rs.FONT_URL:
            return rs.send_font(self)
        params = {k: v[-1] for k, v in urllib.parse.parse_qs(u.query).items()}
        if "k" in params:  # a key in the address: keep it in a cookie and take it out of the address
            role = role_of(params["k"])
            rest = urllib.parse.urlencode({k: v for k, v in params.items() if k != "k"})
            loc = u.path + ("?" + rest if rest else "")
            if role in ("owner", "share"):
                ck = f"{COOKIE}={urllib.parse.quote(params['k'])}; Path=/; Max-Age=31536000; HttpOnly; SameSite=Lax"
                if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https":
                    ck += "; Secure"
                return self._send(302, "", headers={"Location": loc, "Set-Cookie": ck})
            return self._send(403, locked_page())
        role = role_of(self._cookie_key())
        if role not in ("owner", "share"):
            return self._send(401 if u.path in ("/", "/index.html", "/download", "/status") else 404, locked_page())
        ROLE.v = role
        if role != "owner" and "x" in params:  # only the owner may count the left-out projects in
            rest = urllib.parse.urlencode({k: v for k, v in params.items() if k != "x"})
            self.path = u.path + ("?" + rest if rest else "")
        if u.path == "/status":
            if role != "owner":
                return self._send(403, locked_page())
            with rs.LOCK:
                st = {"systems": push_status(), "cache": [{"key": list(k), "end": str(e["end"]), "current": e["current"],
                                                           "dirty": e["dirty"], "built": time.ctime(e["built"])} for k, e in rs.CACHE.items()]}
            return self._send(200, json.dumps(st, ensure_ascii=False, indent=1), "application/json; charset=utf-8")
        if u.path in ("/", "/index.html", "/download") and not systems():
            return self._send(200, empty_page())
        return super().do_GET()

    def do_POST(self):
        u = urllib.parse.urlsplit(self.path)
        if u.path != "/api/push":
            return self._send(404, "")
        auth = self.headers.get("Authorization") or ""
        role = role_of(auth[7:] if auth.startswith("Bearer ") else None)
        if not (isinstance(role, tuple) and role[0] == "system"):
            return self._send(401, json.dumps({"ok": False, "error": "key"}), "application/json")
        try:
            p = read_body(self)
            if p.get("table") == "excluded_sessions":
                n = store_excluded(role[1], p.get("rows") or [], p.get("projects"))
            elif p.get("table") not in TABLES:
                raise ValueError("table")
            else:
                n = store(role[1], p["table"], p.get("rows") or [])
        except (ValueError, KeyError, json.JSONDecodeError, zlib.error) as e:
            return self._send(400, json.dumps({"ok": False, "error": str(e)}), "application/json")
        except Exception:
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central push FAILED\n{traceback.format_exc()}")
            return self._send(500, json.dumps({"ok": False, "error": "server"}), "application/json")
        return self._send(200, json.dumps({"ok": True, "system": role[1], "stored": n}, ensure_ascii=False), "application/json; charset=utf-8")


def setup(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    rs.LEDGER[0] = os.path.join(data_dir, "central-ledger.sqlite")
    eng.LEDGER = rs.LEDGER[0]
    eng.RUNLOG = os.path.join(data_dir, "run-log.txt")
    own = os.path.join(data_dir, "report-settings.json")
    if os.path.exists(own):
        eng.SETTINGS_FILE = own
    KEYS_FILE[0] = os.path.join(data_dir, "keys.json")
    eng.read_live_snapshot = central_live
    rs.refresh = central_refresh
    rs.page_data = central_page_data
    rs.dl_message = central_dl_message
    rs.nav_html = central_nav_html
    rs.render = central_render
    rs.variant = central_variant
    rs.settings_for = central_settings_for


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", required=True, help="folder for the central ledger, keys.json and an optional report-settings.json")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--new-key", choices=["owner", "share", "system"])
    ap.add_argument("name", nargs="?", help="with --new-key system: the system's name as the report shows it")
    ap.add_argument("--list-keys", action="store_true")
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
        key = secrets.token_urlsafe(24)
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
    if a.list_keys:
        k = load_keys()
        print(json.dumps({"owner": len(k["owner"]), "share": len(k["share"]), "systems": sorted(k["systems"].values())}, ensure_ascii=False))
        return 0
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} central server listening on {a.host}:{a.port}")
    if not a.no_prewarm:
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
