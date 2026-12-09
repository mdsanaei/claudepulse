"""«هزینهٔ سیستم‌ها» (/costs) on the central report (2026-12-06, the owner's request).

For every billing month of an account (from one renewal to the next), each system's usage as % of the month's capacity and
its share of the month's usage (the engine's billing_months: each response at the rate of its own Claude window, so the
shares are of the limit actually used, not of API prices). The owner sets, per month, the dollar amount he paid and the
dollar-to-Toman rate; each system's cost is its share × the amount, in dollars, and × the rate in Toman. The shares of a
month always add up to the whole amount (the owner's choice: «By share of usage», not by % of capacity with an unused row).
A month with no amount set uses the plan's price for that month and says so; a month with no rate has no Toman figures.

Who sees it (the owner's choice: every viewer): the owner sees and sets everything; a viewer of every system sees it read
only; a viewer of one system sees only that system's row of each month. Usage of a system's left-out projects counts toward
that system: the capacity it used was paid for.

Settings: DIR/month-costs.json, {"accounts": {"<account id or ->": {"<month start YYYY-MM-DD>": {"usd": n, "rate": n}}}}.
"""
import html
import json
import os
import re
import threading
import time
from datetime import datetime

from pulse import report_render as rr
from pulse import usage_engine as eng

FILE = [None]
FONT_URL = ["/font/vazirmatn.woff2"]  # report_server.FONT_URL, set by central_server.setup()
LOCK = threading.Lock()
CACHE = {}          # (account, grouped) -> {"stamp", "t", "v"}
FRESH_S = 10 * 60   # pushes arrive every 5 minutes: recompute at most every 10 minutes, as the report pages are
MAX_USD = 100000
MAX_RATE = 100000000
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def load():
    c = eng.load_json(FILE[0], None) or {}
    out = {}
    for a, ms in (c.get("accounts") or {}).items():
        if isinstance(ms, dict):
            out[a] = {k: {f: float(v[f]) for f in ("usd", "rate") if isinstance(v.get(f), (int, float)) and v[f] > 0}
                      for k, v in ms.items() if isinstance(v, dict)}
    return {"accounts": out}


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


def acct_key(a):
    return a or "-"


def month_key(m):
    return m["start"][:10]


def num(s):
    """A number as the owner may type it: Persian or Arabic digits, «٬» or «,» between thousands, «٫» or «.» before the
    decimals, spaces. None for an empty field; ValueError for anything else."""
    s = (s or "").translate(DIGITS).strip()
    s = re.sub(r"[\s,٬'’]", "", s).replace("٫", ".").replace("/", ".")
    if not s:
        return None
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        raise ValueError(s)
    return float(s)


def apply(form, account, labels):
    """The owner's form: `usd_<month>` and `rate_<month>` for each month in `labels` ({month key: its name}). An empty field
    removes that value. Returns None once saved, or (the field at fault, an error text) with nothing saved."""
    c = load()
    mine = dict(c["accounts"].get(acct_key(account)) or {})
    for k, label in labels.items():
        e = dict(mine.get(k) or {})
        for f, top, what in (("usd", MAX_USD, "مبلغ"), ("rate", MAX_RATE, "نرخ دلار")):
            name = f"{f}_{k}"
            if name not in form:
                continue
            raw = form[name]
            try:
                v = num(raw)
            except ValueError:
                return name, (f"ذخیره نشد: {what} ماه «{label}» عدد درست نیست («{raw.strip()[:30]}»). فقط عدد بنویسید، مثلاً ۲۰۰ یا ۲۰۰٫۵؛ "
                              "ارقام فارسی و لاتین و جداکنندهٔ هزارگان هر دو پذیرفته می‌شوند. هیچ‌چیز ذخیره نشد.")
            if v is not None and not 0 < v <= top:
                return name, f"ذخیره نشد: {what} ماه «{label}» باید بیشتر از صفر و حداکثر {rr.fa(top)} باشد. هیچ‌چیز ذخیره نشد."
            if v is None:
                e.pop(f, None)
            else:
                e[f] = v
        if e:
            mine[k] = e
        else:
            mine.pop(k, None)
    c["accounts"][acct_key(account)] = mine
    with LOCK:
        save(c)
    return None


