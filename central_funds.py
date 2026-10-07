"""Funding sources on the central report (2026-10-07, private/funding-sources-design.md).

The owner pays for one Claude account from several places: a university research fund, a company, his own pocket. This
module lets the central report split the usage by who pays for it, in % of the weekly limit, and keeps every setting in one
page of the central site, «منابع مالی و پروژه‌ها» (/funds, owner key only), instead of commands on each system.

Which source a response belongs to is worked out when a page is built, never stored, so a rule set today moves past usage
too from the date it names. The most specific rule wins: a project of a system, then a whole system, then a whole account,
then the default source «شخصی» (its name can be changed). Each rule may have a first Jalali day; before it the next rule
down applies.

The server never learns a project's name. Each system sends, for every session, a salted hash of its project
(central_sync.session_projects), so the server knows which sessions are one project and shows it under an alias, «پروژهٔ n»
of that system, numbered in order of first use; the owner tells them apart by when and how much they were used, and may
give each one a name, which is kept on the server only. A project given the same name on two systems is counted as one.
The same page leaves a project out of the central report («کنار گذاشته شود»), as central_sync.py --exclude does on a system.

Settings: DIR/funds.json. Tables in the central ledger: session_projects (system, session, project hash) and project_alias.
"""
import html
import json
import os
import secrets
import threading
from datetime import datetime, timedelta

import jalali
import report_render as rr
import usage_engine as eng

FILE = [None]
DEFAULT = "_"          # the id of the default source
SEP = "|"              # "<system>|<project hash>", the key of a project in funds.json
MAX_FUNDS = 12
MARK = [" · کنارگذاشته"]  # central_server.MARK, set again by its setup()


def ensure_schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS session_projects (system TEXT, session TEXT, pid TEXT, PRIMARY KEY (system, session))")
    conn.execute("CREATE TABLE IF NOT EXISTS project_alias (system TEXT, pid TEXT, num INTEGER, PRIMARY KEY (system, pid))")


# ---------------------------------------------------------------- settings
def load():
    c = eng.load_json(FILE[0], None) or {}
    funds = [{"id": str(f["id"]), "name": str(f["name"]).strip()} for f in c.get("funds") or []
             if isinstance(f, dict) and f.get("id") and str(f.get("name") or "").strip()]
    return {"funds": funds, "default_name": str(c.get("default_name") or "").strip() or "شخصی",
            "projects": {k: v for k, v in (c.get("projects") or {}).items() if isinstance(v, dict)},
            "systems": {k: v for k, v in (c.get("systems") or {}).items() if isinstance(v, dict)},
            "accounts": {k: v for k, v in (c.get("accounts") or {}).items() if isinstance(v, dict)}}


def save(c):
    tmp = FILE[0] + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False, indent=1)
    os.replace(tmp, FILE[0])


def stamp():
    try:
        return os.path.getmtime(FILE[0])
    except (OSError, TypeError):
        return None


def active(c):
    """Whether the report splits by source at all: only once the owner has defined one besides the default."""
    return bool(c["funds"])


def names(c):
    """{id: name} in the order the report shows them: the owner's sources, then the default one."""
    return {**{f["id"]: f["name"] for f in c["funds"]}, DEFAULT: c["default_name"]}


def panel_excluded(c, system):
    """The project hashes of `system` the owner left out in the panel."""
    return {k.split(SEP, 1)[1] for k, v in c["projects"].items() if v.get("exclude") and k.split(SEP, 1)[0] == system}


def panel_sessions(conn, c, system):
    """The sessions of the projects of `system` left out in the panel."""
    pids = panel_excluded(c, system)
    if not pids:
        return set()
    ensure_schema(conn)
    return {s for s, p in conn.execute("SELECT session, pid FROM session_projects WHERE system=?", (system,)) if p in pids}


def day(s):
    """A Jalali day as local midnight, or None for an empty or wrong one."""
    try:
        return jalali.jdate(*jalali.parse_jdate(s)) if s else None
    except (ValueError, TypeError):
        return None