def months_of(compute, ckey, stamp_, guard=None):
    """The engine's billing_months for one account and grouping (`compute()`), kept until the settings change. Once older than
    FRESH_S it is still served at once and recomputed in the background (one at a time per key, under `guard`, the viewer's
    one-build-at-a-time lock), since on the server it takes about 20 s (2026-12-09, the first deploy); only a key never
    computed, or one whose settings changed, makes the request wait."""
    with LOCK:
        e = CACHE.get(ckey)
        if e and e["stamp"] == stamp_:
            if time.time() - e["t"] >= FRESH_S and not e.get("busy"):
                e["busy"] = True
                threading.Thread(target=_refresh, args=(compute, ckey, stamp_, guard), daemon=True).start()
            return e["v"]
    return _refresh(compute, ckey, stamp_, guard)


def _refresh(compute, ckey, stamp_, guard):
    try:
        if guard is not None:
            with guard:
                v = compute()
        else:
            v = compute()
    except Exception:
        with LOCK:
            if ckey in CACHE:
                CACHE[ckey]["busy"] = False
        raise
    with LOCK:
        CACHE[ckey] = {"stamp": stamp_, "t": time.time(), "v": v}
        for k in sorted(CACHE, key=lambda k: CACHE[k]["t"])[:-8]:
            CACHE.pop(k, None)
    return v