# ---------------------------------------------------------------- which source a response belongs to
class Resolver:
    """Built for each page build from funds.json and the session map; `group(r)` and `sub(r)` read an engine record."""

    def __init__(self, conn, c, default_account, mark):
        ensure_schema(conn)
        self.mark = mark
        self.default_account = default_account
        self.smap = {(sy, s): p for sy, s, p in conn.execute("SELECT system, session, pid FROM session_projects")}
        self.alias = {(sy, p): n for sy, p, n in conn.execute("SELECT system, pid, num FROM project_alias")}
        ids = {f["id"] for f in c["funds"]}

        def rule(v):
            f = v.get("fund")
            return (f, day(v.get("from"))) if f in ids else None
        self.prj = {tuple(k.split(SEP, 1)): rule(v) for k, v in c["projects"].items() if SEP in k and rule(v)}
        self.sysr = {k: rule(v) for k, v in c["systems"].items() if rule(v)}
        self.accr = {k: rule(v) for k, v in c["accounts"].items() if rule(v)}
        self.pname = {tuple(k.split(SEP, 1)): str(v.get("name")).strip() for k, v in c["projects"].items()
                      if SEP in k and str(v.get("name") or "").strip()}

    def base(self, proj):
        return proj[:-len(self.mark)] if proj.endswith(self.mark) else proj

    def group(self, r):
        sy = self.base(r["proj"])
        pid = self.smap.get((sy, r["sess"]))
        for x in (self.prj.get((sy, pid)) if pid else None, self.sysr.get(sy), self.accr.get(r.get("acct") or self.default_account)):
            if x and (x[1] is None or r["ts"] >= x[1]):
                return x[0]
        return DEFAULT

    def sub(self, r):
        sy = self.base(r["proj"])
        pid = self.smap.get((sy, r["sess"]))
        if not pid:
            return f"{sy} · پروژهٔ نامعلوم"
        return self.pname.get((sy, pid)) or f"{sy} · پروژهٔ {rr.fa(self.alias.get((sy, pid), 0))}"


# ---------------------------------------------------------------- receiving a system's session map
def store_session_projects(conn, system, rows):
    """Inside the caller's transaction: store (session, project hash) pairs, give new projects their «پروژهٔ n» in order of
    first use, and return the earliest time of a response whose project this changed (the pages from then on are dirty)."""
    if not isinstance(rows, list) or any(not isinstance(r, list) or len(r) != 2 or not all(isinstance(x, str) and 0 < len(x) <= 64 for x in r)
                                         for r in rows):
        raise ValueError("session_projects: each row must be [session hash, project hash]")
    ensure_schema(conn)
    old = {s: p for s, p in conn.execute("SELECT session, pid FROM session_projects WHERE system=?", (system,))}
    changed = [(s, p) for s, p in rows if old.get(s) != p]
    conn.executemany("INSERT OR REPLACE INTO session_projects VALUES (?,?,?)", [(system, s, p) for s, p in changed])
    have = {p for (p,) in conn.execute("SELECT pid FROM project_alias WHERE system=?", (system,))}
    new = {p for _, p in changed if p not in have}
    first = None
    if changed:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _sp (session TEXT PRIMARY KEY, pid TEXT)")
        conn.execute("DELETE FROM temp._sp")
        conn.executemany("INSERT OR REPLACE INTO temp._sp VALUES (?,?)", changed)
        q = conn.execute("SELECT x.pid, MIN(r.ts) FROM temp._sp x JOIN responses r ON r.session = x.session AND r.project IN (?, ?) "
                         "GROUP BY x.pid", (system, system + MARK[0]))
        firsts = dict(q.fetchall())
        first = min(firsts.values(), default=None)
        top = conn.execute("SELECT COALESCE(MAX(num), 0) FROM project_alias WHERE system=?", (system,)).fetchone()[0]
        for p in sorted(new, key=lambda p: (firsts.get(p) is None, firsts.get(p) or "", p)):
            top += 1
            conn.execute("INSERT INTO project_alias VALUES (?,?,?)", (system, p, top))
    return len(changed), first