def spread(vals, total, unit):
    """`vals` (adding up to `total`) rounded to multiples of `unit` so that they still add up to `total` rounded the same way
    (largest remainder): a month's column of cents, Toman or tenths of a percent always meets its «جمع» row."""
    n = round(total / unit)
    q = [v / unit for v in vals]
    fl = [int(x // 1) for x in q]
    for i in sorted(range(len(q)), key=lambda i: -(q[i] - fl[i]))[:max(0, n - sum(fl))]:
        fl[i] += 1
    return [x * unit for x in fl]


def label(a, b):
    """«۱ آذر تا ۱ دی ۱۴۰۵»."""
    return f"{rr.jdm(a)} تا {rr.jdm(b)} {rr.fa(rr.g2j(b.year, b.month, b.day)[0], 0, False)}"


def view(res, only=None):
    """What the page shows: each month with its amount, rate and every (or only the one) system's % of capacity, share and
    cost, rounded so that each column meets its total; and each system's totals over the months."""
    set_ = load()["accounts"].get(acct_key(res["account"])) or {}
    months, tot = [], {}
    for m in res["months"]:
        k = month_key(m)
        given = set_.get(k) or {}
        usd = given.get("usd")
        src = "set" if usd else None
        if usd is None and m.get("plan_usd"):
            usd, src = round(m["plan_usd"], 2), "plan"
        rate = given.get("rate")
        R = m["rows"]
        shares = spread([r["share"] for r in R], 1.0, 0.001) if R else []
        cents = spread([usd * r["share"] for r in R], usd, 0.01) if R and usd else [None] * len(R)
        toman = spread([c * rate for c in cents], usd * rate, 1) if R and usd and rate else [None] * len(R)
        rows = []
        for r, sh, cu, tm in zip(R, shares, cents, toman):
            if only and r["key"] != only:
                continue
            rows.append({"name": r["key"], "pct": r["pct_points"], "share": sh, "usd": cu, "toman": tm})
            t = tot.setdefault(r["key"], {"name": r["key"], "usd": 0.0, "toman": 0.0, "months": 0})
            t["months"] += 1
            t["usd"] += cu or 0.0
            t["toman"] += tm or 0.0
        a, b = datetime.strptime(m["start"], eng.FMT), datetime.strptime(m["end"], eng.FMT)
        months.append({"key": k, "label": label(a, b), "start": a, "end": b, "partial": m["partial"], "days": m["days"],
                       "days_elapsed": m["days_elapsed"], "used_pct": m["pct_points"], "capacity_weeks": m["capacity_weeks"],
                       "approx": m["approx"], "plan_usd": m.get("plan_usd"), "usd": usd, "usd_src": src, "given_usd": given.get("usd"),
                       "rate": rate, "toman": usd * rate if usd and rate else None, "rows": rows, "has_usage": bool(R)})
    return {"account": res["account"], "months": months, "totals": sorted(tot.values(), key=lambda t: -t["usd"])}


# ---------------------------------------------------------------- the page (2026-12-06, drawn first as a design and built to it)
PAGE_CSS = """<style>
td.n.cost{font-weight:700}td.n .v{display:inline-block}
td small,.tv small{font-weight:400;color:var(--muted);font-size:.8rem}
tr.total td{border-top:2px solid var(--border);font-weight:800}
.tiles .tile .tv{font-size:1.3rem}
.fld .in{display:flex;align-items:center;gap:8px;margin:4px 0}
.fld input.amt{width:100%;max-width:11em;font:inherit;font-size:1.15rem;font-weight:700;padding:6px 10px;text-align:left;
 background:var(--surface);color:var(--ink);border:1px solid var(--border);border-radius:8px}
.fld .u{color:var(--muted);font-size:.88rem}
.fld.miss{border-color:var(--crit)}
input[aria-invalid=true]{border-color:var(--crit);box-shadow:0 0 0 3px var(--crit-bg)}
input::placeholder{color:var(--muted);font-weight:400}
.verdict.n-warn{--b:#d99a00}.verdict.n-crit{--b:var(--crit)}
.verdict{margin:0 0 14px}
section.month h2{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
section.month .sub{margin:0 0 12px}
.acct{display:flex;flex-wrap:wrap;gap:10px;align-items:center;margin:0 0 16px}
.acct label{font-weight:700}
.acct select{font:inherit;padding:4px 8px;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--ink)}
.sh{display:inline-block;height:8px;background:#2a78d6;border-radius:3px;vertical-align:middle;margin-inline-end:6px;opacity:.85}
.hint{color:var(--muted);font-size:.82rem}
.fp-msg{border-radius:10px;padding:10px 16px;margin:0 0 16px;font-weight:600}
.fp-msg.ok{background:var(--ok-bg);color:var(--ok)}.fp-msg.err{background:var(--crit-bg);color:var(--crit)}
.fp-save{position:sticky;bottom:0;background:var(--page);padding:12px 0;display:flex;gap:14px;align-items:center;border-top:1px solid var(--border);z-index:3;margin-top:6px}
.fp-save button{font:inherit;font-weight:700;padding:8px 26px;border-radius:9px;border:0;background:#1d4f91;color:#fff;cursor:pointer}
.fp-save span{color:var(--muted);font-size:.86rem}
a{color:#1d4f91}@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) a{color:#8db7f0}}:root[data-theme="dark"] a{color:#8db7f0}
.site a.sl{color:var(--nav-strong)}
@media (max-width:760px){
 td.n .v{display:inline-flex;align-items:center;gap:4px;flex-wrap:wrap;justify-content:flex-end}
 td::before{font-weight:400}
 tr.total{background:var(--page);border-radius:8px;padding:8px}
 tr.total td{border-top:0}
 .wrap{padding:14px 10px 40px}section{padding:14px 12px}
 .fp-save{flex-wrap:wrap}
}
</style>"""

esc = html.escape


def pct(x):
    if x is None:
        return "—"
    if 0 < x < 0.05:
        return "کمتر از ۰٫۱٪"
    return rr.fa(x, 1) + "٪"


def money(x, d):
    return "—" if x is None else rr.fa(x, d)


def plain(x, d):
    """A value for an input box: Persian digits and «٬», no trailing zeros."""
    if x is None:
        return ""
    return rr.fa(x, d if x != int(x) else 0)


def page(V, sys_css, nav, owner=False, scope=None, account=None, accounts=(), current=None, saved=False, err=None, form=None):
    """/costs: one section per billing month, newest first (three tiles: the month's usage, its amount, its rate; then a
    table of the systems), the totals over every month and how it is counted. The owner's amounts and rates are inputs of one
    form with one save button; everyone else reads them."""
    bad, msg = err if err else (None, None)
    form = form or {}
    head = ('<h1>هزینهٔ سیستم‌ها</h1><p class="sub">هر ماه اشتراک (از یک تمدید تا تمدید بعدی) چقدر از ظرفیت و چند دلار و تومان '
            + ("به سیستم شما می‌رسد.</p>" if scope else "به هر سیستم می‌رسد.</p>"))
    if accounts:
        o = "".join(f'<option value="{esc(x["href"])}"{" selected" if x["id"] == current else ""}>'
                    f'{esc(x["name"] + (" (" + x["plan"] + ")" if x.get("plan") else ""))}</option>' for x in accounts)
        head += ('<div class="acct"><label for="acct">حساب Claude</label>'
                 f'<select id="acct" onchange="location.href=this.value">{o}</select>'
                 '<span class="hint">هر حساب ماه‌ها و مبلغ‌های خودش را دارد.'
                 + (" تغییرهای ذخیره‌نشده با عوض کردن حساب از بین می‌روند." if owner else "") + '</span></div>')
    if msg:
        head += f'<div class="fp-msg err" role="alert">{esc(msg)}</div>'
    elif saved:
        head += '<div class="fp-msg ok" role="status">ذخیره شد. هزینه‌های همهٔ ماه‌ها با مبلغ‌ها و نرخ‌های تازه دوباره حساب شدند.</div>'
    months = V["months"]
    if not months:
        body = ('<section><h2>هنوز مصرفی ثبت نشده است</h2><p class="none">تا نخستین مصرف از یکی از سیستم‌ها نرسد، ماهی برای نمایش نیست. '
                'ماه‌ها از تاریخ تمدید اشتراک شروع می‌شوند و با رسیدن مصرف خودکار اینجا پیدا می‌شوند.</p>'
                + ('' if scope else '<p class="hint">سیستم‌ها را در صفحهٔ <a href="/systems">وضعیت سیستم‌ها</a> ببینید؛ '
                   'اگر یکی از آن‌ها هنوز چیزی نفرستاده، همان را راه بیندازید.</p>') + '</section>')
        return shell(sys_css, nav, head + body)
    secs = "".join(month_html(m, owner, scope, bad, form) for m in months)
    if owner:
        hid = f'<input type="hidden" name="a" value="{esc(account)}">' if account else ""
        secs = (f'<form method="post" action="/costs" class="costs">{hid}{secs}<div class="fp-save"><button type="submit">ذخیره</button>'
                '<span>مبلغ‌ها و نرخ‌های همهٔ ماه‌های این صفحه با هم ذخیره می‌شوند. خانهٔ خالی یعنی «ثبت نشده».</span></div></form>')
    return shell(sys_css, nav, head + secs + totals_html(V, scope) + method_html(scope))


def shell(sys_css, nav, inner):
    return ("<!doctype html><html lang=fa dir=rtl><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<title>هزینهٔ سیستم‌ها | {rr.SITE_NAME}</title>{rr.font_css(FONT_URL[0])}{sys_css}{PAGE_CSS}</head>"
            f"<body><div class=wrap>{nav}{inner}</div></body></html>")


def month_html(m, owner, scope, bad, form):
    k, lab = m["key"], m["label"]
    a, b = m["start"], m["end"]
    badges = ""
    notes = ""
    if m["partial"]:
        badges += ' <span class="badge warn">ماه جاری، ناتمام</span>'
        notes += (f'<div class="verdict n-warn"><p><b>{rr.fa(m["days_elapsed"], 0)} روز از {rr.fa(m["days"], 0)} روز این ماه گذشته است.</b></p>'
                  f'<p>سهم‌ها و هزینه‌های این ماه موقتی‌اند و تا پایان ماه ({rr.jdm(b)} {rr.hm(b)}) هنوز تغییر می‌کنند؛ '
                  'هزینه با مبلغ کامل ماه حساب شده، نه به نسبت روزهای گذشته.</p></div>')
    if m["approx"]:
        badges += ' <span class="badge warn">تقریبی</span>'
        notes += ('<div class="verdict n-warn"><p><b>سهم‌های این ماه تقریبی است.</b></p><p>برای یکی از هفته‌های این ماه ضریب تبدیل ساخته نشده بود؛ '
                  'سهم‌ها از دلار معادل API مصرف حساب می‌شوند، نه از درصد رسمی سقف.</p></div>')
    if m["usd"] and not m["rate"] and m["has_usage"]:
        badges += ' <span class="badge crit">بدون نرخ دلار</span>'
        notes += ('<div class="verdict n-crit"><p><b>نرخ دلار این ماه را ننوشته‌اید.</b></p><p>در همین بخش «نرخ دلار» را بنویسید و ذخیره کنید تا '
                  'هزینهٔ تومانی نشان داده شود. هزینهٔ دلاری از همین حالا درست است.</p></div>' if owner else
                  '<div class="verdict n-crit"><p><b>نرخ دلار این ماه هنوز ثبت نشده است.</b></p><p>هزینهٔ تومانی پس از ثبت نرخ نشان داده می‌شود؛ '
                  'هزینهٔ دلاری از همین حالا درست است.</p></div>')
    if not m["usd"] and m["has_usage"]:
        notes += ('<div class="verdict n-crit"><p><b>مبلغ این ماه معلوم نیست.</b></p><p>قیمت طرح این حساب در دست نیست'
                  + ('؛ «مبلغ پرداخت‌شده» را بنویسید و ذخیره کنید تا هزینه‌ها حساب شوند.' if owner else ' و مبلغی هم ثبت نشده است.') + '</p></div>')
    used = (f'<div class="tile"><div class="tl">مصرف کل این ماه</div><div class="tv">{pct(m["used_pct"])}</div>'
            f'<div class="ts">از ظرفیت ماه ({rr.fa(m["capacity_weeks"], 2)} سقف هفتگی)</div></div>') if m["used_pct"] is not None else (
            '<div class="tile"><div class="tl">مصرف کل این ماه</div><div class="tv">—</div><div class="ts">درصد ظرفیت در دست نیست؛ سهم‌ها از دلار معادل API‌اند</div></div>')
    plan = m["plan_usd"]
    if owner:
        def box(f, title, unit, val, ph, hint, miss=False):
            name = f"{f}_{k}"
            v = form[name] if name in form else val
            inv = ' aria-invalid="true"' if name == bad else ""
            return (f'<div class="tile fld{" miss" if miss else ""}"><label class="tl" for="{name}">{title}</label><div class="in">'
                    f'<input type="text" id="{name}" name="{name}" class="amt" inputmode="decimal" dir="ltr" value="{esc(v)}" placeholder="{esc(ph)}"{inv}>'
                    f'<span class="u">{unit}</span></div><div class="ts hint">{hint}</div></div>')
        if m["given_usd"]:
            uh = f"قیمت طرح: {rr.fa(plan, 0 if plan == int(plan) else 2)} دلار" if plan else "مبلغ ثبت‌شده"
        elif plan:
            uh = f"ثبت نشده؛ قیمت طرح ({rr.fa(plan, 0 if plan == int(plan) else 2)} دلار) به‌کار می‌رود"
        else:
            uh = "ثبت نشده؛ قیمت طرح هم معلوم نیست"
        rh = "قیمت هر دلار در این ماه" if m["rate"] else "ثبت نشده: تا نرخ را ننویسید هزینهٔ تومانی نمایش داده نمی‌شود"
        tiles = (used + box("usd", "مبلغ پرداخت‌شده (دلار)", "دلار", plain(m["given_usd"], 2), plain(plan, 2) if plan else "مثلاً ۲۰۰", uh)
                 + box("rate", "نرخ دلار (تومان)", "تومان", plain(m["rate"], 0), "مثلاً ۹۸٬۵۰۰", rh, miss=bool(m["usd"] and not m["rate"] and m["has_usage"])))
    else:
        if m["usd_src"] == "set":
            ut = ('<div class="tile"><div class="tl">مبلغ پرداخت‌شده</div>'
                  f'<div class="tv">{money(m["usd"], 2)} <small>دلار</small></div><div class="ts">ثبت‌شده توسط مدیر</div></div>')
        elif m["usd_src"] == "plan":
            ut = ('<div class="tile"><div class="tl">مبلغ این ماه</div>'
                  f'<div class="tv">{money(m["usd"], 2)} <small>دلار</small></div><div class="ts"><span class="badge neutral">قیمت طرح</span> مبلغ ثبت‌شده‌ای نیست</div></div>')
        else:
            ut = '<div class="tile"><div class="tl">مبلغ این ماه</div><div class="tv">—</div><div class="ts">ثبت نشده است</div></div>'
        rt = ((f'<div class="tile"><div class="tl">نرخ دلار</div><div class="tv">{money(m["rate"], 0)} <small>تومان</small></div>'
               '<div class="ts">قیمت هر دلار در این ماه</div></div>') if m["rate"] else
              '<div class="tile fld miss"><div class="tl">نرخ دلار</div><div class="tv">—</div><div class="ts">ثبت نشده است</div></div>')
        tiles = used + ut + rt
    tmp = ' <span class="hint">(موقتی)</span>' if m["partial"] else ""
    cols = ("درصد از ظرفیت ماه", "سهم از مصرف ماه", "هزینه (دلار)", "هزینه (تومان)")

    def cells(name, pc, sh, cu, tm, total=False):
        bar = "" if total or sh is None else f'<span class="sh" style="width:{max(2, round(sh * 60))}px"></span>'
        toman = money(tm, 0) if tm is not None else ("—" if cu is None else '<span class="none">نرخ ندارد</span>')
        nm = f'<span class="nm">{name}</span>'
        return (f'<tr{" class=total" if total else ""}><td class="first">{nm}</td>'
                f'<td class="n" data-label="{cols[0]}"><span class="v">{pct(pc)}</span></td>'
                f'<td class="n" data-label="{cols[1]}"><span class="v">{bar}{pct(sh * 100 if sh is not None else None)}</span></td>'
                f'<td class="n cost" data-label="{cols[2]}"><span class="v">{money(cu, 2)}</span></td>'
                f'<td class="n cost" data-label="{cols[3]}"><span class="v">{toman}</span></td></tr>')
    rows = "".join(cells(f'<bdi class="lat">{esc(r["name"])}</bdi>', r["pct"], r["share"], r["usd"], r["toman"]) for r in m["rows"])
    if not m["rows"]:
        table = ('<p class="none">این ماه مصرفی از سیستم شما ثبت نشده است.</p>' if scope and m["has_usage"] else
                 '<p class="none">این ماه هیچ مصرفی ثبت نشده است.</p>')
    else:
        if not scope and len(m["rows"]) > 1:
            rows += cells("جمع", m["used_pct"], 1.0, m["usd"], m["toman"], total=True)
        table = (f'<table><thead><tr><th>سیستم</th><th>{cols[0]}</th><th>{cols[1]}</th><th>{cols[2]}{tmp}</th><th>{cols[3]}{tmp}</th></tr></thead>'
                 f'<tbody>{rows}</tbody></table>')
    span = f'{rr.fa(m["days"], 0)} روز · از {rr.jdm(a)} {rr.hm(a)} تا {rr.jdm(b)} {rr.hm(b)}'
    return (f'<section class="month" id="m-{k}"><h2>{lab}{badges}</h2><p class="sub">{span}</p>{notes}<div class="tiles">{tiles}</div>{table}</section>')


def totals_html(V, scope):
    T, M = V["totals"], V["months"]
    if not T:
        return ""
    no_rate = [m["label"] for m in M if m["usd"] and not m["rate"] and m["rows"]]
    no_usd = [m["label"] for m in M if not m["usd"] and m["rows"]]
    cur = next((m for m in M if m["partial"] and m["rows"]), None)
    any_rate = any(m["rate"] and m["usd"] for m in M)
    part = ' <span class="badge warn">ناقص</span>' if no_rate and any_rate else ""
    rows = "".join(f'<tr><td class="first"><span class="nm"><bdi class="lat">{esc(t["name"])}</bdi></span></td>'
                   f'<td class="n cost" data-label="جمع دلار"><span class="v">{money(t["usd"], 2)}</span></td>'
                   f'<td class="n cost" data-label="جمع تومان"><span class="v">{money(t["toman"] if any_rate else None, 0)}{part}</span></td></tr>' for t in T)
    if not scope and len(T) > 1:
        rows += (f'<tr class="total"><td class="first"><span class="nm">جمع</span></td>'
                 f'<td class="n cost" data-label="جمع دلار"><span class="v">{money(sum(t["usd"] for t in T), 2)}</span></td>'
                 f'<td class="n cost" data-label="جمع تومان"><span class="v">{money(sum(t["toman"] for t in T) if any_rate else None, 0)}</span></td></tr>')
    first, last = M[-1], M[0]
    notes = ""
    if no_rate:
        notes += f'<p class="hint">جمع تومان فقط ماه‌هایی را می‌شمارد که نرخ دلار دارند. نرخ این ماه‌ها ثبت نشده و در جمع تومان نیامده‌اند: {"، ".join(no_rate)}.</p>'
    if no_usd:
        notes += f'<p class="hint">مبلغ این ماه‌ها معلوم نیست و در جمع‌ها نیامده‌اند: {"، ".join(no_usd)}.</p>'
    if cur:
        notes += f'<p class="hint">ماه جاری ({cur["label"]}) با سهم فعلی‌اش در جمع‌ها آمده و تا پایان ماه تغییر می‌کند.</p>'
    span = f'{rr.fa(len(M))} ماه، از {rr.jdm(first["start"])} {rr.fa(rr.g2j(first["start"].year, first["start"].month, first["start"].day)[0], 0, False)} تا {label(last["end"], last["end"]).split(" تا ")[1]}'
    return (f'<section><h2>جمع همهٔ ماه‌ها</h2><p class="sub">{span}</p><table><thead><tr><th>سیستم</th><th>جمع هزینه (دلار)</th><th>جمع هزینه (تومان)</th></tr></thead>'
            f'<tbody>{rows}</tbody></table>{notes}</section>')


def method_html(scope):
    return ('<section><h2>روش حساب</h2><ul class="notes">'
            '<li>هزینهٔ هر سیستم در هر ماه = سهم آن سیستم از مصرف ماه × مبلغ همان ماه؛ تومان = دلار × نرخ همان ماه.</li>'
            '<li>درصد از ظرفیت ماه، مصرف آن سیستم نسبت به ظرفیت کل ماه اشتراک است (هر پاسخ با ضریب تبدیل هفتهٔ خودش؛ یک بازنشانی رایگان سقف، ظرفیت را یک هفته بیشتر می‌کند)؛ '
            'سهم از مصرف ماه، نسبت به مصرف همهٔ سیستم‌هاست و جمع سهم‌ها ۱۰۰٪ است.</li>'
            '<li>پروژه‌هایی که یک سیستم «کنارگذاشته» کرده هم در هزینهٔ همان سیستم می‌آیند، چون ظرفیت آن‌ها هم پرداخت شده است.</li>'
            + ('' if scope else '<li>سیستم‌هایی که در یک گروه‌اند، اینجا هم یک سیستم با نام گروه‌اند.</li>')
            + '<li>اگر مبلغ ماهی ثبت نشده باشد، قیمت طرح آن ماه به‌کار می‌رود و همین‌جا «قیمت طرح» نوشته می‌شود.</li></ul></section>')