# ---------------------------------------------------------------- the panel
def projects_overview(conn, now):
    """Every project of every system, for the panel: sessions, first and last use, its share of its system's usage in the last
    30 days and over all time, and the last 12 weeks (API-equivalent dollars, which is what tells projects apart)."""
    ensure_schema(conn)
    pricer = eng.Pricer(eng.load_prices())
    pricer.learn(conn)
    smap = {(sy, s): p for sy, s, p in conn.execute("SELECT system, session, pid FROM session_projects")}
    alias = {(sy, p): n for sy, p, n in conn.execute("SELECT system, pid, num FROM project_alias")}
    lo30 = now - timedelta(days=30)
    w0 = now - timedelta(days=7 * 12)
    out, sys_tot = {}, {}
    q = ("SELECT project, session, model, speed, substr(ts,1,10), SUM(input), SUM(output), SUM(cache_write_5m), SUM(cache_write_1h), "
         "SUM(cache_read), COUNT(*), MIN(ts), MAX(ts) FROM responses GROUP BY project, session, model, speed, substr(ts,1,10)")
    for proj, sess, model, speed, d, i, o, w5, w1, rd, n, a, b in conn.execute(q):
        sy = proj[:-len(MARK[0])] if proj.endswith(MARK[0]) else proj
        pid = smap.get((sy, sess))
        key = (sy, pid)
        c, _ = pricer.cost(model, i, o, w5, w1, rd, speed)
        dd = datetime.strptime(d, "%Y-%m-%d")
        e = out.setdefault(key, {"system": sy, "pid": pid, "num": alias.get(key), "sessions": set(), "responses": 0, "first": a, "last": b,
                                 "cost": 0.0, "cost30": 0.0, "weeks": [0.0] * 12, "client_excluded": False})
        t = sys_tot.setdefault(sy, [0.0, 0.0, [0.0] * 12])
        e["sessions"].add(sess)
        e["responses"] += n
        e["first"], e["last"] = min(e["first"], a), max(e["last"], b)
        e["cost"] += c
        t[0] += c
        if dd >= lo30 - timedelta(days=1):
            e["cost30"] += c
            t[1] += c
        if dd >= w0:
            k = min(11, int((dd - w0).days // 7))
            e["weeks"][k] += c
            t[2][k] += c
        if proj.endswith(MARK[0]):
            e["client_excluded"] = True
    for e in out.values():
        e["sessions"] = len(e["sessions"])
        tot = sys_tot[e["system"]]
        e["share_all"] = e["cost"] / tot[0] if tot[0] else 0
        e["share30"] = e["cost30"] / tot[1] if tot[1] else 0
    return out, w0


SPANS = (("7", 6, 28), ("30", 24, 30), ("90", 24, 90))  # (key, hours per column, columns)
SPAN_LABEL = {"7": "۷ روز اخیر، هر ستون شش ساعت", "30": "۳۰ روز اخیر، هر ستون یک روز", "90": "۹۰ روز اخیر، هر ستون یک روز"}


def projects_timeline(conn, now):
    """For the panel's charts «مصرف هر پروژه در طول زمان» (2026-10-07, asked for by the owner to tell the aliases apart):
    per span, the column boundaries, and per (system, pid) the API-equivalent dollars, the sessions and the days with use in
    each column, plus each system's total per column. Ten-minute groups, so a column edge at local midnight is exact to the
    ten minutes even though the ledger is in UTC."""
    pricer = eng.Pricer(eng.load_prices())
    pricer.learn(conn)
    smap = {(sy, s): p for sy, s, p in conn.execute("SELECT system, session, pid FROM session_projects")}
    out = {}
    for key, step, n in SPANS:
        if step == 6:
            last = now.replace(hour=now.hour // 6 * 6, minute=0, second=0, microsecond=0)
        else:
            last = now.replace(hour=0, minute=0, second=0, microsecond=0)
        start = last - timedelta(hours=step * (n - 1))
        out[key] = {"step": step, "start": start, "cols": [(start + timedelta(hours=step * i), start + timedelta(hours=step * (i + 1))) for i in range(n)],
                    "rows": {}, "tot": {}}
    lo = min(v["start"] for v in out.values())
    conv = {}
    q = ("SELECT project, session, model, speed, substr(ts,1,15), SUM(input), SUM(output), SUM(cache_write_5m), SUM(cache_write_1h), "
         "SUM(cache_read) FROM responses WHERE ts >= ? GROUP BY project, session, model, speed, substr(ts,1,15)")
    for proj, sess, model, speed, k10, i, o, w5, w1, rd in conn.execute(q, (eng.to_utc_str(lo),)):
        t = conv.get(k10)
        if t is None:
            t = conv[k10] = eng.local(k10 + "0:00Z")
        sy = proj[:-len(MARK[0])] if proj.endswith(MARK[0]) else proj
        c, _ = pricer.cost(model, i, o, w5, w1, rd, speed)
        if c <= 0:
            continue
        pk = (sy, smap.get((sy, sess)))
        for v in out.values():
            j = int((t - v["start"]).total_seconds() // (v["step"] * 3600))
            if not 0 <= j < len(v["cols"]):
                continue
            n = len(v["cols"])
            e = v["rows"].setdefault(pk, {"c": [0.0] * n, "s": [set() for _ in range(n)], "days": set()})
            e["c"][j] += c
            e["s"][j].add(sess)
            e["days"].add(t.date())
            v["tot"].setdefault(sy, [0.0] * n)[j] += c
    return out


def _timeline_html(sy, ps, TL, c):
    """One system's charts, one per span (only the chosen one is shown): a row per project in the order of the table under
    it, each column as tall as that stretch's usage against the project's busiest column, so a small project's working
    times show as plainly as a large one's; its size is in the line under its name."""
    esc, fa = rr.esc, rr.fa
    out = ""
    for key, step, n in SPANS:
        v = TL[key]
        B = v["cols"]
        tot = v["tot"].get(sy) or [0.0] * n
        whole = sum(tot)

        def when(i):
            a, b = B[i]
            if step == 6:
                return f"{rr.jfull(a)}، {rr.hm(a)} تا {rr.hm(b) if b.hour else '۲۴:۰۰'}"
            return rr.jfull(a)
        rows = ""
        for e in ps:
            pk = (sy, e["pid"])
            r = v["rows"].get(pk)
            k = f"{sy}{SEP}{e['pid']}" if e["pid"] else ""
            cfg = c["projects"].get(k) or {}
            alias = f"پروژهٔ {fa(e['num'] or 0)}" if e["pid"] else "پروژهٔ نامعلوم"
            nm = cfg.get("name") or ""
            off = cfg.get("exclude") or e["client_excluded"]
            lab = (f'<span>{alias} <span class="tln" data-k="{esc(k)}">{esc(nm)}</span></span>')
            if not r or not sum(r["c"]):
                rows += (f'<div class="tlr empty{" off" if off else ""}"><div class="tll">{lab}</div>'
                         f'<div class="st">در این بازه کاری نداشته است.</div></div>')
                continue
            mx = max(r["c"]) or 1
            tip_nm = alias + (f" ({nm})" if nm else "")
            cols = ""
            for i in range(n):
                d0 = " d0" if step == 6 and i and B[i][0].hour == 0 else ""
                if r["c"][i] <= 0:
                    cols += f'<span class="tlk{d0}" data-tip="{esc(tip_nm + " · " + when(i) + ": بی‌کار")}"></span>'
                    continue
                sh = r["c"][i] / tot[i] if tot[i] else 0
                ns = len(r["s"][i])
                tip = f"{tip_nm} · {when(i)}: {rr.share(sh)} از مصرف {sy} در این {'شش ساعت' if step == 6 else 'روز'}، {fa(ns)} نشست"
                cols += f'<span class="tlk{d0}" data-tip="{esc(tip)}"><i style="height:{max(r["c"][i] / mx * 100, 4):.1f}%"></i></span>'
            ses = len(set().union(*r["s"]))
            st = (f"{rr.share(sum(r['c']) / whole if whole else 0)} از مصرف <bdi class=\"lat\">{esc(sy)}</bdi> در این بازه · "
                  f"{fa(ses)} نشست · {fa(len(r['days']))} روز کار")
            rows += (f'<div class="tlr{" off" if off else ""}"><div class="tll">{lab}<span class="st">{st}</span></div>'
                     f'<div class="tlg">{cols}</div></div>')
        # the time axis: with 6-hour columns one label per day, centred under its columns; with days, every few days
        if step == 6:
            groups = []
            for i in range(n):
                if groups and B[i][0].date() == B[groups[-1][0]][0].date():
                    groups[-1][1] += 1
                else:
                    groups.append([i, 1])
            every = 1
        else:
            groups = [[i, 1] for i in range(n)]
            every = 1 if n <= 16 else 3 if n <= 45 else 7
        xl, lastm, shown = "", None, 0
        for i, kk in groups:
            t0 = B[i][0]
            if (step != 6 and (n - 1 - i) % every) or (step == 6 and kk < 2):
                xl += f'<span style="flex:{kk} {kk} 0"></span>'
                continue
            m = rr.g2j(t0.year, t0.month, t0.day)[1]
            xl += (f'<span class="{"a2" if shown % 2 and m == lastm else ""}" style="flex:{kk} {kk} 0">'
                   f'{rr.jdm(t0) if m != lastm else fa(rr.g2j(t0.year, t0.month, t0.day)[2], 0, False)}</span>')
            lastm, shown = m, shown + 1
        rows += f'<div class="tlr ax"><span></span><div class="tlx">{xl}</div></div>'
        out += f'<div class="tlv" data-span="{key}"{"" if key == "30" else " hidden"}>{rows}</div>'
    return f'<h3>مصرف هر پروژه در طول زمان</h3>{out}<h3>تنظیم پروژه‌ها</h3>'


TIMELINE_JS = """<div id="tip"></div><script>
(function(){
var tip=document.getElementById("tip");
function show(e,t){tip.textContent=t;tip.style.display="block";var w=tip.offsetWidth;
 tip.style.left=Math.min(Math.max(8,e.clientX-w/2),window.innerWidth-w-8)+"px";tip.style.top=Math.max(8,e.clientY-tip.offsetHeight-14)+"px"}
function hide(){tip.style.display="none"}
document.querySelectorAll("[data-tip]").forEach(function(n){var t=n.getAttribute("data-tip");
 n.addEventListener("pointermove",function(e){show(e,t)});n.addEventListener("pointerdown",function(e){show(e,t)});n.addEventListener("pointerleave",hide)});
document.addEventListener("scroll",hide,{passive:true});
function pick(k){document.querySelectorAll(".tlv").forEach(function(v){v.hidden=v.getAttribute("data-span")!==k});
 document.querySelectorAll(".tlbar button").forEach(function(b){b.setAttribute("aria-pressed",b.getAttribute("data-span")===k?"true":"false")});
 try{localStorage.setItem("radar-tl-span",k)}catch(e){}}
document.querySelectorAll(".tlbar button").forEach(function(b){b.addEventListener("click",function(){pick(b.getAttribute("data-span"))})});
try{var k=localStorage.getItem("radar-tl-span");if(k&&document.querySelector('.tlbar button[data-span="'+k+'"]'))pick(k)}catch(e){}
document.querySelectorAll("input[data-k]").forEach(function(inp){inp.addEventListener("input",function(){var k=inp.getAttribute("data-k");
 document.querySelectorAll(".tln").forEach(function(l){if(l.getAttribute("data-k")===k)l.textContent=inp.value})})});
})();
</script>"""


PANEL_CSS = """<style>
.fp-intro{color:var(--ink2);font-size:.93rem;margin:0 0 16px}
.fp-msg{border-radius:10px;padding:10px 16px;margin:0 0 16px;font-weight:600}
.fp-msg.ok{background:var(--ok-bg);color:var(--ok)}.fp-msg.err{background:var(--crit-bg);color:var(--crit)}
input[type=text],select{font:inherit;font-size:.9rem;padding:4px 8px;border:1px solid var(--border);border-radius:7px;background:var(--surface);color:var(--ink);max-width:100%}
input.d{width:8.5em;direction:ltr;text-align:center}input.nm{width:13em}
.fp-save{position:sticky;bottom:0;background:var(--page);padding:12px 0;display:flex;gap:14px;align-items:center;border-top:1px solid var(--border);z-index:3}
.fp-save button{font:inherit;font-weight:700;padding:8px 26px;border-radius:9px;border:0;background:#1d4f91;color:#fff;cursor:pointer}
.fp-save span{color:var(--muted);font-size:.86rem}
.spark{display:inline-flex;gap:2px;align-items:flex-end;height:26px;direction:ltr;vertical-align:middle}
.spark i{display:block;width:6px;background:#2a78d6;border-radius:2px 2px 0 0;min-height:1px;opacity:.85}
.spark i.z{background:var(--border)}
.sh{display:inline-block;height:8px;background:#2a78d6;border-radius:3px;vertical-align:middle;margin-inline-end:6px}
tr.off td{color:var(--muted)}
.hint{color:var(--muted);font-size:.82rem}
td.al,td label{white-space:nowrap}
h3{font-size:1rem;margin:18px 0 6px}
.tlbar{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:6px 0 2px}
.tlbar span{color:var(--ink2);font-size:.88rem;margin-inline-end:4px}
.tlbar button{font:inherit;font-size:.85rem;padding:3px 12px;border-radius:7px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer}
.tlbar button[aria-pressed=true]{background:#1d4f91;color:#fff;border-color:#1d4f91}
.tlr{display:grid;grid-template-columns:minmax(9em,15em) minmax(0,1fr);gap:4px 12px;align-items:end;padding:10px 0 4px;border-top:1px solid var(--border)}
.tlr.ax{border-top:0;padding-top:0}.tlr.empty{align-items:center;padding:6px 0}
.tll{display:flex;flex-direction:column;gap:1px;font-size:.88rem;font-weight:600;min-width:0}
.tln{font-weight:700}.tln:not(:empty)::before{content:"· ";font-weight:400;color:var(--muted)}
.tlr .st{font-weight:400;font-size:.76rem;color:var(--muted);line-height:1.5}
.tlg{display:flex;direction:ltr;align-items:flex-end;gap:2px;height:64px;border-bottom:1px solid var(--border);min-width:0}
.tlk{flex:1 1 0;min-width:0;height:100%;display:flex;align-items:flex-end}
.tlk.d0{margin-left:3px}
.tlk i{display:block;width:100%;background:#2a78d6;border-radius:2px 2px 0 0}
.tlr.off .tlk i{background:var(--muted)}.tlr.off .tll{color:var(--muted)}
.tlx{display:flex;direction:ltr;gap:2px;font-size:.72rem;color:var(--muted);min-width:0}
.tlx span{min-width:0;text-align:center;white-space:nowrap;overflow:visible;direction:rtl}
#tip{position:fixed;z-index:9;display:none;background:#14171c;color:#fff;font-size:.8rem;line-height:1.5;padding:5px 9px;border-radius:7px;pointer-events:none;max-width:320px;direction:rtl}
@media (max-width:560px){.tlr{grid-template-columns:minmax(0,1fr)}.tll{flex-direction:row;flex-wrap:wrap;gap:2px 10px;align-items:baseline}.tlg{gap:1px;height:56px}.tlx span.a2{visibility:hidden}}
</style>"""


def _fund_select(name, c, cur, none_label):
    o = f'<option value=""{" selected" if not cur else ""}>{html.escape(none_label)}</option>'
    o += "".join(f'<option value="{html.escape(f["id"])}"{" selected" if f["id"] == cur else ""}>{html.escape(f["name"])}</option>' for f in c["funds"])
    return f'<select name="{name}">{o}</select>'


def _date_input(name, v):
    return (f'<input type="text" class="d" name="{name}" value="{html.escape(v or "")}" placeholder="از آغاز" inputmode="numeric" '
            'pattern="[0-9۰-۹]{4}[-/][0-9۰-۹]{1,2}[-/][0-9۰-۹]{1,2}" title="روز شمسی، مانند 1405-07-01؛ خالی یعنی از آغاز">')


def panel_page(conn, systems, accounts, now, css, nav, msg=None):
    """The page /funds: sources, rules for a whole system or account, and every project of every system."""
    c = load()
    esc, fa = rr.esc, rr.fa
    projects, w0 = projects_overview(conn, now)
    TL = projects_timeline(conn, now)
    msg_html = ""
    if msg == "saved":
        msg_html = '<div class="fp-msg ok">ذخیره شد. صفحه‌های گزارش با این تنظیمات از نو ساخته می‌شوند؛ نخستین بار چند ثانیه طول می‌کشد.</div>'
    elif msg:
        msg_html = f'<div class="fp-msg err">{esc(msg)}</div>'

    rows = ""
    for i, f in enumerate(c["funds"]):
        rows += (f'<tr><td><input type="hidden" name="fid_{i}" value="{esc(f["id"])}"><input type="text" class="nm" name="fname_{i}" value="{esc(f["name"])}" maxlength="60"></td>'
                 f'<td><label><input type="checkbox" name="fdel_{i}" value="1"> حذف</label></td></tr>')
    rows += ('<tr><td><input type="text" class="nm" name="fnew" value="" maxlength="60" placeholder="نام منبع تازه، مانند فاند دانشگاه"></td>'
             '<td class="hint">با ذخیره افزوده می‌شود</td></tr>')
    rows += (f'<tr><td><input type="text" class="nm" name="fdef" value="{esc(c["default_name"])}" maxlength="60"></td>'
             '<td class="hint">منبع پیش‌فرض: هر مصرفی که هیچ قاعده‌ای نگرفته است</td></tr>')
    funds_sec = (f'<section><h2>منبع‌های مالی</h2><p class="hint">با حذف یک منبع، قاعده‌هایش هم پاک می‌شوند و مصرف آن به قاعدهٔ بعدی یا منبع پیش‌فرض می‌رسد.</p>'
                 f'<table><thead><tr><th>نام</th><th></th></tr></thead><tbody>{rows}</tbody></table></section>')

    srows = ""
    for i, sy in enumerate(systems):
        r = c["systems"].get(sy) or {}
        srows += (f'<tr><td><input type="hidden" name="sname_{i}" value="{esc(sy)}"><bdi class="lat">{esc(sy)}</bdi></td>'
                  f'<td>{_fund_select(f"sfund_{i}", c, r.get("fund"), "بی‌قاعده")}</td><td>{_date_input(f"sfrom_{i}", r.get("from"))}</td></tr>')
    arows = ""
    for i, a in enumerate(accounts):
        r = c["accounts"].get(a["id"]) or {}
        arows += (f'<tr><td><input type="hidden" name="aid_{i}" value="{esc(a["id"])}">{esc(a["name"])}'
                  + (f' <span class="hint">({esc(a["plan"])})</span>' if a.get("plan") else "")
                  + f'</td><td>{_fund_select(f"afund_{i}", c, r.get("fund"), "بی‌قاعده")}</td><td>{_date_input(f"afrom_{i}", r.get("from"))}</td></tr>')
    rules_sec = ('<section><h2>قاعده برای کل یک سیستم یا کل یک حساب</h2><p class="hint">همهٔ مصرف آن سیستم یا حساب، از روزی که می‌نویسید، سهم منبعی است که انتخاب می‌کنید؛ '
                 'مگر پروژه‌ای که در جدول پروژه‌ها منبع جدایی گرفته است. روز را شمسی بنویسید، مانند 1405-07-01؛ خالی یعنی از آغاز.</p>'
                 f'<table><thead><tr><th>سیستم</th><th>منبع مالی</th><th>از روز</th></tr></thead><tbody>{srows}</tbody></table>'
                 + (f'<table style="margin-top:14px"><thead><tr><th>حساب</th><th>منبع مالی</th><th>از روز</th></tr></thead><tbody>{arows}</tbody></table>' if arows else "")
                 + '</section>')

    psecs = ""
    j = 0
    for sy in systems:
        ps = [e for e in projects.values() if e["system"] == sy]
        if not ps:
            continue
        ps.sort(key=lambda e: e["last"] or "", reverse=True)
        prow = ""
        for e in ps:
            if not e["pid"]:
                prow += (f'<tr class="off"><td>پروژهٔ نامعلوم</td><td colspan="4" class="hint">نشست‌هایی که سیستم هنوز پروژه‌شان را نفرستاده است '
                         f'(ابزار ارسال آن سیستم کهنه است، یا هنوز نوبت ارسالش نرسیده)</td>'
                         f'<td class="n">{fa(e["sessions"])}</td><td></td><td></td><td class="n">{rr.share(e["share30"])}</td></tr>')
                continue
            key = f"{sy}{SEP}{e['pid']}"
            r = c["projects"].get(key) or {}
            first, last = eng.local(e["first"]), eng.local(e["last"])
            mx = max(e["weeks"]) or 1
            spark = "".join(f'<i class="{"z" if not v else ""}" style="height:{max(v / mx * 100, 4):.0f}%" title="{esc(rr.jdm(w0 + timedelta(days=7 * k)))}"></i>'
                            for k, v in enumerate(e["weeks"]))
            excl = ('<span class="hint">روی خود سیستم کنار گذاشته شده است</span>' if e["client_excluded"] and not r.get("exclude")
                    else f'<label><input type="checkbox" name="pex_{j}" value="1"{" checked" if r.get("exclude") else ""}> کنار گذاشته شود</label>')
            prow += (f'<tr{" class=off" if r.get("exclude") or e["client_excluded"] else ""}><td class="al"><input type="hidden" name="pkey_{j}" value="{esc(key)}">'
                     f'پروژهٔ {fa(e["num"] or 0)}</td>'
                     f'<td><input type="text" class="nm" name="pname_{j}" data-k="{esc(key)}" value="{esc(r.get("name") or "")}" maxlength="60" placeholder="نام در گزارش"></td>'
                     f'<td>{_fund_select(f"pfund_{j}", c, r.get("fund"), "طبق قاعدهٔ سیستم")}</td><td>{_date_input(f"pfrom_{j}", r.get("from"))}</td>'
                     f'<td>{excl}</td><td class="n">{fa(e["sessions"])}</td>'
                     f'<td class="n">{rr.jdm(first)} تا {rr.jdm(last)}</td><td><span class="spark">{spark}</span></td>'
                     f'<td class="n"><span class="sh" style="width:{e["share30"] * 60:.0f}px"></span>{rr.share(e["share30"])}'
                     f'<span class="hint"> · کل: {rr.share(e["share_all"])}</span></td></tr>')
            j += 1
        psecs += (f'<section><h2>پروژه‌های <bdi class="lat">{esc(sy)}</bdi></h2>{_timeline_html(sy, ps, TL, c)}'
                  f'<table><thead><tr><th>پروژه</th><th>نام در گزارش</th><th>منبع مالی</th><th>از روز</th><th>کنار گذاشتن</th><th>نشست‌ها</th>'
                  f'<th>نخستین و آخرین کار</th><th>۱۲ هفتهٔ اخیر</th><th>سهم از مصرف سیستم در ۳۰ روز اخیر</th></tr></thead><tbody>{prow}</tbody></table></section>')
    if psecs:
        psecs = ('<section><h2>شناختن پروژه‌ها</h2><p class="hint">زیر نام هر سیستم، نمودار «مصرف هر پروژه در طول زمان» آمده است: هر ردیف یک پروژه است، '
                 'به همان ترتیب جدول زیرش، و هر ستون یک روز یا شش ساعت. بلندی ستون مصرف آن روز را نسبت به پرکارترین روز همان پروژه نشان می‌دهد، '
                 'پس روزهای کار یک پروژهٔ کوچک هم دیده می‌شود؛ اندازهٔ پروژه در سطر زیر نامش آمده است. با بردن نشانگر روی هر ستون، تاریخ، سهم آن پروژه '
                 'از مصرف همان سیستم و تعداد نشست‌ها دیده می‌شود. نامی که در جدول می‌نویسید همان لحظه کنار ردیف نمودار هم می‌آید.</p>'
                 '<div class="tlbar"><span>بازهٔ نمودارها:</span>'
                 + "".join(f'<button type="button" data-span="{k}" aria-pressed="{"true" if k == "30" else "false"}">{SPAN_LABEL[k]}</button>' for k, _, _ in SPANS)
                 + '</div></section>' + psecs)
    if not psecs:
        psecs = ('<section><h2>پروژه‌ها</h2><p>هنوز هیچ سیستمی فهرست پروژه‌هایش را نفرستاده است. هر سیستم پس از یک بار <code>git pull</code> '
                 'در پوشهٔ ابزار، از نوبت بعدی ارسال آن را می‌فرستد.</p></section>')

    intro = ('<p class="fp-intro">مصرف هر پاسخ با این ترتیب به یک منبع نسبت داده می‌شود: اول منبع پروژه، بعد قاعدهٔ سیستم، بعد قاعدهٔ حساب، و اگر هیچ‌کدام نبود، منبع پیش‌فرض. '
             'پروژه‌ها با نام مستعار آمده‌اند، چون نام پوشه‌ها هرگز از سیستم‌ها بیرون نمی‌آید؛ از روی زمان کار و مقدار مصرف شناخته می‌شوند، و هر نامی که بنویسید '
             'فقط روی همین سرور می‌ماند. پروژه‌ای که روی دو سیستم دنبال می‌شود، اگر روی هر دو یک نام بگیرد، در گزارش یک‌جا شمرده می‌شود. '
             'قاعده‌ها هنگام ساختن گزارش اعمال می‌شوند، پس مصرف گذشته را هم از روزی که می‌نویسید جابه‌جا می‌کنند.</p>')
    form = (f'<form method="post" action="/funds">{funds_sec}{rules_sec}{psecs}'
            '<div class="fp-save"><button type="submit">ذخیره</button><span>همهٔ تغییرهای این صفحه با هم ذخیره می‌شوند.</span></div></form>')
    ln = now
    return ("<!doctype html><html lang=fa dir=rtl><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>منابع مالی و پروژه‌ها</title>{rr.font_css('/font/vazirmatn.woff2')}{css}{PANEL_CSS}</head><body><div class=wrap>{nav}"
            f'<h1>منابع مالی و پروژه‌ها</h1><p class="sub">{rr.jfull(ln)}، ساعت {rr.hm(ln)}</p>{msg_html}{intro}{form}</div>{TIMELINE_JS}</body></html>')


def apply_form(form, systems, account_ids):
    """The posted panel -> (new settings, the number of days that were not valid and were left out)."""
    old = load()
    bad = 0

    def g(k):
        return (form.get(k) or "").strip()
    funds = []
    for i in range(MAX_FUNDS * 2):
        fid = g(f"fid_{i}")
        if not fid:
            continue
        if g(f"fdel_{i}"):
            continue
        name = g(f"fname_{i}")[:60] or next((f["name"] for f in old["funds"] if f["id"] == fid), "")
        if name:
            funds.append({"id": fid, "name": name})
    if g("fnew") and len(funds) < MAX_FUNDS:
        funds.append({"id": "f" + secrets.token_hex(4), "name": g("fnew")[:60]})
    ids = {f["id"] for f in funds}

    def when(k):
        nonlocal bad
        v = g(k)
        if not v:
            return None
        if day(v) is None:
            bad += 1
            return None
        y, m, d = jalali.parse_jdate(v)
        return f"{y:04d}-{m:02d}-{d:02d}"

    def rule(fk, dk):
        f = g(fk)
        return {"fund": f, "from": when(dk)} if f in ids else None
    sysr = {}
    for i in range(len(systems) + 50):
        sy = g(f"sname_{i}")
        if sy and sy in systems:
            r = rule(f"sfund_{i}", f"sfrom_{i}")
            if r:
                sysr[sy] = r
    accr = {}
    for i in range(len(account_ids) + 20):
        a = g(f"aid_{i}")
        if a and a in account_ids:
            r = rule(f"afund_{i}", f"afrom_{i}")
            if r:
                accr[a] = r
    prj = {k: v for k, v in old["projects"].items()}  # projects not on the page (a system gone quiet) keep their settings
    i = 0
    while g(f"pkey_{i}"):
        k = g(f"pkey_{i}")
        if SEP in k and k.split(SEP, 1)[0] in systems:
            r = rule(f"pfund_{i}", f"pfrom_{i}") or {}
            nm = g(f"pname_{i}")[:60]
            v = {**r, **({"name": nm} if nm else {}), **({"exclude": True} if g(f"pex_{i}") else {})}
            if v:
                prj[k] = v
            else:
                prj.pop(k, None)
        i += 1
    prj = {k: ({kk: vv for kk, vv in v.items() if kk not in ("fund", "from")} if v.get("fund") not in ids else v) for k, v in prj.items()}
    prj = {k: v for k, v in prj.items() if v}
    return {"funds": funds, "default_name": g("fdef")[:60] or old["default_name"], "projects": prj, "systems": sysr, "accounts": accr}, bad


# ---------------------------------------------------------------- one resolver per build, kept while nothing changes
_RES = {"key": None, "r": None}
_RES_LOCK = threading.Lock()


def resolver(conn_factory, default_account, seq):
    """The Resolver for the current funds.json and session map; rebuilt after a save or a push."""
    key = (stamp(), seq, default_account)
    with _RES_LOCK:
        if _RES["key"] == key:
            return _RES["r"]
    conn = conn_factory()
    try:
        r = Resolver(conn, load(), default_account, MARK[0])
    finally:
        conn.close()
    with _RES_LOCK:
        _RES.update(key=key, r=r)
    return r
