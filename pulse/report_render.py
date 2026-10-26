#!/usr/bin/env python3
"""Renders the weekly summary (Persian, right-to-left) from the engine's data dict.

    render_html(data)     -> str     (one self-contained file, no network, opens from file://)

Stdlib only. Every number shown comes from the data dict or is derived from it here (see the formatting rules in the design notes).
"""
import base64
import collections
import contextvars
import datetime as dt
import functools
import math
import os
import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import quote

# ---------------------------------------------------------------- formatting
FA = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa(x, d=0, group=True):
    s = f"{x:,.{d}f}" if group else f"{x:.{d}f}"
    return s.replace(",", "٬").replace(".", "٫").translate(FA)


def P(v, d=0):
    return fa(v, d) + "٪"


def PR(r, d=0):
    return P(r * 100, d)


def share(r):
    return "۰٪" if not r else PR(r, 0 if r >= 0.01 else 1)


def usd2(x):
    return fa(x, 2) + " دلار"


def usd(x):
    return fa(x, 2 if x < 10 else 0) + " دلار"


def tok(n):
    if n >= 1e9:
        return fa(n / 1e9, 2) + " میلیارد"
    if n >= 1e6:
        return fa(n / 1e6, 0 if n >= 1e8 else 1) + " میلیون"
    if n >= 1e3:
        return fa(n / 1e3, 1) + " هزار"
    return fa(n)


WD = ["دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه", "شنبه", "یکشنبه"]
JM = ["فروردین", "اردیبهشت", "خرداد", "تیر", "مرداد", "شهریور", "مهر", "آبان", "آذر", "دی", "بهمن", "اسفند"]


def g2j(gy, gm, gd):
    gdm = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    gy2 = gy + 1 if gm > 2 else gy
    days = 355666 + 365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100 + (gy2 + 399) // 400 + gd + gdm[gm - 1]
    jy = -1595 + 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def T(s):
    return dt.datetime.strptime(s[:16], "%Y-%m-%d %H:%M")


def hm(t):
    return ("%02d:%02d" % (t.hour, t.minute)).translate(FA)


def jdm(t):
    _, m, d = g2j(t.year, t.month, t.day)
    return f"{fa(d, 0, False)} {JM[m - 1]}"


def jfull(t):
    return f"{WD[t.weekday()]} {jdm(t)}"


def jfullyear(t):
    return f"{jfull(t)} {fa(g2j(t.year, t.month, t.day)[0], 0, False)}"


def dur(minutes):
    h, m = divmod(int(round(minutes)), 60)
    if h and m:
        return f"{fa(h)} ساعت و {fa(m)} دقیقه"
    if h:
        return f"{fa(h)} ساعت"
    return f"{fa(m)} دقیقه"


def esc(s):
    return html.escape(str(s), quote=True)


def dur_dhm(minutes):
    """'۱ روز و ۲ ساعت و ۳ دقیقه', rounded down, zero parts left out."""
    m = max(0, int(minutes))
    d, r = divmod(m, 1440)
    h, mi = divmod(r, 60)
    parts = ([f"{fa(d)} روز"] if d else []) + ([f"{fa(h)} ساعت"] if h else []) + ([f"{fa(mi)} دقیقه"] if mi else [])
    return " و ".join(parts) or "کمتر از ۱ دقیقه"


WBAR_CSS = """<style>
.wbar{--lw:5.6rem;--rh:20px;--bh:12px;background:var(--surface);border:1px solid var(--border);border-radius:14px;padding:16px 20px 16px;margin:0 0 16px;
 display:grid;grid-template-columns:var(--lw) minmax(0,1fr);column-gap:12px;grid-template-rows:auto auto var(--rh) var(--rh) auto;line-height:1.35}
.wb-k{font-size:.8rem;color:var(--muted)}
.wb-big{font-size:2.15rem;font-weight:800;line-height:1.3;white-space:nowrap;font-variant-numeric:tabular-nums;min-height:1.3em}
.wb-sub{font-size:.84rem;color:var(--ink2)}
.wb-cost{font-size:.88rem;font-weight:600;color:var(--ink);margin-top:3px}
/* time, above the bars */
.wb-head{grid-column:1/-1;grid-row:1;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-end;gap:6px 18px;margin-bottom:12px}
.wb-cd{display:flex;flex-direction:column;min-width:0}
.wb-cd .wb-big{color:var(--h5)}
.wbar.done .wb-cd .wb-big{color:var(--ink2)}
.wb-cd bdi{direction:ltr;unicode-bidi:isolate}
.wb-el{display:flex;flex-direction:column;align-items:flex-end;text-align:end;font-size:.84rem;color:var(--ink2);padding-bottom:6px;gap:1px}
.wb-tz{font-size:.78rem;color:var(--muted)}
.wb-rc{font-size:.8rem;color:var(--ink);display:flex;align-items:center;gap:6px}
.wb-rc::before{content:"";width:16px;height:8px;border-radius:2px;background:repeating-linear-gradient(45deg,var(--muted) 0 2px,transparent 2px 5px);border:1px solid var(--axis)}
.wb-ends{grid-column:2;grid-row:2;display:flex;justify-content:space-between;gap:12px;margin-bottom:8px}
.wb-pt{display:flex;flex-direction:column;line-height:1.45;min-width:0}
.wb-pt.wb-a{border-inline-start:2px solid var(--axis);padding-inline-start:8px}
.wb-pt.wb-b{border-inline-end:2px solid var(--axis);padding-inline-end:8px;text-align:end;align-items:flex-end}
.wb-d{font-weight:700;font-size:.95rem}
.wb-t{font-size:.84rem;color:var(--ink2)}.wb-t b{font-weight:600;color:var(--ink)}
/* the two bars, one scale */
.wb-lab{display:flex;align-items:center;justify-content:space-between;gap:4px;white-space:nowrap;font-size:.8rem;color:var(--muted)}
.wb-lab b{font-size:.92rem;font-weight:800;font-variant-numeric:tabular-nums}
.wb-lt{grid-column:1;grid-row:3}.wb-lu{grid-column:1;grid-row:4}
.wb-lt b{color:var(--h4)}
.wb-tr{position:relative;align-self:center;height:var(--bh);border-radius:calc(var(--bh)/2);background:var(--grid)}
.wb-tt{grid-column:2;grid-row:3}.wb-ut{grid-column:2;grid-row:4}
.wb-fill{position:absolute;top:0;bottom:0;inset-inline-start:0;border-radius:inherit;background:var(--h3)}
.wb-pre{position:absolute;top:0;bottom:0;inset-inline-start:0;border-radius:inherit;background:repeating-linear-gradient(45deg,var(--muted) 0 2px,transparent 2px 5px);opacity:.6}
.wb-rs{position:absolute;top:-4px;bottom:-4px;width:2px;margin-inline-start:-1px;background:var(--ink2);border-radius:1px}
.wb-ufill{position:absolute;top:0;bottom:0;inset-inline-start:0;border-radius:inherit;background:var(--ink2)}
.wbar.use-ok .wb-ufill{background:var(--s3)}.wbar.use-warning .wb-ufill{background:var(--s4)}.wbar.use-critical .wb-ufill{background:var(--crit)}
.wbar.use-ok .wb-lu b,.wbar.use-ok .wb-uv{color:var(--s3)}.wbar.use-warning .wb-lu b,.wbar.use-warning .wb-uv{color:var(--s4)}.wbar.use-critical .wb-lu b,.wbar.use-critical .wb-uv{color:var(--crit)}
.wbar.over .wb-ufill{background:repeating-linear-gradient(-45deg,var(--crit) 0 5px,var(--crit-ink) 5px 8px)}
.wbar.over .wb-ut{outline:2px solid var(--crit);outline-offset:1px}
.wbar.done .wb-fill{background:var(--muted);opacity:.45}
.wbar.done .wb-lt b{color:var(--muted)}
/* the guide: now, across both bars */
.wb-gl{grid-column:2;grid-row:3/span 2;position:relative;pointer-events:none;z-index:2}
.wbar.nometer .wb-gl{grid-row:3}
.wb-guide{position:absolute;top:2px;bottom:2px;width:2px;margin-inline-start:-1px;background:var(--ink);border-radius:1px;box-shadow:0 0 0 1px var(--surface)}
.wb-guide i{position:absolute;top:1px;inset-inline-start:-6px;width:14px;height:14px;border-radius:50%;background:var(--h4);border:3px solid var(--surface);box-shadow:0 0 0 1px var(--h4)}
.wbar.done .wb-gl,.wbar.wait .wb-gl{display:none}
.wbar.nometer .wb-guide{bottom:auto;height:16px;top:2px}
/* usage, below the bars */
.wb-use{grid-column:1/-1;grid-row:5;display:flex;flex-wrap:wrap;justify-content:space-between;align-items:flex-start;gap:6px 18px;margin-top:12px}
.wb-uh{display:flex;flex-direction:column;min-width:0}
.wb-uv{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.wb-use .wb-big{color:var(--ink)}
.wbar.use-ok .wb-use .wb-big{color:var(--s3)}.wbar.use-warning .wb-use .wb-big{color:var(--s4)}.wbar.use-critical .wb-use .wb-big{color:var(--crit)}
.wb-ud{display:flex;flex-direction:column;align-items:flex-end;text-align:end;padding-top:20px;max-width:34em}
.wb-over{font-size:.8rem;font-weight:700;color:var(--crit-ink);background:var(--crit-bg);border-radius:999px;padding:1px 10px;white-space:nowrap}
.wbar.nometer .wb-use{margin-top:14px;padding-top:12px;border-top:1px solid var(--grid)}
@media (max-width:760px){
 .wbar{padding:12px 14px;--lw:5.2rem}
 .wb-big{font-size:1.75rem}
 .wb-ends{grid-column:1/-1;grid-row:2}
 .wb-ends .wb-d{font-size:.9rem}
 .wb-ud{padding-top:0;align-items:flex-start;text-align:start;flex:1 1 100%}
 .wb-el{align-items:flex-start;text-align:start;padding-bottom:0;flex:1 1 100%}
}
@media (max-width:480px){
 .wbar{column-gap:12px;--lw:5.4rem}.wb-lab{font-size:.74rem}.wb-lab b{font-size:.85rem}
 .wb-cd .wb-big,.wb-use .wb-big{font-size:1.45rem}
 .wb-cd .wb-big{white-space:normal}
 .wb-t{display:block}
}
</style>"""

WBAR_JS = r"""<script>(function(){var b=document.querySelector(".wbar.live,.wbar.wait");if(!b)return;var F="۰۱۲۳۴۵۶۷۸۹";
function fa(n){return String(n).replace(/\d/g,function(d){return F[d]})}
function P(s){var m=s.match(/(\d+)-(\d+)-(\d+)T(\d+):(\d+)(?::(\d+))?/);return new Date(+m[1],m[2]-1,+m[3],+m[4],+m[5],+(m[6]||0))}
function dhm(x){x=Math.max(0,Math.floor(x));var d=Math.floor(x/1440),h=Math.floor(x%1440/60),m=x%60,p=[];if(d)p.push(fa(d)+" روز");if(h)p.push(fa(h)+" ساعت");if(m)p.push(fa(m)+" دقیقه");return p.length?p.join(" و "):"کمتر از ۱ دقیقه"}
function cd(x){return dhm(x/6e4)}
function f1(x){return fa(x.toFixed(1)).replace(".","٫")}
var a=P(b.getAttribute("data-s")),e=P(b.getAttribute("data-e")),tot=(e-a)/6e4,q=function(c){return b.querySelector(c)};
function up(){var now=new Date(),el=Math.min(Math.max((now-a)/6e4,0),tot),f=tot?el/tot:1,pc=(f*100).toFixed(2)+"%";
q(".wb-fill").style.width=pc;q(".wb-guide").style.insetInlineStart=pc;
if(now>=e){b.classList.remove("live","wait");b.classList.add("done");q(".wb-cd .wb-k").textContent="وضعیت";q(".wb-cd .wb-big").textContent="پایان یافته";
 q(".wb-tp").textContent="۱۰۰٪";q(".wb-cap").textContent=dhm(tot)+"، کامل گذشته است";clearInterval(t);return}
if(now<a){q(".wb-cd .wb-big").textContent=cd(a-now);return}
if(b.classList.contains("wait")){b.classList.remove("wait");b.classList.add("live");q(".wb-cd .wb-k").textContent=b.getAttribute("data-until")}
q(".wb-cd .wb-big").textContent=cd(e-now);q(".wb-tp").textContent=f1(f*100)+"٪";q(".wb-cap").textContent=dhm(el)+" از "+dhm(tot)+" گذشته"}
var t=setInterval(up,1000);up()})();</script>"""


# every % of a page other than the weekly meter is of the viewed span's capacity (the owner's choice, 2026-10-09): one weekly
# limit per 7 days, plus one more for each free reset used in a window. The word for that span is set per render, and the
# viewer renders in threads, hence a context variable.
_CW = contextvars.ContextVar("capacity_word", default="هفته")


def CW():
    """«هفته», «ماه» or «بازه»: the span whose capacity the page's percentages are of."""
    return _CW.get()


# What a page's dollars are (2026-10-11, the owner's choice): the subscription's real cost (usage_engine.to_real, `D["money"]`
# mode "real"), or API-equivalent value when the page has no price or no rate. Set per render, like the capacity word.
_REAL = contextvars.ContextVar("real_money", default=False)


def REAL():
    return _REAL.get()


def VAL():
    """The name of the page's dollars: «هزینه» (real) or «ارزش معادل API»."""
    return "هزینه" if REAL() else "ارزش معادل API"


def usdv(x):
    """Dollars with their kind when it is not the real cost: «۱۲ دلار» or «۱۲ دلار ارزش API»."""
    return usd(x) if REAL() else usd(x) + " ارزش API"


def cap_word(D):
    if D.get("kind") not in ("period", "monthly"):
        return "هفته"
    return {"billing": "ماه", "day": "روز", "shamsi_week": "هفته", "shamsi_month": "ماه"}.get((D.get("period") or {}).get("type", "billing"), "بازه")


def _span_parts(D):
    """The page's span as (its kind as the picker calls it, its dates)."""
    def rng(x, y):  # «۱۴ تا ۲۱ مهر», or «۲۴ شهریور تا ۲۳ مهر» across a month
        jx, jy = g2j(x.year, x.month, x.day), g2j(y.year, y.month, y.day)
        return f"{fa(jx[2], 0, False)} تا {jdm(y)}" if jx[:2] == jy[:2] else f"{jdm(x)} تا {jdm(y)}"
    if D.get("kind") in ("period", "monthly"):
        Pd = D["period"]
        t, a, b = Pd.get("type", "billing"), T(Pd["start"]), T(Pd["end"])
        last = b - dt.timedelta(days=1)
        if t == "day":
            return "روز", jfullyear(a)
        if t == "shamsi_month":
            return "ماه شمسی", jmonth_name(a)
        if t == "billing":
            return "پنجرهٔ ماهیانهٔ اشتراک", rng(a, b)
        if t == "shamsi_week":
            return "هفتهٔ شمسی", rng(a, last)
        return "بازهٔ دلخواه", rng(a, last)
    W = D.get("window") or {}
    return "پنجرهٔ هفتگی اشتراک", rng(T(W["start"]), T(W["end"]))


def span_title(D):
    """The page's span as a chart heading names it (2026-10-10, the owner's request, in place of «در این بازه»): its kind as
    the picker calls it, and its dates."""
    k, d = _span_parts(D)
    return f"{k} {d}" if k in ("روز", "ماه شمسی") else f"{k} ({d})"


# One name for the site (2026-10-13, row 30 of the site plan): the site line, the browser tab, a saved file and the sign-in
# page all say it; before, the pages said «گزارش هفتگی مصرف Claude Code», the sign-in page «گزارش مرکزی مصرف Claude».
SITE_NAME = "ClaudePulse"
SITE_ICON = ('<svg class="ico" viewBox="0 0 24 24" width="22" height="22" aria-hidden="true" fill="none" stroke="currentColor" '
             'stroke-width="1.8" stroke-linecap="round"><circle cx="12" cy="12" r="9.5"/><circle cx="12" cy="12" r="5.2" opacity=".5"/>'
             '<path d="M12 12 18.6 5.4"/><circle cx="15.6" cy="8.9" r="1.7" fill="currentColor" stroke="none"/></svg>')


def span_name(D):
    """The page's heading (2026-10-13, row 29 of the site plan): the span it shows, «پنجرهٔ هفتگی اشتراک، ۱۴ تا ۲۱ مهر»;
    the site's name is in the site line, not repeated here. A comma, not «·», which beside a Persian digit reads as a zero."""
    k, d = _span_parts(D)
    return f"{k} {d}" if k == "روز" else f"{k}، {d}"


def sub_line(D, gen):
    """The line under the heading: whose page it is (the system view, the account when there are several) and when it was
    made. The viewers put the chosen system and projects in front of it, in the same chips."""
    chips = []
    if D.get("view") == "system":
        chips.append(f"خلاصهٔ سیستم {esc((D.get('system') or {}).get('name') or '')}، بی‌نام پروژه‌ها")
    acc = D.get("account") or {}
    if (acc.get("count") or 0) > 1 and acc.get("name"):  # several accounts (2026-10-07): each has its own limit
        chips.append(esc(acc["name"]) if acc["name"].startswith("حساب") else f"حساب «{esc(acc['name'])}»")
    return "".join(f'<span class="chip">{c}</span> ' for c in chips) + f"تهیه‌شده {jfull(gen)}، ساعت {hm(gen)}"


def money_html(D):
    """The note that this account's price is not known, so the page's dollars are API-equivalent value, not real cost
    (2026-10-11). Nothing when the dollars are real or the page has no money block (a cache from before)."""
    MN = D.get("money") or {}
    if MN.get("mode") != "api" or MN.get("missing") != "price" or is_api(D):
        return ""
    nm = (D.get("account") or {}).get("name")
    who = f"حساب «{esc(nm)}»" if nm else "این حساب"
    body = (f"قیمت ماهانهٔ {who} ثبت نشده است، پس هزینهٔ واقعی مصرف را نمی‌شود حساب کرد و دلارهای این صفحه ارزش معادل API هستند: "
            "قیمت همین توکن‌ها اگر از API خریده می‌شد، که پرداخت واقعی نیست و فقط وزن نسبی مصرف را می‌سنجد. "
            "درصدها به قیمت بستگی ندارند و درست‌اند. با ثبت یک‌بارهٔ قیمت ماهانهٔ حساب، همهٔ دلارهای صفحه هزینهٔ واقعی می‌شوند.")
    return (f'<div class="callout hidden-note" role="note"><p class="vl">قیمت حساب معلوم نیست</p>'
            f'<p>{body}</p></div>')


def is_api(D):
    """The page is of usage paid from API credit (usage_engine.mark_api): no weekly limit, its dollars are what was paid."""
    return bool((D.get("account") or {}).get("api"))


API_NOTE = ("Claude Code در این مصرف با کلید API کار کرده است و هزینه‌اش از اعتبار API کم شده، نه از سقف هفتگی اشتراک؛ "
            "پس درصد سقف و پیش‌بینی ندارد. دلارهای این صفحه به قیمت API‌اند و همان مبلغی‌اند که از اعتبار کم شده است.")


def usage_hint_html(D):
    """The note shown while the current Claude window has no official number yet. Since 2026-10-24 the tool fetches the number
    itself every quarter of an hour (fetch_usage), so this is rare: no system signed in to the subscription has run the hourly
    run or the sync with a live sign-in since the reset. /usage in Claude Code still fetches it at once."""
    X = D.get("window_extra") or {}
    if X.get("is_past_window") or (D.get("window") or {}).get("weeks_ago") or (D.get("official") or {}).get("percent") is not None or is_api(D):
        return ""
    where = "روی یکی از سیستم‌های متصل به مرکز" if D.get("central") else "روی همین رایانه"
    state = ("برآوردهای این صفحه تقریبی‌اند، چون ضریب تبدیل از عدد رسمی پنجرهٔ دیگری ساخته شده است."
             if (D.get("calibration") or {}).get("usd_per_pct") else "درصد مصرف و پیش‌بینی ساخته نشده‌اند، چون ضریبی برای تبدیل دلار به درصد نیست.")
    body = (f"{state} این ابزار هر ربع ساعت عدد رسمی را با ورود Claude Code به حساب از Anthropic می‌گیرد، ولی از آغاز این پنجره "
            "هنوز نتوانسته است؛ معمولاً چون Claude Code مدتی اجرا نشده و ورودش تازه نشده است. با باز کردن Claude Code "
            f"{where} عدد در دور بعد می‌رسد؛ دستور "
            '<bdi class="lat" dir="ltr">/usage</bdi> در آن هم عدد را بی‌درنگ می‌گیرد.')
    return (f'<div class="callout hidden-note" role="note"><p class="vl">عدد رسمی این هفته هنوز نیامده است</p>'
            f'<p><!--keep-->{body}<!--/keep--></p></div>')


def outside_html(D):
    """The note that the official number rose by more than this page's records explain (usage_engine.outside_rise,
    2026-10-26): usage from another system on the account, a chat on claude.ai or Cowork. Shown on a window's page when at
    least 3 points and a quarter of the rise came from elsewhere; locally it links the central report when this system
    sends to one."""
    if D.get("kind") in ("monthly", "period") or is_api(D):
        return ""
    VA = D.get("validity") or {}
    O = VA.get("outside")
    if not O or O["other_pts"] < 3 or O["other_pts"] < 0.25 * O["rise_pts"]:
        return ""
    central = bool(D.get("central"))
    n1 = lambda x: fa(x, 0 if round(x, 1) == int(x) else 1)
    lat = lambda x: f'<bdi class="lat" dir="ltr">{x}</bdi>'
    mine = "سیستم‌های متصل به مرکز" if central else "همین رایانه"
    where = (("سیستمی که به مرکز وصل نیست، " if central else "سیستم دیگری که با همین حساب کار می‌کند، نشست‌های ابری که هنوز خوانده نشده‌اند، ")
             + f"گفت‌وگوهای {lat('claude.ai')} یا {lat('Cowork')}")
    t0, t1 = T(O["from"]), T(O["to"])
    L = O["largest"]
    a, b = T(L["from"]), T(L["to"])
    body = (f"عدد رسمی این پنجره از {P(O['start_percent'])} در {jfull(t0)} ساعت {hm(t0)} به {P(O['end_percent'])} در {jfull(t1)} ساعت {hm(t1)} رسید"
            + ("" if O["end_percent"] - O["start_percent"] == O["rise_pts"] else f"، که با بازنشانی میانهٔ هفته در جمع {n1(O['rise_pts'])} واحد است")
            + ". "
            f"مصرف ثبت‌شدهٔ {mine}، با ضریب تبدیل همین پنجره، حدود {n1(max(O['explained_pts'], 0))} واحد از آن را توضیح می‌دهد؛ "
            f"حدود {n1(O['other_pts'])} واحد دیگر از مصرفی است که در این ثبت‌ها نیست: {where}.")
    if L["other_pts"] >= 1:
        body += (f" بیشترینش میان {jfull(a)} ساعت {hm(a)} و {jfull(b)} ساعت {hm(b)} بود: عدد رسمی از {P(L['start_percent'])} به {P(L['actual'])} رسید "
                 f"و سهم ثبت‌های {mine} از آن {n1(max(L['explained_pts'], 0))} واحد بود.")
    body += (" ضریب تبدیل همهٔ عدد رسمی را به همین ثبت‌ها نسبت می‌دهد، پس درصد هر پروژه از سقف در این صفحه بیش از واقع است؛ "
             "نسبت پروژه‌ها به یکدیگر درست است.")
    link = ""
    if VA.get("central_url") and not central:
        link = (f' سهم هر سیستم در <a href="{esc(VA["central_url"])}/" target="_blank" rel="noopener">گزارش مرکزی</a> پیداست.')
    return (f'<div class="callout hidden-note" role="note"><p class="vl">مصرف بیرون از این ثبت‌ها</p>'
            f'<h2>حدود {fa(O["other_pts"], 0)} واحد از عدد رسمی از جای دیگری آمده است</h2><p>{body}{link}</p></div>')


def capacity_html(D):
    """The note that this week or period has more than its standard capacity, because a free reset of the weekly limit was
    used in it (2026-10-09). Nothing when the capacity is the standard one."""
    CP = D.get("capacity") or {}
    if (CP.get("extra_pct") or 0) < 0.5:
        return ""
    cw = CW()
    if D.get("kind") not in ("period", "monthly"):
        n = CP.get("resets") or 1
        head = f"ظرفیت این هفته {fa(CP['weeks'], 0)} سقف هفتگی است، نه یکی"
        body = (f"در این پنجره {fa(n)} بار بازنشانی رایگان سقف هفتگی به کار رفته است و هر بازنشانی یک سقف هفتگی کامل به ظرفیت هفته می‌افزاید. "
                f"ظرفیت استاندارد هر هفته یک سقف است و ظرفیت این هفته {fa(CP['weeks'], 0)} سقف. "
                "عدد رسمی، برآورد اکنون، آهنگ مصرف و پیش‌بینی همان شمارندهٔ سقف Claude‌اند که پس از بازنشانی از صفر شروع شده است. "
                "بقیهٔ درصدهای صفحه از ظرفیت افزودهٔ هفته‌اند، پس ۱۰۰٪ در آن‌ها یعنی همهٔ این ظرفیت مصرف شده است.")
    else:
        ws_ = [f"{jdm(T(w['start']))} تا {jdm(T(w['end']) - dt.timedelta(minutes=1))}" for w in CP.get("reset_windows") or []]
        where = ("پنجرهٔ هفتگی " + ws_[0]) if len(ws_) == 1 else ("پنجره‌های هفتگی " + "، ".join(ws_[:-1]) + " و " + ws_[-1])
        head = f"این {cw} ظرفیتی بیش از ظرفیت استاندارد دارد"
        body = (f"ظرفیت استاندارد این {cw} {fa(CP['standard_weeks'], 2)} هفتهٔ پر است (شمار روزها تقسیم بر ۷). "
                f"در {where} بازنشانی رایگان سقف هفتگی به کار رفته است و هر بازنشانی یک سقف هفتگی کامل به ظرفیت همان هفته می‌افزاید؛ "
                f"سهم این {cw} از این افزوده، به نسبت روزهایی از آن هفته که در این {cw} است، {fa(CP['extra_pct'] / 100, 2)} هفته است. "
                f"پس ظرفیت این {cw} {fa(CP['weeks'], 2)} هفتهٔ پر است و همهٔ درصدهای صفحه از همین ظرفیت افزوده‌اند: ۱۰۰٪ یعنی همهٔ آن مصرف شده است.")
    return (f'<div class="callout hidden-note cap-note" role="note"><p class="vl">ظرفیت افزوده</p>'
            f'<h2>{esc(head)}</h2><p>{esc(body)}</p></div>')


def week_usage(g, D):
    """The large usage figure of a Claude window page: the estimate now (or at the end of a past window)."""
    O, now_pct, at_reset, past, fetched = g["O"], g["now_pct"], g["at_reset"], g["past"], g["fetched"]
    if now_pct is None:
        return {"label": "هزینه از اعتبار API تا اکنون" if is_api(D) else f"{VAL()} تا اکنون", "value": usd(D["totals"]["cost_usd"]),
                "sub": "پرداخت‌شده از اعتبار API؛ سقف هفتگی ندارد." if is_api(D) else "درصد سقف برآورد نشد، چون عدد رسمی‌ای برای سنجش در دست نیست."}
    sub = []
    if O and fetched:
        sub.append(f"عدد رسمی {fa(O['percent'])}٪، ساعت {hm(fetched)}")
    elif g.get("approx"):
        sub.append("تقریبی: عدد رسمی این پنجره هنوز نیامده است")
    if at_reset is not None and not past:
        sub.append(f"پیش‌بینی تا بازنشانی {fa(at_reset, 1)}٪")
    return {"label": "مصرف پایان پنجره (برآورد)" if past else "مصرف کنونی (برآورد)", "value": f"{fa(now_pct, 1)}٪",
            "meter": now_pct, "cls": g["vclass"] if g["vclass"] in ("ok", "warning", "critical") else "", "sub": " · ".join(sub),
            "cost": cost_line(D.get("subscription") or {}, "پنجره" if past else "هفته")}


def cost_line(SB, word):
    """«۴۰ از ۴۶ دلار هزینهٔ اشتراک این هفته», under the usage figure of the window bar (2026-10-13, row 7 of the site plan:
    the section «هزینهٔ واقعی» left the summary tab for the method tab). Nothing without a price."""
    if SB.get("per_pct_usd") is None or SB.get("period_cost_usd") is None or SB.get("used_pct") is None:
        return ""
    used, cap, per, cost = SB["used_pct"], SB["capacity_pct"], SB["per_pct_usd"], SB["period_cost_usd"]
    u = min(used, cap) * per if used <= cap else cost
    return f"{fa(u, 0 if cost >= 10 else 2)} از {usd(cost)} هزینهٔ اشتراک این {word}"


def period_usage(D, plabel, cap):
    """The large usage figure of a period page: the share of the period's capacity used so far (`cap`, in % of one weekly
    limit; the engine already gives every % of a period in % of it, since 2026-10-09)."""
    t = D["totals"]
    pts = t.get("pct_points")
    if pts is None or not cap:
        return {"label": f"{VAL()} این {plabel}", "value": usd(t["cost_usd"])}
    weeks = D.get("equivalent_full_weeks")
    only = (D.get("central") or {}).get("only")
    CP = D.get("capacity") or {}
    extra = (f" ({fa(CP['standard_weeks'], 2)} هفتهٔ استاندارد و {fa(CP['extra_pct'] / 100, 2)} هفتهٔ افزوده از بازنشانی رایگان)"
             if (CP.get("extra_pct") or 0) >= 0.5 else "")
    op = D.get("only_projects")
    if op:  # the viewers' «پروژه‌ها» picker (2026-10-10); kept from the central server's wording swap
        label, keep = (f"مصرف «{op[0]}» از ظرفیت این {plabel}" if len(op) == 1 and op[0] else f"مصرف پروژه‌های انتخابی از ظرفیت این {plabel}"), True
    else:
        label, keep = (f"مصرف «{only}» از ظرفیت این {plabel}" if only else f"مصرف از ظرفیت این {plabel}"), False
    return {"label": label, "keep": keep, "value": f"{fa(pts, 1)}٪", "meter": pts,
            "sub": f"معادل {fa(weeks or 0, 2)} هفتهٔ پر، از ظرفیت {fa(cap / 100, 2)} هفته{extra}",
            "cost": cost_line(D.get("subscription") or {}, plabel)}


def cd_text(seconds):
    """'۸ روز و ۹ ساعت و ۱۶ دقیقه': the time left, as the page's script writes it (no seconds, at the owner's request, 2026-10-07)."""
    return dur_dhm(seconds / 60)


def window_bar(a, b, gen, word, until, tz, day_end=False, reset=None, usage=None, b_exact=None):
    """The bar at the top of every page (2026-10-23, the owner's request: two full-width bars, time above and usage below, so
    they can be compared). One grid with a label column («زمان», «مصرف» and their percentages) and one scale for both bars. Top:
    the time left, counting down by the second while the page is open (`until`), and how far through the span we are. Then the
    start and end (date and time) of the window or period over the two ends of the bars, the time bar, the usage bar and a
    guide across both at the position of now, so a usage fill reaching past the guide reads as ahead of time. Under them the
    usage in large type (`usage`: label, value, sub, cost, meter percent, status class). Without `usage` or its `meter` the
    usage bar goes and the dollar figure, if any, sits under the time bar. Over 100 % the fill is clamped to the scale, striped
    red, and a pill says by how much. `day_end`: the period ends at midnight, so the end is shown as the last day at 24:00.
    `reset`: the moment the weekly meter was restarted mid-window; the part before it is hatched and a marker shows the
    moment. `b_exact`: the end to the second, for the countdown (a window ends at :59). WBAR_JS keeps it current."""
    total = max((b - a).total_seconds() / 60, 1)
    el = min(max((gen - a).total_seconds() / 60, 0), total)
    frac = el / total
    be = b_exact or b
    if day_end and b.hour == 0 and b.minute == 0:
        bd, bt = b - dt.timedelta(days=1), "۲۴:۰۰"
    else:
        bd, bt = b, hm(b)
    if gen >= b:
        state, key, val, cap, tp = "done", "وضعیت", "پایان یافته", f"{dur_dhm(total)}، کامل گذشته است", "۱۰۰٪"
    elif gen < a:
        state, key, val, cap, tp = "wait", "مانده تا آغاز", cd_text((a - gen).total_seconds()), f"{dur_dhm(total)}، هنوز آغاز نشده است", "۰٪"
    else:
        state, key, val, tp = "live", until, cd_text((be - gen).total_seconds()), f"{fa(frac * 100, 1)}٪"
        cap = f"{dur_dhm(el)} از {dur_dhm(total)} گذشته"
    pc = f"{frac * 100:.2f}%"
    rs, rc = "", ""
    if reset and a < reset < b:
        rp = f"{(reset - a).total_seconds() / 60 / total * 100:.2f}%"
        rs = (f'<i class="wb-pre" style="width:{rp}"></i><b class="wb-rs" style="inset-inline-start:{rp}" '
              f'data-tip="بازنشانی رایگان {jfull(reset)}، ساعت {hm(reset)}&#10;مصرف پیش از آن دیگر حساب نمی‌شود"></b>')
        rc = f'<span class="wb-rc">شمارش از {jdm(reset)}، {hm(reset)}</span>'
    meter = (usage or {}).get("meter")
    cls = [state]
    if usage and usage.get("cls"):
        cls.append("use-" + esc(usage["cls"]))
    if meter is not None and meter > 100:
        cls.append("over")
    if meter is None:
        cls.append("nometer")
    bars = ""
    if meter is not None:
        bars = (f'<div class="wb-lab wb-lu">مصرف<b>{fa(meter, 1)}٪</b></div>'
                f'<div class="wb-tr wb-ut"><i class="wb-ufill" style="width:{min(max(meter, 0), 100):.1f}%"></i></div>')
    use = ""
    if usage:
        label = f'<!--keep-->{esc(usage["label"])}<!--/keep-->' if usage.get("keep") else esc(usage["label"])
        over = f'<span class="wb-over">{fa(meter - 100, 1)}٪ بیش از ظرفیت</span>' if meter is not None and meter > 100 else ""
        det = (f'<span class="wb-sub">{esc(usage["sub"])}</span>' if usage.get("sub") else "") \
            + (f'<span class="wb-cost">{esc(usage["cost"])}</span>' if usage.get("cost") else "")
        use = (f'<div class="wb-use"><div class="wb-uh"><span class="wb-k">{label}</span>'
               f'<span class="wb-uv"><span class="wb-big">{esc(usage["value"])}</span>{over}</span></div><div class="wb-ud">{det}</div></div>')
    return (f'{WBAR_CSS}<div class="wbar {" ".join(cls)}" data-s="{a:%Y-%m-%dT%H:%M:%S}" data-e="{be:%Y-%m-%dT%H:%M:%S}" '
            f'data-until="{esc(until)}" role="group" aria-label="مصرف و زمان مانده">'
            f'<div class="wb-head"><div class="wb-cd"><span class="wb-k">{key}</span><span class="wb-big">{val}</span></div>'
            f'<div class="wb-el"><span class="wb-cap">{cap}</span><span class="wb-tz">{esc(tz)}</span>{rc}</div></div>'
            f'<div class="wb-ends"><div class="wb-pt wb-a"><span class="wb-k">آغاز {word}</span><span class="wb-d">{jfullyear(a)}</span>'
            f'<span class="wb-t">ساعت <b>{hm(a)}</b></span></div>'
            f'<div class="wb-pt wb-b"><span class="wb-k">پایان {word}</span><span class="wb-d">{jfullyear(bd)}</span>'
            f'<span class="wb-t">ساعت <b>{bt}</b></span></div></div>'
            f'<div class="wb-lab wb-lt">زمان<b class="wb-tp">{tp}</b></div>'
            f'<div class="wb-tr wb-tt"><i class="wb-fill" style="width:{pc}"></i>{rs}</div>{bars}'
            f'<div class="wb-gl"><b class="wb-guide" style="inset-inline-start:{pc}"><i></i></b></div>{use}</div>'
            + (WBAR_JS if state in ("live", "wait") else ""))


def hlab(i):
    return ("%02d" % i).translate(FA)


def heat_rows(D, rate):
    """Day x hour heatmap: one row per calendar date the window touches, 24 cells in the chart unit; None = the hour lies
    outside the window or has not come yet."""
    src = D.get("day_hour_cost_usd") or []
    if not src:
        return []
    ws, we, gen = T(D["window"]["start"]), T(D["window"]["end"]), T(D["generated_at"])
    stop = min(we, gen)
    out = []
    for r in src:
        d0 = T(r["date"] + " 00:00")
        cells = []
        for h, u in enumerate(r["hours"]):
            a = d0 + dt.timedelta(hours=h)
            cells.append((u / rate if rate else u) if (a + dt.timedelta(hours=1) > ws and a < stop) else None)
        out.append({"day": d0, "label": jfull(d0), "short": jdm(d0), "v": cells, "usd": r["hours"],
                    "total": sum(c for c in cells if c)})
    return out


def heat_level(v, mx, n=5):
    """0 = no use; 1..n on a square-root scale, so a few heavy hours do not wash out the rest."""
    if not v or v <= 0 or not mx:
        return 0
    return max(1, min(n, math.ceil(math.sqrt(v / mx) * n)))


def heat_peak(heat):
    best = None
    for r in heat:
        for h, v in enumerate(r["v"]):
            if v and (best is None or v > best[2]):
                best = (r, h, v)
    return best


def model_split(projects, model):
    """[(project name, share of this model's cost)], largest first; projects with no cost on the model are left out."""
    rows = [(p["name"], (p.get("models_cost_usd") or {}).get(model, 0)) for p in projects]
    rows = [(n, c) for n, c in rows if c > 0]
    tot = sum(c for _, c in rows)
    return sorted(((n, c / tot) for n, c in rows), key=lambda x: -x[1]) if tot else []


TT_LABEL = {"input": "ورودی", "output": "خروجی", "cache_write_5m": "نوشتن در حافظهٔ نهان (۵ دقیقه)",
            "cache_write_1h": "نوشتن در حافظهٔ نهان (۱ ساعت)", "cache_read": "خواندن از حافظهٔ نهان"}
# token types grouped for the stacked bars: cheap to expensive per token, one blue step each (ordinal)
TG = [("t1", "خواندن از حافظهٔ نهان", ("cache_read",)), ("t2", "نوشتن در حافظهٔ نهان", ("cache_write_5m", "cache_write_1h")),
      ("t3", "خروجی و ورودی", ("output", "input"))]


def mcls(model, old=False):
    """Model colour follows the model family (never its rank); a superseded model wears the same colour, hatched."""
    m = (model or "").lower()
    c = "m1" if "fable" in m or "mythos" in m else "m2" if "sonnet" in m else "m3" if "opus" in m else "mo"
    return c + (" old" if old else "")


def hbar(segs, width):
    """Horizontal stacked bar: segs = [(css class, value, tooltip)], total length `width` % of the track."""
    tot = sum(v for _, v, _ in segs if v > 0)
    if tot <= 0:
        return '<div class="hb"></div>'
    inner = "".join(f'<i class="{c}" style="flex:{v / tot:.5f} 1 0" data-tip="{esc(t)}"></i>' for c, v, t in segs if v > 0)
    return f'<div class="hb"><div class="hbt" style="width:{max(width, 1.2):.2f}%">{inner}</div></div>'


def legend_html(items):
    return '<div class="legend sw">' + "".join(f'<span><span class="dot {c}"></span>{n}</span>' for c, n in items) + "</div>"


def old_rows(D):
    """Old-model rows worth a warning (not ignored, at least 1 % of the limit or 1 % of the cost)."""
    out = []
    for o in D.get("old_models") or []:
        if o.get("ignored"):
            continue
        p = o.get("saving_pct_points")
        if (p is not None and p >= 1) or (p is None and (o.get("saving_share_of_total") or 0) >= 0.01):
            out.append(o)
    return out


def old_text(o, rate_known=True):
    who = f"پروژهٔ {o['project']} با" if o.get("project") else "این سیستم با"
    sav = (f"حدود {fa(o['saving_pct_points'], 1)} درصد از ظرفیت این {CW()} ({usdv(o['saving_usd'])})" if o.get("saving_pct_points") is not None
           else f"حدود {usdv(o['saving_usd'])} ({PR(o['saving_share_of_total'])} از کل)")
    return (f"{who} مدل {o['model']} کار کرده است ({fa(o['responses'])} پاسخ). جانشین این مدل {o['successor']} است و "
            f"همین کار با آن {sav} کمتر مصرف می‌کرد.")


OLD_NOTE = ("این برآورد فرض می‌کند شمار توکن‌ها با مدل تازه همان بماند و سقف مثل قیمت API وزن‌دهی شود. اگر پروژه‌ای عمداً مدل قدیمی را به کار می‌برد، "
            "نامش را در فایل report-settings.json زیر old_model_ignore بنویسید تا این هشدار برای آن قطع شود.")


def tb_groups(costs):
    return [(c, n, sum(costs.get(k, 0) for k in keys)) for c, n, keys in TG]


def token_lines(TB, rate):
    """Plain sentences about where the weighted use comes from (note 11 of the plan)."""
    if not TB or not TB.get("by_type"):
        return []
    bt = {r["type"]: r for r in TB["by_type"]}
    rd, w5, w1, out_ = bt.get("cache_read", {}), bt.get("cache_write_5m", {}), bt.get("cache_write_1h", {}), bt.get("output", {})
    wshare = (w5.get("cost_share") or 0) + (w1.get("cost_share") or 0)
    L = [f"{PR(rd.get('token_share') or 0, 1)} توکن‌ها خواندن دوبارهٔ زمینهٔ گفت‌وگو از حافظهٔ نهان است و {PR(rd.get('cost_share') or 0)} مصرف وزن‌دار را می‌سازد. "
         f"نوشتن در حافظهٔ نهان {PR(wshare)} و خروجی فقط {PR(out_.get('cost_share') or 0)} آن است."]
    if TB.get("responses"):
        L.append(f"هر پاسخ به‌طور میانگین {tok(TB['avg_context_tokens'])} توکن زمینه را خوانده یا نوشته و {tok(TB['avg_output_tokens'])} توکن خروجی داشته است. "
                 f"زیرعامل‌ها {PR(TB.get('subagent_share_of_cache_write_cost') or 0)} هزینهٔ نوشتن در حافظهٔ نهان را ساخته‌اند.")
    L.append("نشست‌های کوتاه‌تر (با /clear) و زیرعامل‌های کمتر با زمینهٔ بزرگ، همین دو بخش خواندن و نوشتن را مستقیماً کم می‌کنند.")
    return L


BREAKDOWN = {"claude_code": "Claude Code", "chat": "گفت‌وگوها", "cowork": "Cowork", "other": "سایر"}
ICON = ('<svg class="vi" viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3 2 21h20L12 3Z" fill="none" stroke="currentColor" '
        'stroke-width="2" stroke-linejoin="round"/><path d="M12 10v5M12 18v.5" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg>')


# ---------------------------------------------------------------- everything derived from the data dict
def _make(D):
    W = D["window"]
    ws, we, gen = T(W["start"]), T(W["end"]), T(D["generated_at"])
    X = D.get("window_extra") or {}
    past = bool(X.get("is_past_window") or W.get("weeks_ago"))
    O0 = D.get("official") or {}
    O = O0 if O0.get("percent") is not None else None
    C = D.get("calibration") or {}
    rate_raw = C.get("usd_per_pct")
    E = D.get("estimate") or {}
    now_pct, burn, at_reset = E.get("now_pct"), E.get("burn_pct_per_day_last_24h"), E.get("at_reset_pct")
    hit = T(E["hits_100_at"]) if E.get("hits_100_at") else None
    hours_left = W.get("hours_left") or 0
    fetched = T(O["fetched_at"]) if O and O.get("fetched_at") else None
    age_min = (gen - fetched).total_seconds() / 60 if fetched else None
    fallback = bool(C.get("fallback_snapshot"))
    tot = D["totals"]
    projects = sorted(D.get("projects") or [], key=lambda p: -p["cost_usd"])
    top = D.get("top_sessions") or []
    prev = D.get("previous_week")
    hours_usd = D.get("hours_cost_usd") or [0] * 24
    days = D.get("days") or []

    # state of the banner
    if past:
        ST = "past"
    elif not rate_raw or now_pct is None:
        ST = "none"
    elif now_pct >= 100:
        ST = "over"
    elif hit and hit < we:
        ST = "critical"
    elif at_reset is not None and at_reset >= 90:
        ST = "warning"
    else:
        ST = "ok"
    rate = None if ST == "none" else rate_raw
    HAS = bool(rate)
    # no official number of this window yet (Claude Code refreshes its cache only now and then), but a rate borrowed from
    # another window or taken from a weekly-limit refusal: the estimate is shown, marked approximate (2026-10-14; until then
    # the page dropped the rate and said it was never built)
    approx = bool(rate and not O and not past)
    src_at = T(C["snapshot_fetched_at"]) if C.get("snapshot_fetched_at") else None
    src_txt = (f"از لحظهٔ رسیدن به سقف هفتگی در همین پنجره" if C.get("source") == "limit_hit"
               else f"از عدد رسمی {fa(C['snapshot_percent'])} درصد در {jfull(src_at)}، ساعت {hm(src_at)}، در پنجرهٔ دیگر"
               if src_at and C.get("snapshot_percent") is not None else "از پنجرهٔ دیگر")
    # `rate` is 1 % of the weekly meter; `crate` is 1 % of this window's capacity, one limit more for each free reset used in
    # it (2026-10-09). The meter, the estimate and the forecast use `rate`; every other % of the page uses `crate`.
    CP = D.get("capacity") or {}
    kcap = CP.get("weeks") or 1
    crate = rate * kcap if rate else None
    # the page's dollars are real ones (2026-10-11, usage_engine.to_real): 1 % of the meter and of the capacity in them; the
    # API-equivalent rate stays for the lines that explain the conversion
    rate_api = rate
    MN = D.get("money") or {}
    if rate and MN.get("mode") == "real" and MN.get("per_limit_pct"):
        rate, crate = MN["per_limit_pct"], MN["per_capacity_pct"]

    hi = D.get("hours_info") or {}
    off = hi.get("utc_offset_minutes")
    if off in (210, 270) or off is None:
        TZ = "به وقت تهران"
    else:
        sign = "+" if off >= 0 else "−"
        TZ = f"به وقت محلی این رایانه (UTC{sign}{('%02d' % (abs(off) // 60)).translate(FA)}:{('%02d' % (abs(off) % 60)).translate(FA)})"
    wk = "پنجره" if past else "هفته"

    need = (100 - now_pct) / (hours_left / 24) if ST == "critical" and hours_left > 0 else None
    cut_ = (burn - need) / burn if need is not None and burn else None
    gap_min = (we - hit).total_seconds() / 60 if hit else None
    sum_pts = sum((p.get("est_pct_points") or 0) for p in projects)
    cost_total = tot["cost_usd"]
    cache_read_share = tot["tokens"]["cache_read"] / tot["tokens"]["total"] if tot["tokens"]["total"] else 0
    ctt = D.get("cost_by_token_type_usd") or {}
    ctt_sum = sum(ctt.values())

    def slot_of(p, rank):
        ci = p.get("color_index")
        idx = ci if ci is not None else rank
        return f"s{idx + 1}" if idx < 4 else "so"

    pc = {p["name"]: slot_of(p, i) for i, p in enumerate(projects)}

    def pts_of(usd_, given=None):
        if not rate:
            return None
        return given if given is not None else usd_ / crate

    day_v = [(pts_of(d["cost_usd"], d.get("est_pct_points")) if rate else d["cost_usd"]) for d in days]
    cum = []
    a = 0
    for v in day_v:
        a += v
        cum.append(round(a, 2))
    partial_last = X.get("partial_last_day")
    if partial_last is None:
        partial_last = bool(days) and T(days[-1]["to"]) > gen
    hour_total = sum(hours_usd)
    hours_v = [h / crate for h in hours_usd] if rate else list(hours_usd)
    bands = [sum(hours_usd[b * 4:b * 4 + 4]) for b in range(6)]
    peak3 = sorted(range(24), key=lambda i: -hours_usd[i])[:3] if hour_total > 0 else []
    heat = heat_rows(D, crate)
    models = [m for m in (D.get("models") or []) if m["cost_usd"] > 0]
    zero_models = [m for m in (D.get("models") or []) if m["cost_usd"] <= 0]
    has_proj = (bool(projects) or D.get("view") == "system") and cost_total > 0
    top_cost = sum(s["cost_usd"] for s in top)

    # ---- previous week
    pc_prev = (prev or {}).get("cost_usd") or 0
    has_prev = bool(prev) and pc_prev > 0
    prev_partial = has_prev and X.get("previous_week_has_data") is False

    prate = (prev or {}).get("usd_per_pct") or crate  # the previous window's own 1 % of its capacity

    def prev_pts(c):
        return c / prate if rate else None

    def change_text(p):
        if not has_prev:
            return "—"
        c = p.get("prev_week_cost_usd")
        if not c:
            return "جدید"
        if rate:
            pp_ = p.get("prev_pct_points") if p.get("prev_pct_points") is not None else prev_pts(c)
            return f"{fa(pp_, 1)}٪ ← {fa(p['est_pct_points'] if p.get('est_pct_points') is not None else p['cost_usd'] / crate, 1)}٪"
        return f"{usd(c)} ← {usd(p['cost_usd'])}"

    if has_prev:
        pe = T(X["previous_week_end"]) if X.get("previous_week_end") else ws
        plab = f" ({jdm(T(prev['start']))} تا {jdm(pe)})" if prev.get("start") else ""
        now_word = "این پنجره در کل" if past else "این هفته تا اکنون"
        if rate:
            pk = prev.get("capacity_weeks") or 1
            pcap = f"، که با بازنشانی رایگان {fa(pk)} سقف هفتگی بود" if pk > 1 else ""
            prevline = (f"مصرف کل هفتهٔ قبل{plab} {P(prev_pts(pc_prev), 1)} از ظرفیت همان هفته{pcap} ({usd(pc_prev)}) بود؛ "
                        f"{now_word} {P(cost_total / crate, 1)} از ظرفیت این هفته ({usd(cost_total)}) است.")
        else:
            prevline = f"هزینهٔ هفتهٔ قبل{plab} {usd(pc_prev)} بود؛ {now_word} {usd(cost_total)} است."
        if prev_partial:
            prevline += " ثبت‌های هفتهٔ قبل از میانهٔ آن شروع می‌شوند، پس مقایسه ناقص است."
    elif prev and X.get("previous_week_has_data") is True:
        prevline = "در هفتهٔ قبل مصرفی ثبت نشده بود."
    else:
        prevline = "دادهٔ هفتهٔ قبل در دسترس نیست."

    # ---- banner
    def verdict():
        if is_api(D) and (ST == "none" or (ST == "past" and not rate)):
            return ("این مصرف از اعتبار API پرداخت شده است", f"{API_NOTE} هزینهٔ آن در این پنجره {usd(cost_total)} است.")
        if ST == "none":
            miss = []
            if not O:
                miss.append("عدد رسمی برای این پنجره در حافظهٔ نهان Claude Code نیست")
                if O0.get("stale_percent") is not None:
                    miss[-1] += f" (آخرین عدد ثبت‌شده، {fa(O0['stale_percent'])} درصد در {jdm(T(O0['stale_fetched_at']))}، مربوط به پنجرهٔ دیگری است)"
            if not rate_raw:
                miss.append("ضریب تبدیل هنوز ساخته نشده است")
            return ("عدد رسمی یا ضریب تبدیل در دسترس نیست",
                    "؛ ".join(miss) + ". درصد مصرف و پیش‌بینی بدون آن‌ها محاسبه نمی‌شود، پس در ادامه فقط ارزش معادل API (به دلار) و سهم نسبی پروژه‌ها آمده است.")
        if ST == "past":
            if not rate:
                return ("این پنجرهٔ هفتگی پایان یافته و پیش‌بینی ندارد",
                        f"ارزش معادل API کل پنجره {usd(cost_total)} است. ضریب تبدیلی برای تبدیل آن به درصد سقف در دسترس نیست.")
            body = (f"مصرف کل این پنجره حدود {fa(cost_total / crate, 1)} درصد از ظرفیت آن برآورد می‌شود ({usdv(cost_total)})"
                    + (f"؛ ظرفیت این پنجره با {fa(kcap - 1)} بازنشانی رایگان {fa(kcap)} سقف هفتگی است. " if kcap > 1 else ". "))
            if C.get("source") == "limit_hit":
                body += "عدد رسمی این پنجره ثبت نشده است؛ ضریب تبدیل از لحظهٔ رسیدن به سقف هفتگی ساخته شده، چون مصرف در آن لحظه ۱۰۰ درصد بود."
            elif O and not fallback:
                body += f"آخرین عدد رسمی ثبت‌شده در همین پنجره {fa(O['percent'])} درصد بود (دریافت‌شده {jfull(fetched)}، ساعت {hm(fetched)})."
            else:
                src = f" (دریافت‌شده {jfull(T(C['snapshot_fetched_at']))}، ساعت {hm(T(C['snapshot_fetched_at']))})" if C.get("snapshot_fetched_at") else ""
                body += f"عدد رسمی خود این پنجره ثبت نشده است و ضریب تبدیل از اندازهٔ رسمی پنجرهٔ دیگری گرفته شده{src}؛ پس درصدها فقط تقریبی‌اند."
            return ("این پنجرهٔ هفتگی پایان یافته و پیش‌بینی ندارد", body)
        if approx:
            body = (f"تا اکنون حدود {fa(now_pct, 1)} درصد از سقف هفتگی مصرف شده است. این برآورد تقریبی است: عدد رسمی این پنجره هنوز دریافت نشده "
                    f"و ضریب تبدیل {src_txt} ساخته شده است، و فقط مصرف ثبت‌شده در این گزارش را می‌شمارد. ")
        else:
            body = (f"تا اکنون حدود {fa(now_pct, 1)} درصد از سقف هفتگی کل حساب مصرف شده است (عدد رسمی {fa(O['percent'])} درصد برای همهٔ دستگاه‌ها، دریافت‌شده در ساعت {hm(fetched)}). ")
        if ST == "over":
            body += f"تا بازنشانی (ریست) سقف {dur(hours_left * 60)} مانده است."
            return ("سقف هفتگی رسیده است", body)
        body += f"پیش‌بینی مصرف تا بازنشانی (ریست) سقف، {fa(at_reset, 1)} درصد است. "
        if ST == "critical":
            if need is not None and cut_ is not None:
                body += (f"برای رسیدن به بازنشانی بدون رسیدن به سقف، مصرف باید از اکنون زیر {fa(need, 1)} درصد در روز بماند، "
                         f"یعنی حدود {fa(cut_ * 100)} درصد کمتر از آهنگ ۲۴ ساعت گذشته ({fa(burn, 1)} درصد در روز).")
            gm = ((we - hit).total_seconds() / 60)
            return (f"اگر مصرف با همین آهنگ ادامه یابد، حدود ساعت {hm(hit)} {jfull(hit)} به سقف هفتگی می‌رسد، حدود {dur(gm)} پیش از بازنشانی", body.rstrip())
        if ST == "warning":
            body += f"فاصلهٔ پیش‌بینی تا سقف {fa(100 - at_reset, 1)} واحد درصد است."
            return ("با آهنگ فعلی، مصرف تا بازنشانی به سقف هفتگی نمی‌رسد، ولی فاصله کم است", body)
        return ("با آهنگ فعلی، مصرف تا بازنشانی به سقف هفتگی نمی‌رسد", body.rstrip())

    VT, VB = verdict()
    vclass = {"over": "critical"}.get(ST, ST)
    vlabel = {"critical": "هشدار", "over": "هشدار", "warning": "توجه", "ok": "وضعیت", "none": "ناقص", "past": "پنجرهٔ گذشته"}[ST]
    md_ico = {"critical": "warning", "over": "warning", "warning": "warning", "ok": "success", "none": "caution", "past": "info"}[ST]

    # ---- shared text
    unit_col = "از ظرفیت هفته" if HAS else VAL()
    sp_ = C.get("spread") or {}
    share_cc = O0.get("claude_code_share_pct")
    snaps = C.get("snapshots_used") or 0
    if rate:
        m2 = (f"ضریب تبدیل از آخرین اندازهٔ رسمی ساخته می‌شود: ارزش معادل API ثبت‌شده در پنجره تا لحظهٔ دریافت آن عدد، تقسیم بر عدد رسمی ضرب‌در سهم Claude Code از آن"
              + (f" ({fa(share_cc)} درصد)" if share_cc is not None else "")
              + f". حاصل: ۱ درصد از سقف هفتگی برابر {usd2(rate_api)} (معادل API) است. در این پنجره {fa(snaps)} اندازهٔ رسمی ثبت شده است"
              + (f"؛ ضریب در اندازه‌ها از {usd2(sp_['min'])} تا {usd2(sp_['max'])} بوده است" if snaps > 1 and sp_ else "")
              + (". با یک اندازه، ضریب شکننده است." if snaps == 1 else ".")
              + " این ضریب برای همهٔ پروژه‌ها و مدل‌ها یکسان است.")
        if fallback:
            sf = C.get("snapshot_fetched_at")
            m2 += (f" برای این پنجره اندازهٔ رسمی ثبت نشده و ضریب از اندازهٔ پنجرهٔ دیگری ({jfull(T(sf))}، ساعت {hm(T(sf))}) گرفته شده است." if sf else "")
    else:
        m2 = ("مصرف از اعتبار API سقف هفتگی ندارد، پس همهٔ مقدارها به دلار آمده‌اند." if is_api(D)
              else "ضریب تبدیل ساخته نشده است، پس همهٔ مقدارها به دلار (معادل API) آمده‌اند.")
    METHOD = ([("دلارهای این صفحه", f"هر مبلغ دلاری این صفحه هزینهٔ واقعی است، یعنی سهم همان مصرف از پولی که برای اشتراک پرداخت می‌شود: "
                                     f"درصدی که از ظرفیت این {wk} برده، ضرب‌در هزینهٔ هر ۱ درصد آن ({usd2(crate)}). سهم هفته از اشتراک برابر مبلغ ماهانه × ۱۲ ÷ ۳۶۵ "
                                     "برای هر روز است، و بخش مصرف‌نشدهٔ ظرفیت جدا می‌ماند (بخش «هزینهٔ واقعی»).")] if REAL() and crate else []) + [
        ("ارزش معادل API", "هر پاسخ Claude Code بر پایهٔ مدل و نوع توکن (ورودی، خروجی، نوشتن در حافظهٔ نهان، خواندن از آن) با قیمت‌های API به دلار تبدیل می‌شود. "
                           + ("این دلار پرداخت واقعی نیست و در این صفحه فقط وزن نسبی پاسخ‌ها را می‌سنجد، تا روشن شود هر پاسخ چند درصد از سقف را برده است."
                              if REAL() else "این مصرف با کلید API انجام شده، پس همین دلار مبلغی است که از اعتبار API کم شده است."
                              if is_api(D) else "این دلار پرداخت واقعی نیست و فقط وزن نسبی مصرف را می‌سنجد.")),
        ("تبدیل به درصد سقف", m2),
        ("درصد شمارنده و درصد ظرفیت", "در این صفحه دو گونه درصد هست. عدد رسمی، برآورد اکنون، آهنگ مصرف و پیش‌بینی درصد شمارندهٔ سقف هفتگی Claude‌اند، "
                                      "همان که Claude Code نشان می‌دهد. بقیهٔ درصدها (سهم پروژه‌ها، روزها، ساعت‌ها، مدل‌ها و نشست‌ها) از ظرفیت این هفته‌اند: "
                                      "یک سقف هفتگی، و یک سقف دیگر برای هر بازنشانی رایگانی که در هفته به کار رفته باشد. بدون بازنشانی این دو یکی‌اند. "
                                      "«سهم از مصرف» چیز سومی است: سهم هر بخش از کل مصرف همین هفته، که جمعش ۱۰۰٪ است."),
        ("برآورد است، نه فرمول رسمی", "Anthropic فرمول وزن‌دهی سقف هفتگی را منتشر نکرده است. قیمت API فقط تقریبی برای وزن مصرف است و ممکن است نسبت واقعی مدل‌ها یا نوع توکن‌ها با آن فرق داشته باشد."),
    ]
    CEN = (D.get("central") or {}).get("systems")
    if CEN:
        METHOD.append(("سیستم‌ها", f"این گزارش ثبت‌های سیستم‌های {'، '.join(CEN)} را دارد که خلاصهٔ مصرف خود را به مرکز می‌فرستند. "
                       "ضریب تبدیل از مصرف همهٔ آن‌ها ساخته می‌شود. مصرف سیستمی که به مرکز وصل نیست در این گزارش نیست، "
                       "ولی در عدد رسمی هست؛ اگر چنین سیستمی مصرف داشته باشد، سهم سیستم‌های متصل کمی بیش از واقع دیده می‌شود."))
    elif O and rate and not past:
        METHOD.append(("دستگاه‌های دیگر", "عدد رسمی مصرف همهٔ دستگاه‌هایی را که با این حساب کار می‌کنند با هم نشان می‌دهد، ولی ثبت‌های این گزارش فقط از همین رایانه است. ضریب تبدیل کل عدد رسمی را به مصرف همین رایانه نسبت می‌دهد؛ برای همین مجموع سهم پروژه‌ها تقریباً با عدد رسمی برابر می‌شود. اگر دستگاه‌های دیگر هم در این هفته مصرف داشته‌اند، درصد هر پروژه از سقف بیش از واقع است و پیش‌بینی هم فقط آهنگ مصرف همین رایانه را می‌بیند. نسبت پروژه‌ها به یکدیگر از این خطا اثر نمی‌پذیرد."))
    else:
        METHOD.append(("دستگاه‌های دیگر", "مصرف رایانه‌ها و برنامه‌های دیگر در ثبت‌های همین رایانه نیست."))
    if past:
        METHOD.append(("عدد رسمی", "عدد رسمی را Claude Code در حافظهٔ نهان خودش نگه می‌دارد و فقط برای پنجرهٔ جاری است؛ برای پنجرهٔ گذشته فقط اندازه‌هایی هست که همین گزارش‌ها در آن پنجره ثبت کرده‌اند."))
        METHOD.append(("پیش‌بینی", "برای پنجرهٔ پایان‌یافته پیش‌بینی ساخته نمی‌شود. درصد مصرف کل پنجره = هزینهٔ کل ÷ ضریب تبدیل."))
    else:
        if O:
            METHOD.append(("تازگی عدد رسمی", f"عدد رسمی را Claude Code در حافظهٔ نهان خودش نگه می‌دارد و فقط به اندازهٔ تازگی همان حافظه معتبر است. در این گزارش {dur(age_min)} پیش دریافت شده است."
                           + (" برآورد ممکن است از واقعیت دور باشد." if age_min > 180 else "")))
        else:
            METHOD.append(("تازگی عدد رسمی", "عدد رسمی این پنجره هنوز در حافظهٔ نهان Claude Code نیست. Claude Code این عدد را فقط گاه‌به‌گاه از Anthropic می‌گیرد"
                           + (f"؛ ضریب تبدیل {src_txt} ساخته شده است، پس برآورد اکنون و پیش‌بینی تقریبی‌اند و مصرف دستگاه‌هایی را که در این گزارش نیستند نمی‌بینند." if approx else ".")))
        if burn is not None and rate and now_pct is not None:
            avg = X.get("burn_pct_per_day_window_avg")
            METHOD.append(("پیش‌بینی", ("برآورد اکنون = هزینهٔ ثبت‌شده از آغاز پنجره (یا از آخرین بازنشانی) ÷ ضریب" if approx
                                        else "برآورد اکنون = عدد رسمی + (هزینهٔ ثبت‌شده پس از دریافت آن ÷ ضریب)")
                           + f". آهنگ مصرف = هزینهٔ ۲۴ ساعت گذشته ÷ ضریب، یعنی {fa(burn, 1)} درصد در روز. پیش‌بینی در بازنشانی = برآورد اکنون + آهنگ × ساعت‌های باقی‌مانده ÷ ۲۴. زمان رسیدن به ۱۰۰ درصد فقط اگر پیش از بازنشانی باشد گزارش می‌شود. این برون‌یابی خطی است"
                           + (f"؛ میانگین کل پنجره تا اکنون {fa(avg, 1)} درصد در روز بوده است، پس اگر آهنگ کار عوض شود پیش‌بینی هم عوض می‌شود." if avg is not None else "؛ اگر آهنگ کار عوض شود پیش‌بینی هم عوض می‌شود.")))
        else:
            METHOD.append(("پیش‌بینی", "پیش‌بینی ساخته نشد."))
    tk = f"{PR(cache_read_share, 1)} توکن‌ها خواندن از حافظهٔ نهان است که ارزان‌ترین نوع توکن است"
    if ctt_sum > 0 and ctt.get("cache_read") is not None:
        tk += f"؛ همین خواندن فقط {PR(ctt['cache_read'] / ctt_sum, 1)} هزینه را می‌سازد (خروجی {PR(ctt['output'] / ctt_sum, 1)}، نوشتن در حافظهٔ نهان {PR((ctt['cache_write_5m'] + ctt['cache_write_1h']) / ctt_sum, 1)}، ورودی {PR(ctt['input'] / ctt_sum, 1)})"
    METHOD.append(("توکن یا هزینه", tk + ". به همین دلیل سهم پروژه‌ها بر پایهٔ هزینه سنجیده می‌شود؛ سهم توکن فقط برای مقایسه آمده است."))
    METHOD.append(("سهم زیرعامل", "بخشی از هزینه که دستیارهای فرعی (زیرعامل‌ها یا sub-agent) ساخته‌اند، نه خود نشست اصلی."))
    METHOD.append(("روزها و ساعت‌ها", f"روزها از لحظهٔ بازنشانی ({hm(ws)}) شمرده می‌شوند، نه از نیمه‌شب. همهٔ ساعت‌ها {TZ}؛ هر ستون ساعت همهٔ دقیقه‌های همان ساعت را در بر می‌گیرد (ستون ۰۰ یعنی بعد از نیمه‌شب، پیش از ساعت یک)."))

    files_in = D.get("files") or []
    FILE_DESC = {"claude-weekly-summary.html": "همین گزارش با نمودار، برای مرورگر",
                 "all-projects.csv": "همهٔ پاسخ‌ها، همهٔ پروژه‌ها", "sessions.csv": "یک ردیف برای هر نشست",
                 "report-data.json": "دادهٔ خام همین گزارش (برای ابزارهای دیگر)"}
    FILES = [(n, FILE_DESC[n]) for n in ("claude-weekly-summary.html", "all-projects.csv", "sessions.csv", "report-data.json")]
    san = lambda s: re.sub(r'[<>:"/\\|?*]', "_", s)
    for f in files_in:
        if f.startswith("project-") and f.endswith(".csv"):
            nm = next((p["name"] for p in projects if san(p["name"]) == f[8:-4]), f[8:-4])
            FILES.append((f, f"پاسخ‌های پروژهٔ {nm}"))
    if not files_in:
        FILES += [(f"project-{san(p['name'])}.csv", f"پاسخ‌های پروژهٔ {p['name']}") for p in projects]

    sess_label = (f"همهٔ {fa(len(top))} نشست این {wk} به ترتیب هزینه آمده‌اند." if len(top) >= tot["sessions"]
                  else (f"{PR(top_cost / cost_total)} هزینهٔ {wk} مربوط به این {fa(len(top))} نشست از {fa(tot['sessions'])} نشست است." if cost_total else ""))
    peak_txt = (f"بیشترین مصرف در ساعت‌های {'، '.join(hlab(i) for i in peak3)} بوده است ({PR(sum(hours_usd[i] for i in peak3) / hour_total)} از کل هزینه)." if peak3 else "")
    if rate and not past and O and kcap > 1:
        ptot_txt = (f"مجموع سهم پروژه‌ها {P(sum_pts, 1)} از ظرفیت این هفته است، که با بازنشانی رایگان {fa(kcap)} سقف هفتگی است. "
                    f"این مجموع مصرف پیش از بازنشانی را هم در بر دارد، ولی عدد رسمی ({P(O['percent'])}) فقط مصرف پس از بازنشانی را از یک سقف می‌شمارد. "
                    "ضریب تبدیل کل عدد رسمی را به همین رایانه نسبت می‌دهد؛ اگر دستگاه‌های دیگر هم مصرف داشته‌اند، این درصدها بیش از واقع‌اند، "
                    "ولی نسبت پروژه‌ها به یکدیگر دقیق است.")
    elif rate and not past and O:
        ptot_txt = f"مجموع سهم پروژه‌ها {P(sum_pts, 1)} از ظرفیت این هفته است و تقریباً با عدد رسمی کل حساب ({P(O['percent'])}) برابر است، چون ضریب تبدیل کل آن عدد را به همین رایانه نسبت می‌دهد. اگر دستگاه‌های دیگر هم مصرف داشته‌اند، این درصدها بیش از واقع‌اند؛ نسبت پروژه‌ها به یکدیگر دقیق است."
    elif rate:
        ptot_txt = f"مجموع سهم پروژه‌ها {P(sum_pts, 1)} از ظرفیت این {wk} است" + ("؛ درصدها تقریبی‌اند، چون ضریب از اندازهٔ رسمی پنجرهٔ دیگری آمده است." if fallback else ".")
    else:
        ptot_txt = ""
    breakdown = "، ".join(f"{BREAKDOWN.get(b['key'], b.get('display_name', b['key']))} {P(b['percent'])}" for b in (O0.get("breakdown") or [])) if O else ""
    if rate and C.get("source") == "limit_hit":
        calib = (f"ضریب تبدیل: هر ۱ درصد از سقف هفتگی ≈ {usd2(rate_api)} ارزش معادل API، ساخته‌شده از لحظهٔ رسیدن به سقف هفتگی در همین پنجره "
                 "(مصرف ثبت‌شده تا آن لحظه ÷ ۱۰۰).")
    elif rate and C.get("source") == "borrowed":
        calib = f"ضریب تبدیل: هر ۱ درصد از سقف هفتگی ≈ {usd2(rate_api)} ارزش معادل API، ساخته‌شده {src_txt}."
    elif rate:
        calib = (f"ضریب تبدیل: هر ۱ درصد از سقف هفتگی ≈ {usd2(rate_api)} ارزش معادل API، از {fa(snaps)} اندازهٔ رسمی"
                 + (f" (از {usd2(sp_['min'])} تا {usd2(sp_['max'])})" if snaps > 1 and sp_ else "")
                 + ("، گرفته‌شده از پنجرهٔ دیگر." if fallback else "."))
    else:
        calib = "مصرف از اعتبار API سقف هفتگی ندارد، پس درصد و پیش‌بینی ندارد." if is_api(D) else "ضریب تبدیل ساخته نشده است."
    if rate and kcap > 1:
        calib += f" ظرفیت این هفته {fa(kcap)} سقف است، پس هر ۱ درصد از ظرفیت آن ≈ {usd2(crate)}."
    if breakdown:
        calib += f" سهم هر بخش از مصرف رسمی: {breakdown}."

    t = tot["tokens"]
    unknown = D.get("unknown_models") or {}
    extra_lines = []
    if zero_models:
        extra_lines.append(("بدون هزینه", "، ".join(f"{m['model']} ({fa(m['responses'])} پاسخ)" for m in zero_models)))
    tech = D.get("technical") or {}
    ledger = ""
    if tech.get("ledger_responses") is not None:
        ledger = f"{fa(tech['ledger_responses'])} پاسخ و {fa(tech.get('ledger_snapshots', 0))} اندازهٔ رسمی در دفترچهٔ ثبت"
    scan = ""
    if tech.get("files_scanned") is not None:
        scan = f"{fa(tech['files_scanned'])} فایل بررسی شد، {fa(tech.get('files_read', 0))} خوانده شد؛ {fa(tech.get('responses_added', 0))} پاسخ تازه اضافه شد"
    prices_src = (D.get("prices") or {}).get("source")

    # ---- additions of 2026-10: system view, real cost, resets, validity, tokens, old models
    SYSV = D.get("view") == "system"
    sysname = (D.get("system") or {}).get("name") or ""
    TITLE = span_name(D)
    SB = D.get("subscription") or {}
    TB = D.get("tokens_breakdown") or {}
    VA = D.get("validity") or {}
    OLD = old_rows(D)
    resets = [r for r in (C.get("resets") or []) if T(r["resumed_at"]) <= gen]
    consumed = E.get("window_consumed_pct")

    reset_txt = ""
    for r in resets:
        if r.get("hit_at"):
            h0, r0 = T(r["hit_at"]), T(r["resumed_at"])
            reset_txt += (f"در این پنجره سقف هفتگی {jfull(h0)} ساعت {hm(h0)} پر شد، ولی کار {dur((r0 - h0).total_seconds() / 60)} بعد دوباره آغاز شد؛ "
                          "پس در این فاصله یک بازنشانی رایگان سقف هفتگی به کار رفته و شمارندهٔ سقف از نو شروع شده است"
                          + ("، و عدد رسمی بعدی هم این را تأیید می‌کند. " if r.get("confirmed") else " (هنوز عدد رسمی تازه‌ای این را تأیید نکرده است). "))
        else:
            r0 = T(r["resumed_at"])
            reset_txt += f"عدد رسمی پس از {jfull(r0)} ساعت {hm(r0)} از {fa(r['level_before'])} درصد پایین آمد؛ پس در میانهٔ پنجره یک بازنشانی رایگان سقف هفتگی به کار رفته است. "
    if resets and consumed is not None:
        reset_txt += (f"هر بازنشانی یک سقف هفتگی به ظرفیت این پنجره افزوده است، پس ظرفیت آن {fa(kcap)} سقف است و مصرف کل پنجره تا اکنون "
                      f"حدود {fa(consumed / kcap, 1)} درصد از این ظرفیت است (معادل {fa(consumed / 100, 2)} سقف هفتگی). "
                      "ضریب تبدیل فقط از مصرف پس از بازنشانی ساخته شده است، چون عدد رسمی فقط همان را می‌شمارد.")

    # real cost (subscription)
    sub_ok = SB.get("per_pct_usd") is not None and SB.get("period_cost_usd") is not None
    plans = SB.get("plans") or []
    plan_txt = ""
    if plans:
        if len(plans) == 1:
            plan_txt = f"طرح {plans[0]['name']}، {usd(plans[0]['monthly_usd'])} در ماه" if plans[0].get("monthly_usd") else f"طرح {plans[0]['name']}"
        else:
            plan_txt = "طرح در این بازه عوض شده است: " + "؛ ".join(
                f"از {jdm(T(p['from']))} {hm(T(p['from']))} تا {jdm(T(p['to']))} {hm(T(p['to']))} طرح {p['name']}"
                + (f" ({usd(p['monthly_usd'])} در ماه)" if p.get("monthly_usd") else "") for p in plans)
    sub_lines = []
    if sub_ok:
        used, per = SB["used_pct"], SB["per_pct_usd"]
        sub_lines.append(f"{plan_txt}. سهم این {'پنجره' if past else 'هفته'} از اشتراک {usd2(SB['period_cost_usd'])} است"
                         + (" و هزینهٔ اشتراک به نسبت روزهای هر طرح تقسیم شده است." if len(plans) > 1 else "."))
        if used > SB["capacity_pct"]:
            sub_lines.append(f"در این پنجره بیش از ظرفیت آن مصرف شد ({fa(used)} درصد)، پس سهم هفته به نسبت مصرف تقسیم شده است: هر ۱ درصد {usd2(per)}.")
        else:
            sub_lines.append(f"هر ۱ درصد از ظرفیت این {'پنجره' if past else 'هفته'} {usd2(per)} هزینهٔ واقعی دارد"
                             + (f"؛ ظرفیت این هفته با بازنشانی رایگان {fa(kcap)} سقف است، پس همان سهم اشتراک میان ظرفیت بیشتری تقسیم شده است" if kcap > 1 else "")
                             + f". بخش مصرف‌نشدهٔ ظرفیت ({fa(SB['unused_pct'], 1)} درصد) {usd2(SB['unused_usd'])} است.")
        if SB.get("value_multiple"):
            sub_lines.append(f"ارزش معادل API همین مصرف {usd(SB['api_value_usd'])} است، یعنی {fa(SB['value_multiple'])} برابر هزینهٔ واقعی. "
                             "این اختلاف همان تخفیفی است که اشتراک نسبت به خرید توکن از API دارد.")
        if (SB.get("outside_records_usd") or 0) >= 0.01 * SB["period_cost_usd"]:
            sub_lines.append(f"{usd2(SB['outside_records_usd'])} از سهم هفته به مصرفی برمی‌گردد که در ثبت‌های این سیستم نیست، "
                             "یعنی مصرف سیستم‌های دیگر پیش از بازنشانی.")
        if SB.get("plan_assumed_before_first_seen"):
            sub_lines.append("طرح اشتراک برای بخشی از این بازه ثبت نشده بود (ثبت آن از ۱۳ مهر ۱۴۰۵ آغاز شد) و همان طرحی فرض شده که نخستین بار دیده شد.")
    elif plans:
        sub_lines.append(f"{plan_txt}. قیمت این طرح در report-settings.json تعریف نشده است، پس هزینهٔ واقعی محاسبه نمی‌شود.")
    else:
        sub_lines.append("طرح اشتراک هنوز ثبت نشده است (با نخستین اجرای عادی ثبت می‌شود)، پس هزینهٔ واقعی محاسبه نمی‌شود.")

    # validity
    bt = VA.get("backtest") or []
    bt_ok = [b for b in bt if "error_pts" in b]
    val_items = []
    if bt_ok:
        val_items.append(("آزمون پسین", f"هر عدد رسمی تازه با برآوردی مقایسه شد که گزارش از عدد رسمی قبلی و مصرف پس از آن ساخته بود. میانگین خطا "
                          f"{fa(VA['backtest_mean_abs_error_pts'], 2)} واحد درصد در {fa(len(bt_ok))} مقایسه است. عدد رسمی به عدد صحیح گرد می‌شود، "
                          "پس خطای کمتر از یک واحد در حد همین گرد کردن است."))
    else:
        val_items.append(("آزمون پسین", "در این پنجره هنوز دو عدد رسمی پیاپی که بتوان یکی را از دیگری پیش‌بینی کرد ثبت نشده است."))
    obs = VA.get("observations") or C.get("observations") or []
    offs = [o for o in obs if o["kind"] == "official" and o.get("usd_per_pct")]
    hits = [o for o in obs if o["kind"] == "limit_hit" and o.get("usd_per_pct")]
    if offs:
        lo_, hi_ = min(o["usd_per_pct"] for o in offs), max(o["usd_per_pct"] for o in offs)
        val_items.append(("پایداری ضریب", f"ضریب تبدیل در {fa(len(offs))} اندازهٔ رسمی این پنجره از {usd2(lo_)} تا {usd2(hi_)} برای هر ۱ درصد بوده است"
                          + (f" (اختلاف {fa((hi_ - lo_) / lo_ * 100, 1)} درصد)." if len(offs) > 1 else ".")))
    for o in hits:
        hb = T(o["at"])
        txt = f"در لحظهٔ رسیدن به سقف ({jfull(hb)} ساعت {hm(hb)}) مصرف ثبت‌شدهٔ همین سیستم {usd2(o['usd_per_pct'])} برای هر ۱ درصد بود."
        if rate_api and o["usd_per_pct"] < rate_api:
            txt += (f" اگر نرخ واقعی در کل پنجره همان {usd2(rate_api)} بوده باشد، حدود {fa((1 - o['usd_per_pct'] / rate_api) * 100)} درصد از مصرف تا آن لحظه "
                    "از سیستم‌های دیگر بوده است.")
        val_items.append(("رسیدن به سقف", txt))
    syss = VA.get("systems_included") or ([sysname] if sysname else [])
    if D.get("central"):
        val_items.append(("پوشش", f"این گزارش ثبت‌های سیستم‌های {'، '.join(syss)} را دارد که به مرکز وصل‌اند. عدد رسمی مصرف همهٔ سیستم‌ها را با هم می‌شمارد، "
                          "پس اگر سیستمی بیرون از این فهرست هم مصرف داشته باشد، سهم این سیستم‌ها کمی بیش از واقع دیده می‌شود."))
    else:
        val_items.append(("پوشش", f"این گزارش فقط ثبت‌های سیستم {'، '.join(syss)} را دارد، ولی عدد رسمی مصرف همهٔ سیستم‌ها را با هم می‌شمارد. "
                          "تا وقتی گزارش مرکزی آغاز به کار نکرده است، سهم این سیستم بیش از واقع دیده می‌شود."))
    if VA.get("prices_source"):
        val_items.append(("قیمت‌ها", f"قیمت‌های API از «{VA['prices_source']}» آمده است. اگر Anthropic قیمتی را تغییر دهد، با به‌روز کردن prices.json همهٔ تاریخچه دوباره وزن‌دهی می‌شود."))

    METHOD.insert(2, ("هزینهٔ واقعی", "مبلغ اشتراک (از روی طرح حساب، که Claude Code در تنظیماتش نگه می‌دارد) به نسبت روزها میان هفته‌ها تقسیم می‌شود: "
                      "سهم یک هفته = مبلغ ماهانه × ۱۲ ÷ ۵۲. هر ۱ درصد از ظرفیت هفته یک‌صدم سهم هفته است. ظرفیت هفته‌ای که در آن بازنشانی رایگان به کار رفته، یک سقف بیشتر است، "
                      "پس همان سهم میان ظرفیت بیشتری تقسیم می‌شود؛ اگر بیش از ظرفیت مصرف شود، سهم هفته به نسبت مصرف تقسیم می‌شود. "
                      "اگر طرح در میانهٔ هفته عوض شود، هر روز با طرح همان روز حساب می‌شود."))
    METHOD.insert(3, ("بازنشانی در میانهٔ پنجره", "اگر Claude Code پیام رسیدن به سقف هفتگی را ثبت کرده باشد و کار پیش از زمان بازنشانی دوباره ادامه یافته باشد، "
                      "یا عدد رسمی در میانهٔ پنجره پایین بیاید، شمارنده از نو شروع شده است. چنین چیزی وقتی رخ می‌دهد که یک بازنشانی رایگان سقف هفتگی، که گاهی در اختیار حساب است، به کار برود. "
                      "در این حالت ضریب تبدیل فقط از مصرف پس از آن ساخته می‌شود و مصرف پیش از آن دیگر در شمارندهٔ سقف نیست. ولی بازنشانی یک سقف کامل به ظرفیت هفته می‌افزاید، "
                      "و سهم پروژه‌ها و درصدهای دیگر صفحه، با مصرف پیش و پس از بازنشانی، از همین ظرفیت افزوده‌اند."))
    FILE_DESC.update({"system-summary.html": "خلاصهٔ سیستم بی‌نام پروژه‌ها، با نمودار؛ برای نشان دادن به دیگران",
                      "system-summary.json": "دادهٔ خلاصهٔ سیستم؛ همان که به گزارش مرکزی فرستاده می‌شود",
                      "claude-monthly-summary.html": "گزارش ماهانه با نمودار",
                      "agents.csv": "یک ردیف برای هر اجرای زیرعامل: نوع، کار، مدل، مدت و مصرف"})
    if files_in:
        FILES = [(n, FILE_DESC[n]) for n in files_in if n in FILE_DESC] + [x for x in FILES if x[0].startswith("project-")]
    if SYSV:
        FILES = [(n, d) for n, d in FILES if n.startswith("system-")]
        METHOD = [(k, v) for k, v in METHOD if k not in ("سهم زیرعامل",)]

    RS = D.get("reset_split")
    RS_AT = T(RS["at"]) if RS else None
    RS_WHEN = f"{jfull(RS_AT)}، ساعت {hm(RS_AT)}" if RS else ""

    g = locals()
    return g


def reset_lines(g):
    """Q2 of private/designs/report-additions-design.md: one sentence per section on the part of it that came before a free mid-window reset."""
    RS, rate = g.get("RS"), g.get("crate")
    if not RS:
        return {}
    when = g["RS_WHEN"]
    amt_ = (lambda c: f"{P(c / rate, 1)} از ظرفیت هفته ({usdv(c)})") if rate else (lambda c: f"{usdv(c)}")
    out = {"share": (f"{PR(RS['share_before'])} مصرف این پنجره، یعنی {amt_(RS['cost_before_usd'])}، پیش از بازنشانی رایگان {when} بود و دیگر در شمارندهٔ سقف نیست.")}
    pb = RS.get("projects_before_usd") or {}
    if pb and not g["SYSV"]:
        out["projects"] = ("پیش از بازنشانی رایگان " + when + "، " + "، ".join(f"{k} {amt_(v)}" for k, v in pb.items() if v >= 0.01)
                           + " مصرف کرده بودند. این بخش در سهم پروژه‌ها آمده است، ولی دیگر در شمارندهٔ سقف نیست.")
    else:
        out["projects"] = out["share"]
    out["days"] = f"ستون‌های کم‌رنگ پیش از بازنشانی رایگان {when} است. مصرف پیش از این لحظه، یعنی {amt_(RS['cost_before_usd'])}، دیگر در شمارندهٔ سقف نیست."
    out["hours"] = f"{PR(RS['share_before'])} مصرف این نمودار پیش از بازنشانی رایگان {when} بود."
    out["sessions"] = f"مصرف نشست‌هایی که پیش از {when} کار کرده‌اند تا آن لحظه ({PR(RS['share_before'])} کل پنجره) پیش از بازنشانی رایگان است و دیگر در شمارندهٔ سقف نیست."
    return out


# ================================================================= HTML
FONT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "Vazirmatn-wght.woff2")


@functools.lru_cache(maxsize=4)
def font_css(url=None):
    """@font-face for Vazirmatn (SIL OFL, fonts/OFL.txt), one variable file for every weight. `url`: where a server serves the
    file; without it the file is embedded, so a saved page needs nothing else. No font file: the system fonts stay."""
    if not url:
        try:
            with open(FONT_FILE, "rb") as f:
                url = "data:font/woff2;base64," + base64.b64encode(f.read()).decode("ascii")
        except OSError:
            return ""
    return (f'<style>@font-face{{font-family:Vazirmatn;src:url("{url}") format("woff2");font-weight:100 900;font-style:normal;'
            'font-display:swap}</style>')


def render_html(D, font_url=None):
    """The report page, in topic tabs, the efficiency analysis included (2026-10-06). `font_url`: see font_css."""
    tok_ = _CW.set(cap_word(D))
    tok2 = _REAL.set((D.get("money") or {}).get("mode") == "real")
    try:
        return _render_html(D, font_url)
    finally:
        _REAL.reset(tok2)
        _CW.reset(tok_)


def _render_html(D, font_url):
    page = render_monthly_html(D) if D.get("kind") in ("monthly", "period") else _report_page(D)
    scn = scenario_html(D)
    if scn:  # placed right under the header; tabify keeps the banner above the tabs and moves the gap section to the summary
        page = page.replace("</header>", "</header>" + scn, 1)
    # a Claude window page has elapsed time inside its forecast chart instead (2026-10-10)
    pace = _pace_html(D) if D.get("kind") in ("monthly", "period") else ""
    if pace:  # tabify moves it to the summary tab
        page = page.replace("</header>", "</header>" + pace, 1)
    mcum = _mcum_html(D)
    if mcum:  # tabify moves it to the top of the models tab
        page = page.replace("</header>", "</header>" + mcum, 1)
    out = tabify(page, D).replace("</head>", (SCN_CSS if scn else "") + font_css(font_url) + "</head>", 1)
    out = out.replace(CMP_BAR_SLOT, cmp_bar(D))
    if (D.get("scenario") or {}).get("mode") == "new":
        out = out.replace("<title>", "<title>فرضی · ", 1)
    acc = D.get("account") or {}
    if (acc.get("count") or 0) > 1 and acc.get("name"):
        # several accounts (2026-10-07): the line under the heading says whose page this is (sub_line), the tab title too
        out = out.replace(f" | {SITE_NAME}</title>", f" | {esc(acc['name'])} | {SITE_NAME}</title>", 1)
    return out


# ================================================================= the «what if» view (2026-10-07, private/designs/model-upgrade-scenario-design.md)
SCN_CSS = """<style>
.scnb{position:relative;background:#fff4d6;color:#3d2b00;border:1px solid #f2b33d;border-inline-start:6px solid #e0a020;border-radius:12px;
 padding:14px 18px;margin:0 0 18px;line-height:1.95}
.scnb::before{content:"";position:fixed;top:0;left:0;right:0;height:5px;background:#f2b33d;z-index:40;pointer-events:none}
.scnb h2{margin:0 0 6px;font-size:1.08rem;color:inherit}
.scnb p,.scng p{margin:5px 0}
.scnb .scna{font-size:.86rem;opacity:.88}
.scnb bdi.lat,.scng bdi.lat{direction:ltr;unicode-bidi:isolate;white-space:nowrap}
a.scn-go{display:inline-block;margin-top:8px;padding:6px 14px;border-radius:9px;background:#f2b33d;color:#2b1d00;font-weight:700;text-decoration:none}
a.scn-go:hover{filter:brightness(1.06)}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .scnb{background:#3a2c0c;color:#f6e3b4;border-color:#8a6a1e;border-inline-start-color:#e0a020}}
:root[data-theme="dark"] .scnb{background:#3a2c0c;color:#f6e3b4;border-color:#8a6a1e;border-inline-start-color:#e0a020}
@media print{.scnb::before{display:none}a.scn-go{display:none}}
</style>"""


def _scn_lines(D):
    """The «what if» figures as sentences (HTML): what would not have been used, by whom, and what it did to the limit."""
    S = D.get("scenario") or {}
    gap = S.get("gap_pct_points")
    out = []
    if S.get("kind") == "window":
        past = bool((D.get("window_extra") or {}).get("is_past_window") or (D.get("window") or {}).get("weeks_ago"))
        R, N = S.get("real") or {}, S.get("new") or {}
        span = "این پنجره" if past else "این هفته تا اکنون"
        if gap is None or R.get("now") is None:
            out.append(f"در {span} {usdv(S.get('gap_usd') or 0)} کمتر مصرف می‌شد.")
        else:
            reset = (R.get("consumed") or 0) - (R.get("now") or 0) > 0.5
            if past or reset:
                t = f"در {span} {fa(gap, 1)} واحد درصد از سقف کمتر مصرف می‌شد: کل مصرف پنجره {P(N['consumed'], 1)} به‌جای {P(R['consumed'], 1)} بود"
                if reset and not past:
                    t += f" و برآورد اکنون {P(N['now'], 1)} به‌جای {P(R['now'], 1)} است"
            else:
                t = f"در {span} {fa(gap, 1)} واحد درصد از سقف کمتر مصرف می‌شد: برآورد اکنون {P(N['now'], 1)} به‌جای {P(R['now'], 1)} است"
                if N.get("at_reset") is not None and R.get("at_reset") is not None:
                    t += f" و پیش‌بینی پایان هفته {P(N['at_reset'], 1)} به‌جای {P(R['at_reset'], 1)}"
            t += "."
            extra = []
            if S.get("gap_days_work"):
                extra.append(f"حدود {fa(S['gap_days_work'], 1)} روز کار با آهنگ میانگین {'این پنجره' if past else 'این هفته'}")
            if S.get("gap_usd_subscription") is not None:
                extra.append(f"{usd2(S['gap_usd_subscription'])} از هزینهٔ اشتراک")
            if extra:
                t += " این فاصله برابر " + " و ".join(extra) + " است."
            out.append(t)
    else:
        if gap is None:
            out.append(f"در این بازه {usdv(S.get('gap_usd') or 0)} کمتر مصرف می‌شد.")
        else:
            t = (f"در این {CW()} {fa(gap, 1)} واحد درصد از ظرفیت آن کمتر مصرف می‌شد: {P(S['new_shown_pct'], 1)} به‌جای {P(S['real_shown_pct'], 1)}. "
                 f"این فاصله برابر حدود {fa(S.get('gap_days_limit') or 0, 1)} روز از سقف هفتگی است")
            if S.get("gap_usd_subscription") is not None:
                t += f"، یا {usd2(S['gap_usd_subscription'])} از هزینهٔ اشتراک"
            out.append(t + ".")
    # who: each project's part of the gap
    rows = [p for p in S.get("by_project") or [] if ((p.get("gap_pct") if gap is not None else p.get("gap_usd")) or 0) > 0.005]
    if len(rows) == 1:
        out.append(f'همهٔ این فاصله از پروژهٔ <bdi class="lat">{esc(rows[0]["name"])}</bdi> است.')
    elif rows:
        out.append("سهم پروژه‌ها از این فاصله: " + "، ".join(
            f'<bdi class="lat">{esc(p["name"])}</bdi> {fa(p["gap_pct"], 1) + " واحد درصد" if gap is not None else usd(p["gap_usd"])} ({share(p["share_of_gap"])})'
            for p in rows) + ".")
    # the limit: when it was reached, and when it would have been
    L = S.get("limit") or {}
    if L.get("real_at"):
        ra = T(L["real_at"])
        na = T(L["new_at"]) if L.get("new_at") else None
        later = f"{dur((na - ra).total_seconds() / 60)} دیرتر، " if na and na > ra else ""
        if L.get("real_kind") == "hit":
            t = f"سقف هفتگی که {jfull(ra)} ساعت {hm(ra)} پر شد"
            if L.get("new_kind") == "hit":
                t += f"، {later}{jfull(na)} ساعت {hm(na)} پر می‌شد."
            elif L.get("new_kind") == "forecast":
                t += f"، تا اکنون پر نمی‌شد؛ با آهنگ ۲۴ ساعت گذشته {jfull(na)} ساعت {hm(na)} پر می‌شد."
            else:
                past = S.get("kind") == "window" and bool((D.get("window_extra") or {}).get("is_past_window"))
                t += (" تا پایان پنجره پر نمی‌شد و بازنشانی رایگان سقف هفتگی لازم نمی‌شد." if past
                      else "، تا اکنون پر نمی‌شد و پیش‌بینی می‌شود تا بازنشانی هم پر نشود.")
            out.append(t)
        else:
            t = f"پیش‌بینی می‌شود سقف هفتگی {jfull(ra)} ساعت {hm(ra)} پر شود؛ با مدل تازه "
            t += f"{later}{jfull(na)} ساعت {hm(na)} پر می‌شد." if na else "تا بازنشانی پر نمی‌شد."
            out.append(t)
    return out


def _scn_pairs(S):
    return "، ".join(f'<bdi class="lat">{esc(x["from"])}</bdi> ← <bdi class="lat">{esc(x["to"])}</bdi>: {fa(x["responses"])} پاسخ'
                     for x in S.get("pairs") or [])


def scenario_html(D):
    """In the «what if» view, the coloured banner that says the page is hypothetical, with the gap to the real one; in the real
    view, a short section in the summary tab with the same gap and a link to the «what if» view, when there is a gap."""
    S = D.get("scenario")
    if not S:
        return ""
    served = D.get("served")
    has_gap = (S.get("gap_pct_points") or 0) >= 0.05 if S.get("gap_pct_points") is not None else (S.get("gap_usd") or 0) >= 0.5
    if S.get("mode") == "new":
        body = "".join(f"<p>{x}</p>" for x in _scn_lines(D)) if has_gap else \
            "<p>در این بازه هیچ پاسخی پس از آمدن مدل تازه‌تر همان خانواده با مدل قدیمی داده نشده است، پس این صفحه با گزارش واقعی یکی است.</p>"
        pairs = _scn_pairs(S)
        note = ("در این محاسبه فرض شده مدل تازه برای همان کار همان تعداد توکن مصرف می‌کرد و فقط قیمت هر توکن عوض می‌شد. "
                "عدد رسمی Claude و ضریب تبدیل دلار به درصد همان عددهای واقعی است، چون ویژگی سقف‌اند، نه مصرف."
                + (f" جابه‌جایی‌ها: {pairs}." if pairs else ""))
        back = '<a class="scn-go" href="#scn">بازگشت به گزارش واقعی</a>' if served else ""
        return (f'<div class="scnb" role="note"><h2>این گزارش فرضی است: اگر به‌جای مدل‌های قدیمی مدل تازه به کار رفته بود</h2>'
                f'{body}<p class="scna">{note}</p>{back}</div>')
    if not has_gap:
        return ""
    go = '<a class="scn-go" href="#scn">دیدن همهٔ گزارش در حالت «اگر»</a>' if served else ""
    pairs = _scn_pairs(S)
    lede = ("پاسخ‌هایی که پس از آمدن مدل تازه‌تر همان خانواده هنوز با مدل قدیمی داده شدند، اینجا با قیمت مدل تازه دوباره حساب شده‌اند"
            + (f" ({pairs})" if pairs else "") + ". فرض این است که مدل تازه همان تعداد توکن مصرف می‌کرد.")
    return (f'<section id="scngap" class="scng"><h2>اگر مدل تازه به کار رفته بود</h2><p class="lede">{lede}</p>'
            + "".join(f"<p>{x}</p>" for x in _scn_lines(D)) + go + "</section>")


def _report_page(D):
    g = _make(D)
    globals_ = g
    ws, we, gen, W, O, O0, C, E = g["ws"], g["we"], g["gen"], g["W"], g["O"], g["O0"], g["C"], g["E"]
    rate, HAS, ST, past, projects, top, models, days = g["rate"], g["HAS"], g["ST"], g["past"], g["projects"], g["top"], g["models"], g["days"]
    tot, now_pct, burn, at_reset, hit, hours_left = g["tot"], g["now_pct"], g["burn"], g["at_reset"], g["hit"], g["hours_left"]
    pc, cum, day_v, hours_v, hours_usd, peak3 = g["pc"], g["cum"], g["day_v"], g["hours_v"], g["hours_usd"], g["peak3"]
    fetched, age_min, need, cost_total, TZ, fallback = g["fetched"], g["age_min"], g["need"], g["cost_total"], g["TZ"], g["fallback"]
    change_text, crate = g["change_text"], g["crate"]
    ms = lambda t_: int(t_.replace(tzinfo=dt.timezone.utc).timestamp() * 1000)

    # ---- chart data
    day_json = []
    for i, d in enumerate(days):
        t0, t1 = T(d["from"]), T(d["to"])
        by = [d["by_project_cost_usd"].get(p["name"], 0) / (crate or 1) for p in projects] if not g["SYSV"] else [day_v[i]]
        day_json.append({"label": jdm(t0), "future": False, "v": day_v[i], "usd": d["cost_usd"],
                         "partial": bool(g["partial_last"]) and i == len(days) - 1, "by": by,
                         "pre": bool(g["RS_AT"]) and t1 <= g["RS_AT"]})
    t0 = T(days[-1]["to"]) if days else ws
    for k in range(7 - len(day_json)):
        day_json.append({"label": jdm(t0 + dt.timedelta(days=k)), "future": True, "v": 0, "usd": 0, "partial": False, "by": []})
    ticks = [{"ms": ms(ws + dt.timedelta(days=i)), "label": jdm(ws + dt.timedelta(days=i))} for i in range(8)]
    line = [[ms(ws), 0]]
    for i, d in enumerate(days):
        line.append([ms(min(T(d["to"]), gen)), cum[i]])
    if D.get("chart_line") and rate:
        # the meter as the records see it, back to zero where it was reset mid-window
        line = [[ms(T(tm)), v] for tm, v in D["chart_line"]]
    S_ = D.get("scenario") or {}
    real_ = {}
    if S_.get("mode") == "new" and D.get("chart_line_real") and rate:  # the «what if» view: the real meter stays visible, faint
        real_ = {"lineReal": [[ms(T(tm)), v] for tm, v in D["chart_line_real"]], "nowReal": (S_.get("real") or {}).get("now"),
                 "atResetReal": (S_.get("real") or {}).get("at_reset")}
    chart = {**real_, "rate": rate, "start": ms(ws), "end": ms(we), "now": ms(gen), "line": line, "nowEst": now_pct, "atReset": at_reset,
             "hit": ms(hit) if hit and ST in ("critical",) else None, "hitLabel": hm(hit) if hit else "", "ticks": ticks,
             "days": day_json, "hours": hours_v, "hoursUsd": hours_usd,
             "proj": ([{"name": p["name"], "c": pc[p["name"]]} for p in projects] if not g["SYSV"] else [{"name": "کل سیستم", "c": "bar"}]),
             "peak": peak3, "state": ST, "real": REAL(),
             "heat": [{"label": r["label"], "short": r["short"], "v": [None if v is None else round(v, 3) for v in r["v"]], "usd": r["usd"]}
                      for r in g["heat"]],
             "heatMax": max([v for r in g["heat"] for v in r["v"] if v] or [0]),
             "resetAt": ms(g["RS_AT"]) if g["RS_AT"] else None, "resetLabel": f"{jdm(g['RS_AT'])}، {hm(g['RS_AT'])}" if g["RS_AT"] else ""}
    # elapsed time against the meter (2026-10-10: the owner had the separate chart «مصرف در برابر گذشت زمان» merged into this one)
    fine = [[T(tm), v] for tm, v in (D.get("chart_fine") or [])] if rate else []
    if fine:
        chart["fine"] = [[ms(t), v] for t, v in fine]
    pace_note = meter_pace_html(fine, ws, we, gen, g["RS_AT"], now_pct, past)

    # ---- tiles: only what the window bar above does not say (2026-10-13, row 5 of the site plan: the official number, the
    # estimate, the forecast and the time left are all in the bar)
    def tile(label, value, sub, cls=""):
        return f'<div class="tile {cls}"><div class="tl">{label}</div><div class="tv">{value}</div><div class="ts">{sub}</div></div>'
    tiles = ""
    if ST not in ("past", "none"):
        if ST == "critical":
            gm = (we - hit).total_seconds() / 60
            tiles += tile("رسیدن به ۱۰۰٪", hm(hit), f"{jfull(hit)} | حدود {dur(gm)} پیش از بازنشانی", "crit")
        elif ST == "over":
            tiles += tile("رسیدن به ۱۰۰٪", "رسیده است", "برآورد اکنون بالاتر از سقف است", "crit")
        else:
            tiles += tile("رسیدن به ۱۰۰٪", "تا بازنشانی نمی‌رسد", "با آهنگ فعلی")
        tiles += tile("آهنگ مصرف", f"{fa(burn, 1)}٪ در روز", "میانگین ۲۴ ساعت گذشته" + (f" | حداکثر مجاز {fa(need, 1)}٪" if need and ST == "critical" else ""))
    tiles = f'<div class="tiles two">{tiles}</div>' if tiles else ""

    # ---- projects: one section «سهم پروژه‌ها» (2026-10-13, row 11 of the site plan), models with their toggle (row 16) and
    # the recent weeks in the time tab (row 19)
    RL = reset_lines(g)
    pnotes = (f'<p class="note">{esc(g["prevline"])}</p>' if g["prevline"] and not g["SYSV"] else "") + (f'<p class="note">{esc(g["ptot_txt"])}</p>' if projects and g["ptot_txt"] else "")
    if RL and projects:
        pnotes += f'<p class="note reset">{esc(RL["projects"])}</p>'
    pfull = {p["name"]: (p["prev_pct_points"] if rate and p.get("prev_pct_points") is not None else (p.get("prev_week_cost_usd") or 0) / (crate or 1))
             for p in projects + (D.get("idle_projects") or [])}
    ctx = {"cur": f"این {g['wk']}", "prev": f"{g['wk']}ٔ قبل", "pend": we, "TZ": TZ, "prev_full": pfull if g["has_prev"] else {}}
    psec = pshare_html(D, pc, bool(rate), ctx, pnotes)
    msec = models_section_html(D, models, projects, pc, crate, g["SYSV"], bool(rate), (" " + esc(RL["share"])) if RL else "")
    pmsec = CMP_CSS + compare_html(D, pc, bool(rate), ctx)
    wsec = weeks_html(D, pc, bool(rate), ctx)

    # ---- day and hour tables
    drows = ""
    for i, d in enumerate(days):
        t0 = T(d["from"])
        top_p = max(d["by_project_cost_usd"], key=d["by_project_cost_usd"].get) if d["by_project_cost_usd"] else "—"
        drows += (f'<tr><td>{fa(i + 1)} | {jfull(t0)}{" (تا اکنون)" if i == len(days) - 1 and g["partial_last"] else ""}</td>'
                  f'<td class="n">{P(day_v[i], 1) if rate else usd(d["cost_usd"])}</td><td class="n">{P(cum[i], 1) if rate else "—"}</td>'
                  f'<td class="n">{usd(d["cost_usd"])}</td><td><bdi class="lat">{esc(top_p)}</bdi></td></tr>')
    for k in range(len(days), 7):
        t0 = (T(days[-1]["to"]) if days else ws) + dt.timedelta(days=k - len(days))
        drows += f'<tr><td>{fa(k + 1)} | {jfull(t0)}</td><td colspan="4">هنوز نرسیده</td></tr>'
    hrows = "".join(f'<tr><td class="n">{hlab(i)}:۰۰</td><td class="n">{P(h / crate, 1) if rate else "—"}</td><td class="n">{usd(h)}</td></tr>' for i, h in enumerate(hours_usd))

    # ---- sessions
    srows = ""
    for i, s in enumerate(top):
        f0, l0 = T(s["first_activity"]), T(s["last_activity"])
        v = (P(s["est_pct_points"], 1), usd(s["cost_usd"])) if rate and s.get("est_pct_points") is not None else (usd(s["cost_usd"]), "")
        srows += f'''<div class="srow" data-tip="شناسهٔ کامل: {esc(s['session_id'])}">
 <div class="sk"><span class="rk">{fa(i + 1)}</span><span class="dot {pc.get(s["project"], "so")}"></span><div class="sx">{sess_who(D, s)}</div></div>
 <div class="sv" data-label="{esc(g["unit_col"])}"><b>{v[0]}</b><span>{v[1]}</span></div>
 <div class="sd" data-label="بازهٔ فعالیت">{jdm(f0)} {hm(f0)} ← {jdm(l0)} {hm(l0)}</div>
 <div class="sr" data-label="پاسخ‌ها">{fa(s["responses"])}</div>
 <div class="sa" data-label="سهم زیرعامل">{share(s["subagent_cost_share"])}</div>
 <code class="sid" dir="ltr">{esc(s["session_id"].split("-")[0])}</code></div>'''

    method = "".join(f"<li><b>{esc(k)}.</b> {esc(v)}</li>" for k, v in g["METHOD"])
    files = "".join(f'<tr><td><a class="lat" dir="ltr" href="{esc(quote(n))}">{esc(n)}</a></td><td>{esc(d)}</td></tr>' for n, d in g["FILES"])
    t = g["t"]
    unk = "، ".join([f"<span class='lat'>{esc(k)}</span> ({fa(v)} مورد، هزینهٔ صفر)" for k, v in g["unknown"].items()]
                   + [f"<span class='lat'>{esc(k)}</span> (قیمت موقت از <span class='lat'>{esc(b)}</span>)"
                      for k, b in ((D.get("prices") or {}).get("provisional") or {}).items()]) or "ندارد"
    techh = f'''<dl>
<dt>توکن‌ها (دقیق)</dt><dd>ورودی {fa(t["input"])} | خروجی {fa(t["output"])} | نوشتن در حافظهٔ نهان (۵ دقیقه) {fa(t["cache_write_5m"])} | نوشتن در حافظهٔ نهان (۱ ساعت) {fa(t["cache_write_1h"])} | خواندن از حافظهٔ نهان {fa(t["cache_read"])} | جمع {fa(t["total"])}</dd>
<dt>شمار</dt><dd>{fa(tot["responses"])} پاسخ API | {fa(tot["sessions"])} نشست | {fa(tot["projects"])} پروژه</dd>
<dt>پنجره</dt><dd><bdi class="lat">{esc(W["start"])}</bdi> تا <bdi class="lat">{esc(W["end"])}</bdi> ({esc(TZ)}) | منبع: <span class="lat">{esc(W.get("source", ""))}</span></dd>
<dt>تهیهٔ گزارش</dt><dd><bdi class="lat">{esc(D["generated_at"])}</bdi>{(' | عدد رسمی: <bdi class="lat">' + esc(O["fetched_at"]) + "</bdi>") if O else ""}</dd>'''
    if g["ledger"]:
        techh += f"\n<dt>دفترچهٔ ثبت</dt><dd>{esc(g['ledger'])}" + (f" | {esc(g['scan'])}" if g["scan"] else "") + "</dd>"
    if g["prices_src"]:
        techh += f"\n<dt>قیمت‌ها</dt><dd><span class=\"lat\">{esc(g['prices_src'])}</span></dd>"
    for k, v in g["extra_lines"]:
        techh += f"\n<dt>{esc(k)}</dt><dd><span class=\"lat\">{esc(v)}</span></dd>"
    techh += f"\n<dt>مدل ناشناخته</dt><dd>{unk}</dd>\n</dl>"

    head_sub = sub_line(D, gen)
    dayl = ((f"درصد از ظرفیت هفته در هر روز. " if HAS else f"{VAL()} (به دلار) در هر روز. ")
            + f"هر ستون از ساعت بازنشانی ({hm(ws)}) تا همان ساعت روز بعد است و به تفکیک پروژه رنگ شده.")
    hourl = (f"ردیف «جمع» در بالای نقشه مصرف کل {g['wk']} در هر ساعت از شبانه‌روز است ({TZ}، "
             + ("درصد از ظرفیت هفته" if HAS else f"{VAL()} به دلار") + ") و رنگش با مقیاس خودش سنجیده می‌شود.")

    page = TEMPLATE
    keep = {"days": g["has_proj"], "hours": g["has_proj"] and sum(hours_usd) > 0, "sessions": bool(top), "files": not D.get("served")}
    for sid, k in keep.items():
        page = re.sub(rf"@@IF_{sid}@@(.*?)@@/IF@@", (lambda m: m.group(1)) if k else (lambda m: ""), page, flags=re.S)
    # the two windows before this one, laid on its start, for the comparison lines (2026-10-24): the meter in % of the weekly
    # limit, and each day in the days chart's unit
    chart["cmp"] = []
    for E in D.get("earlier") or []:
        if not E or (E["unit"] == "pct") != bool(rate):
            continue
        st_, lim = dt.timedelta(hours=E["step_hours"]), E.get("limit")
        chart["cmp"].append({"k": E["k"], "label": f"{fa(E['k'], 0)} هفته قبل", "days": E["days"],
                             "limit": [[ms(ws), 0]] + [[ms(ws + st_ * (i + 1)), x] for i, x in enumerate(lim)] if lim and rate else None})
    cj = json.dumps(chart, ensure_ascii=False).replace("</", "<\\/")
    rep = {"@@DATA@@": cj, "@@HEADSUB@@": head_sub, "@@VLINE@@": verdict_line(g["vclass"], vline_text(g)), "@@TILES@@": tiles, "@@CALIB@@": esc(g["calib"]), "@@PACENOTE@@": pace_note,
           "@@PSHARE@@": psec, "@@MODELSEC@@": msec, "@@WEEKSEC@@": wsec, "@@DAYROWS@@": drows, "@@HOURROWS@@": hrows, "@@SESS@@": srows, "@@SESSNOTE@@": esc(g["sess_label"]),
           "@@METHOD@@": method, "@@FILES@@": files, "@@TECH@@": techh, "@@PEAKTXT@@": esc(g["peak_txt"]),
           "@@DAYLEDE@@": esc(dayl), "@@HOURLEDE@@": esc(hourl), "@@COLU@@": esc(g["unit_col"]), "@@VAL@@": esc(VAL()),
           "@@TITLE@@": esc(g["TITLE"]), "@@SESSHEAD@@": sess_head(D), "@@SITE@@": SITE_NAME, "@@SITEICON@@": SITE_ICON, "@@OLDBOX@@": oldbox_html(g["OLD"], crate),
           "@@RESETNOTE@@": f'<p class="note reset">{esc(g["reset_txt"])}</p>' if g["reset_txt"] else "",
           "@@COSTSEC@@": cost_section_html(g, past), "@@VALIDSEC@@": validity_html(g),
           "@@HEATLEDE@@": esc(heat_lede(g)), "@@HEATROWS@@": heat_table_html(g),
           "@@PROJMODELSEC@@": pmsec, "@@TOKENSEC@@": tokens_html(g["TB"], crate, pc, projects, models, g["SYSV"])}
    # the weekly page's days and heatmap are drawn by the script, which reads «تا اکنون» from <html data-lcz> (lcz_pair)
    cb = CMP_BAR_SLOT if any(D.get("earlier") or []) else ""
    rep["@@FCHEAD@@"] = sec_head("وضعیت و پیش‌بینی", cb if any(c["limit"] for c in chart["cmp"]) else "")
    rep["@@DAYHEAD@@"] = sec_head("مصرف روزانه", (LCZ_BAR if any(d["future"] for d in day_json) else "") + cb)
    rep["@@HOURHEAD@@"] = sec_head("مصرف در ساعت‌های شبانه‌روز", LCZ_BAR if any(all(v is None for v in r["v"]) for r in g["heat"]) else "")
    if RL:
        rep["@@DAYLEDE@@"] += " " + esc(RL["days"])
        rep["@@HOURLEDE@@"] += " " + esc(RL["hours"])
        rep["@@SESSNOTE@@"] += " " + esc(RL["sessions"])
    rep["@@WBAR@@"] = window_bar(ws, we, gen, "پنجره", "مانده تا بازنشانی", TZ, reset=g["RS_AT"], usage=week_usage(g, D),
                                 b_exact=dt.datetime.strptime(D["window"]["end"], "%Y-%m-%d %H:%M:%S"))
    rep["@@OLDBOX@@"] = problems_box_html(D, crate)
    rep["@@HIDDEN@@"] = usage_hint_html(D) + outside_html(D) + money_html(D) + capacity_html(D) + hidden_html(D)
    rep["@@XLINKS@@"] = xlinks_html(D, "report")
    rep["@@EFFCSS@@"] = EFF_CSS
    rep["@@COPYJS@@"] = COPY_JS
    for k, v in rep.items():
        page = page.replace(k, v)
    return page


# ---------------------------------------------------------------- HTML pieces shared by the weekly and the monthly page
def verdict_line(cls, text, keep=False):
    """The conclusion as one coloured line under the window bar (2026-10-13, row 6 of the site plan; a box with the same
    figures in words, under the forecast chart, until then). tabify keeps it above the tabs."""
    t = f"<!--keep-->{esc(text)}<!--/keep-->" if keep else esc(text)
    return f'<div class="verdict vline {esc(cls)}" role="status">{ICON}<p>{t}</p></div>'


def vline_text(g):
    """The verdict of a Claude-window page in one sentence: the conclusion and what is new beside the bar's figures."""
    ST, VT = g["ST"], g["VT"]
    note = " برآوردها تقریبی‌اند، چون عدد رسمی این پنجره هنوز نیامده است." if g.get("approx") else ""
    if ST in ("ok", "warning") and g["at_reset"] is not None:
        return f"{VT}؛ فاصلهٔ پیش‌بینی تا سقف {fa(100 - g['at_reset'], 1)} واحد درصد است.{note}"
    if ST in ("critical", "over") and note:
        return VT + "." + note
    if ST == "none":
        return f"{VT}: {g['VB']}"
    return VT + "."


def meter_pace_html(fine, ws, we, gen, rs_at, now_pct, past):
    """The sentence under the forecast chart on elapsed time (2026-10-10): the meter now against the share of the window gone
    by (after a free reset, of the stretch from the reset to the end, since the meter then starts again from 0), and the widest
    lead and lag so far. `fine`: [[moment, meter %]] on a fine grid."""
    if not fine:
        return ""
    base = rs_at if rs_at and ws < rs_at < we else ws
    span = (we - base).total_seconds()

    def tp(t):
        return max(0.0, min(100.0, (t - base).total_seconds() / span * 100))
    pts = [(t, v, v - tp(t)) for t, v in fine if t > base]
    if not pts:
        return ""
    upto = min(gen, we)
    u = now_pct if now_pct is not None else pts[-1][1]
    tn = tp(upto)
    gap = u - tn

    def gap_txt(x):
        return (f"{fa(abs(x), 1)} واحد جلوتر از زمان" if x >= 0.05 else f"{fa(abs(x), 1)} واحد عقب‌تر از زمان" if x <= -0.05 else "هم‌پای زمان")
    cls = "ahead" if gap >= 0.05 else "behind" if gap <= -0.05 else ""
    of = "از زمان پنجره" if base == ws else "از زمان پس از بازنشانی تا پایان پنجره"
    head = ((f"در پایان پنجره مصرف {P(u, 1)} از سقف بود" if past else f"مصرف اکنون {P(u, 1)} از سقف است و {P(tn, 1)} {of} گذشته است")
            + f'؛ مصرف <span class="pace-gap {cls}">{gap_txt(gap)}</span> {"بود" if past else "است"}.')
    hi = max(range(len(pts)), key=lambda i: pts[i][2])
    lo = min(range(len(pts)), key=lambda i: pts[i][2])
    more = []
    if pts[hi][2] >= 0.5 and hi < len(pts) - 1:  # the last point is the gap already given
        more.append(f"بیشترین جلو افتادن {fa(pts[hi][2], 1)} واحد بود، {jfull(pts[hi][0])} ساعت {hm(pts[hi][0])}.")
    if pts[lo][2] <= -0.5 and lo < len(pts) - 1:
        more.append(f"بیشترین عقب ماندن {fa(-pts[lo][2], 1)} واحد بود، {jfull(pts[lo][0])} ساعت {hm(pts[lo][0])}.")
    expl = ("خط آبی نازک گذشت زمان است: مصرفی که با آهنگ یکنواخت درست در لحظهٔ بازنشانی به سقف برسد. "
            "جایی که خط مصرف بالای آن است (سایهٔ سرخ) مصرف از زمان جلو زده و جایی که پایین آن است (سایهٔ سبز) عقب مانده است. «واحد» یعنی واحد درصد.")
    return f'<p class="lede pace-note">{head} {esc(" ".join(more))} {esc(expl)}</p>'


def oldbox_html(OLD, rate):
    if not OLD:
        return ""
    tot = sum(o.get("saving_pct_points") or 0 for o in OLD)
    head = (f"با مدل‌های تازه‌تر، همین کار حدود {fa(tot)} درصد از ظرفیت این {CW()} کمتر مصرف می‌کرد" if tot >= 1
            else "بخشی از کار با مدلی انجام شده که نسخهٔ تازه‌ترش موجود است")
    items = "".join(f"<li>{esc(old_text(o))}</li>" for o in OLD)
    return (f'<div class="callout" role="note"><p class="vl">مدل قدیمی</p><h2>{esc(head)}</h2><ul>{items}</ul>'
            f'<p class="note">{esc(OLD_NOTE)}</p></div>')


def cost_section_html(g, past):
    SB, lines = g["SB"], g["sub_lines"]
    out = f'<section id="cost"><h2>هزینهٔ واقعی</h2><p class="lede">{esc(lines[0])}</p>'
    if g["sub_ok"]:
        cap, used, per = SB["capacity_pct"], SB["used_pct"], SB["per_pct_usd"]

        def tile(label, value, sub):
            return f'<div class="tile"><div class="tl">{label}</div><div class="tv">{value}</div><div class="ts">{sub}</div></div>'
        wk = "پنجره" if past else "هفته"
        tl = tile(f"هزینهٔ واقعی این {wk}", usd2(SB["period_cost_usd"]), "سهم این بازه از اشتراک")
        tl += tile("مصرف‌شده", usd2(min(used, cap) * per if used <= cap else SB["period_cost_usd"]), f"{fa(used, 1)}٪ از ظرفیت {wk}")
        tl += tile("مصرف‌نشده", usd2(SB["unused_usd"] or 0), f"{fa(SB['unused_pct'] or 0, 1)}٪ از ظرفیت {wk}")
        if SB.get("value_multiple"):
            tl += tile("ارزش معادل API", usd(SB["api_value_usd"]), f"{fa(SB['value_multiple'])} برابر هزینهٔ واقعی")
        out += f'<div class="tiles">{tl}</div>'
    if len(lines) > 1:
        out += f'<p class="note">{esc(" ".join(lines[1:]))}</p>'
    return out + "</section>"


def validity_html(g):
    items = "".join(f"<li><b>{esc(k)}.</b> {esc(v)}</li>" for k, v in g["val_items"])
    rows = ""
    for b in g["bt"]:
        a0, b0 = T(b["from"]), T(b["to"])
        if "error_pts" in b:
            rows += (f'<tr><td>{jdm(a0)} {hm(a0)} ← {jdm(b0)} {hm(b0)}</td><td class="n">{P(b["start_percent"])}</td>'
                     f'<td class="n">{P(b["predicted"], 1)}</td><td class="n">{P(b["actual"])}</td><td class="n">{fa(b["error_pts"], 2)}</td></tr>')
        else:
            rows += (f'<tr><td>{jdm(a0)} {hm(a0)} ← {jdm(b0)} {hm(b0)}</td><td class="n">{P(b["start_percent"])}</td>'
                     f'<td colspan="3">{"بازنشانی میان دو اندازه؛ مقایسه نشد" if b.get("skipped") == "reset" else "ضریب نداشت"}</td></tr>')
    tbl = (f'<details><summary>جدول آزمون پسین</summary><div class="inner"><table><thead><tr><th>بازه</th><th>عدد رسمی آغاز</th>'
           f'<th>پیش‌بینی گزارش</th><th>عدد رسمی پایان</th><th>خطا (واحد درصد)</th></tr></thead><tbody>{rows}</tbody></table></div></details>') if rows else ""
    return (f'<section id="validity"><h2>اعتبار این گزارش</h2><p class="lede">این بخش می‌سنجد عددهای گزارش چقدر با محاسبهٔ خود Claude می‌خوانند.</p>'
            f'<ul class="method">{items}</ul>{tbl}</section>')


def _row(name_html, bar, value_html, tip=""):
    t = f' data-tip="{esc(tip)}"' if tip else ""
    return f'<div class="mrow"{t}>{name_html}<div class="mb">{bar}</div><span class="mv">{value_html}</span></div>'


def _val(cost, pts, share_):
    if pts is not None:
        return f"<b>{P(pts, 1)}</b> <small>{share(share_)} | {usd(cost)}</small>"
    return f"<b>{share(share_)}</b> <small>{usd(cost)}</small>"


def model_pts(m, rate):
    if m.get("pct_points") is not None:
        return m["pct_points"]
    return m["cost_usd"] / rate if rate else None


def models_by_project_html(models, projects, pc, rate, sysv):
    if not models:
        return "", ""
    mx = max(m["cost_usd"] for m in models) or 1
    rows = ""
    for m in models:
        split = m.get("projects_cost_usd") or {}
        if sysv or not split:
            segs = [("bar", m["cost_usd"], f"{m['model']}\n{usdv(m['cost_usd'])}")]
        else:
            segs = [(pc.get(n, "so"), c, f"{n} · {m['model']}\n{usdv(c)}" + (f"\n{P(c / rate, 1)}" if rate else "")) for n, c in split.items()]
        badge = ' <span class="badge">قدیمی</span>' if m.get("superseded_by") else ""
        if m.get("provisional_price_of"):  # a new model not yet in prices.json (2026-10-07)
            badge += f' <span class="badge" data-tip="{esc("قیمت این مدل هنوز در prices.json نیست و موقتاً با قیمت " + m["provisional_price_of"] + " حساب شده است")}">قیمت موقت</span>'
        name = f'<span class="mn"><bdi class="lat">{esc(m["model"])}</bdi>{badge}</span>'
        rows += _row(name, hbar(segs, m["cost_usd"] / mx * 100), _val(m["cost_usd"], model_pts(m, rate), m["cost_share"]),
                     f"{m['model']}\n{fa(m['responses'])} پاسخ")
    lg = "" if sysv else legend_html([(pc[p["name"]], f'<bdi class="lat">{esc(p["name"])}</bdi>') for p in projects if pc.get(p["name"]) != "so"]
                                     + ([("so", "سایر پروژه‌ها")] if any(pc.get(p["name"]) == "so" for p in projects) else []))
    note = (f"{fa(len(models))} مدل مصرف داشته‌اند. طول هر نوار مصرف آن مدل است"
            + ("" if sysv else " و رنگ‌ها سهم هر پروژه از آن را نشان می‌دهند") + ". برچسب «قدیمی» یعنی نسخهٔ تازه‌تری از همان مدل موجود است.")
    return lg + rows, esc(note)


def projects_by_model_html(projects, models, rate):
    """Each project split by model: the second view of «سهم مدل‌ها» since 2026-10-13 (a section of its own before)."""
    if not projects or not models:
        return ""
    old = {m["model"]: bool(m.get("superseded_by")) for m in models}
    mx = max(p["cost_usd"] for p in projects) or 1
    rows = ""
    for p in projects:
        segs = [(mcls(k, old.get(k)), v, f"{p['name']} · {k}\n{usdv(v)}" + (f"\n{P(v / rate, 1)}" if rate else ""))
                for k, v in (p.get("models_cost_usd") or {}).items()]
        name = f'<span class="mn"><bdi class="lat">{esc(p["name"])}</bdi></span>'
        rows += _row(name, hbar(segs, p["cost_usd"] / mx * 100), _val(p["cost_usd"], p.get("est_pct_points"), p["cost_share"]))
    lg = legend_html([(mcls(m["model"], old.get(m["model"])), f'<bdi class="lat">{esc(m["model"])}</bdi>') for m in models])
    lede = ("طول هر نوار مصرف آن پروژه است و رنگ‌ها سهم هر مدل از آن را نشان می‌دهند. رنگ هر مدل از خانوادهٔ آن می‌آید "
            "(Opus بنفش، Sonnet سبز، Fable صورتی، بقیه خاکستری) و نسخهٔ قدیمی‌تر همان خانواده هاشورخورده است.")
    return f'<p class="note">{esc(lede)}</p>{lg}{rows}'


def tokens_html(TB, rate, pc, projects, models, sysv):
    if not TB or not TB.get("by_type"):
        return ""
    lines = token_lines(TB, rate)
    trs = ""
    for r in TB["by_type"]:
        trs += (f'<tr><td>{TT_LABEL[r["type"]]}</td><td class="n">{tok(r["tokens"])}</td><td class="n">{share(r["token_share"])}</td>'
                f'<td class="n">{usd(r["cost_usd"])}</td><td class="n">{share(r["cost_share"])}</td>'
                f'<td class="n">{P(r["pct_points"], 1) if r.get("pct_points") is not None else "—"}</td></tr>')
    table = (f'<table class="tt"><thead><tr><th>نوع توکن</th><th>توکن خام</th><th>سهم از توکن‌ها</th><th>{VAL()}</th>'
             f'<th>سهم از مصرف وزن‌دار</th><th>از ظرفیت {CW()}</th></tr></thead><tbody>{trs}</tbody></table>')
    lg = legend_html([(c, n) for c, n, _ in TG])

    def block(title, items):
        if not items:
            return ""
        mx = max(sum(v["cost_usd"].values()) for _, v in items) or 1
        rows = ""
        for name, v in items:
            gs = tb_groups(v["cost_usd"])
            tot = sum(x for _, _, x in gs)
            segs = [(c, x, f"{name} · {n}\n{PR(x / tot) if tot else '۰٪'}\n{usdv(x)}") for c, n, x in gs]
            rd = v["tokens"].get("cache_read", 0)
            ttot = sum(v["tokens"].values())
            rows += _row(f'<span class="mn"><bdi class="lat">{esc(name)}</bdi></span>', hbar(segs, tot / mx * 100),
                         f"<b>{PR(gs[0][2] / tot) if tot else '—'}</b> <small>از خواندن | {PR(rd / ttot) if ttot else '—'} توکن‌ها</small>")
        return f"<h3>{title}</h3>{rows}"
    byp = [] if sysv else [x for x in (TB.get("by_project") or {}).items() if sum(x[1]["tokens"].values())]
    bym = [x for x in (TB.get("by_model") or {}).items() if sum(x[1]["tokens"].values())]
    return (f'<section id="tokens"><h2>توکن‌ها و حافظهٔ نهان</h2><p class="lede">{esc(" ".join(lines))}</p>'
            f'<div class="inner">{table}</div>{lg}{block("به تفکیک پروژه", byp)}{block("به تفکیک مدل", bym)}'
            f'<p class="note">ستون سمت چپ هر ردیف سهم خواندن از حافظهٔ نهان را در مصرف وزن‌دار آن ردیف نشان می‌دهد، و کنارش سهم همین نوع از توکن‌های خام. '
            f'تفاوت این دو عدد نشان می‌دهد چرا شمار توکن معیار خوبی برای مصرف نیست.</p></section>')


# ================================================================= Markdown pieces shared by the weekly and the monthly note
def heat_lede(g):
    pk = heat_peak(g["heat"])
    t = ("هر خانه یک ساعت از یک روز است و هرچه پررنگ‌تر باشد، مصرف آن ساعت بیشتر بوده است. "
         "خانه‌ای که رنگ ندارد بیرون از این پنجره است یا هنوز نرسیده است.")
    if pk:
        r, h, v = pk
        t += f" پرمصرف‌ترین ساعت {r['label']}، ساعت {hlab(h)} تا {hlab(h + 1)} بود: {P(v, 1) if g['rate'] else usd(v)}."
    return t


def heat_table_html(g):
    rows = ""
    for r in g["heat"]:
        cells = "".join(f"<td>{'' if v is None else (fa(v, 1) if v else '۰')}</td>" for v in r["v"])
        rows += f"<tr><th>{esc(r['label'])}</th>{cells}<td>{fa(r['total'], 1)}</td></tr>"
    return rows


def _tzlabel():
    off = int(dt.datetime.now().astimezone().utcoffset().total_seconds() // 60)
    if off in (210, 270):
        return "به وقت تهران"
    sign = "+" if off >= 0 else "−"
    return f"به وقت محلی این رایانه (UTC{sign}{('%02d' % (abs(off) // 60)).translate(FA)}:{('%02d' % (abs(off) % 60)).translate(FA)})"


def _mweeks_rows(D):
    lab = {"measured": "اندازهٔ رسمی همان هفته", "limit_hit": "لحظهٔ رسیدن به سقف در همان هفته", "borrowed": "از هفتهٔ دیگر (تقریبی)", None: "ندارد"}
    rows = []
    for w in D.get("weeks") or []:
        a, b = T(w["start"]), T(w["end"])
        oa, ob = T(w["overlap_from"]), T(w["overlap_to"])
        part = "" if (oa.date() == a.date() and ob.date() == b.date()) else f" (در این دوره: {jdm(oa)} تا {jdm(ob)})"
        rows.append((f"{jdm(a)} تا {jdm(b)}{part}", P(w["pct_points"], 1) if w.get("pct_points") is not None else "—", usd(w["cost_usd"]),
                     usd2(w["usd_per_pct"]) if w.get("usd_per_pct") else "—", lab.get(w.get("calibration"), "—"),
                     f"{fa(w['resets'])} بار (ظرفیت {fa(w.get('capacity_weeks') or 1 + w['resets'])} سقف)" if w.get("resets") else "—"))
    return rows


PTYPE = {"billing": ("پنجرهٔ ماهیانهٔ اشتراک", "گزارش ماهانهٔ مصرف Claude Code"),
         "day": ("روز", "گزارش روزانهٔ مصرف Claude Code"),
         "shamsi_week": ("هفتهٔ شمسی", "گزارش هفتهٔ شمسی مصرف Claude Code"),
         "shamsi_month": ("ماه شمسی", "گزارش ماه شمسی مصرف Claude Code"),
         "custom": ("بازهٔ زمانی دلخواه", "گزارش مصرف Claude Code در بازهٔ زمانی دلخواه")}


def jmonth_name(t):
    jy, jm, _ = g2j(t.year, t.month, t.day)
    return f"{JM[jm - 1]} {fa(jy, 0, False)}"


def _mmake(D):
    Pd, SB, tot = D["period"], D.get("subscription") or {}, D["totals"]
    ps, pe, gen = T(Pd["start"]), T(Pd["end"]), T(D["generated_at"])
    ptype = Pd.get("type", "billing")
    plabel, ptitle = PTYPE.get(ptype, PTYPE["custom"])
    SYSV = D.get("view") == "system"
    sysname = (D.get("system") or {}).get("name") or ""
    TITLE = span_name(D)
    TZ = _tzlabel()
    partial = Pd.get("partial")
    weeks_eq = D.get("equivalent_full_weeks")
    CP = D.get("capacity") or {}
    cap = CP.get("pct") or Pd["days_total"] / 7 * 100  # the period's capacity in % of one weekly limit, free resets included
    cw = CW()
    projects = sorted(D.get("projects") or [], key=lambda p: -p["cost_usd"])
    models = [m for m in (D.get("models") or []) if m["cost_usd"] > 0]
    pc = {}
    for i, p in enumerate(projects):
        ci = p.get("color_index")
        idx = ci if ci is not None else i
        pc[p["name"]] = f"s{idx + 1}" if idx < 4 else "so"
    last_day = pe - dt.timedelta(days=1)
    if ptype == "billing":
        span = f"دورهٔ اشتراک از {jfullyear(ps)}، {hm(ps)} تا {jfullyear(pe)}، {hm(pe)} ({TZ})"
    else:
        span = f"از {jfullyear(ps)} تا پایان {jfullyear(last_day)} ({TZ})"
    head_sub = sub_line(D, gen)
    pword = {"billing": "دوره", "day": "روز"}.get(ptype, "بازه")
    wbar = window_bar(ps, pe, gen, pword, f"مانده تا پایان {pword}",
                      TZ, day_end=ptype != "billing", usage=period_usage(D, plabel, cap))
    op = D.get("only_projects")  # the viewers' «پروژه» picker (2026-10-10): the verdict says whose usage it is
    one = bool(op) and len(op) == 1
    who = (f"پروژهٔ «{op[0]}»" if one and op[0] else "پروژهٔ انتخابی" if one else "پروژه‌های انتخابی") if op else None
    if weeks_eq is not None and tot.get("pct_points") is not None and who:
        VT = (f"در این {plabel} {who} تا اکنون {fa(tot['pct_points'], 1)} درصد از ظرفیت آن را مصرف {'کرده است' if one else 'کرده‌اند'}، "
              f"معادل {fa(weeks_eq, 2)} هفتهٔ پر" if partial else
              f"در این {plabel} {who} {fa(tot['pct_points'], 1)} درصد از ظرفیت آن را مصرف {'کرد' if one else 'کردند'}، معادل {fa(weeks_eq, 2)} هفتهٔ پر")
    elif weeks_eq is not None and tot.get("pct_points") is not None:
        VT = (f"در این {plabel} تا اکنون {fa(tot['pct_points'], 1)} درصد از ظرفیت آن مصرف شده است، معادل {fa(weeks_eq, 2)} هفتهٔ پر" if partial
              else f"در این {plabel} {fa(tot['pct_points'], 1)} درصد از ظرفیت آن مصرف شد، معادل {fa(weeks_eq, 2)} هفتهٔ پر")
    else:
        VT = f"{VAL()} مصرف {who + ' در' if who else ''} این {plabel} {usd(tot['cost_usd'])} است"
    if (CP.get("extra_pct") or 0) >= 0.5:
        vb = [f"ظرفیت کل این {cw} {fa(cap / 100, 2)} هفتهٔ پر است: {fa(CP['standard_weeks'], 2)} هفتهٔ استاندارد ({fa(Pd['days_total'])} روز ÷ ۷) "
              f"و {fa(CP['extra_pct'] / 100, 2)} هفتهٔ افزوده از بازنشانی رایگان سقف هفتگی."]
    else:
        vb = [f"ظرفیت کل این {cw} {fa(cap / 100, 2)} هفتهٔ پر است ({fa(Pd['days_total'])} روز)."]
    if partial:
        vb.append(f"بازه هنوز تمام نشده است و {fa(Pd['days_elapsed'], 1)} روز از آن گذشته است.")
    plans = SB.get("plans") or []
    plan_txt = "؛ ".join(f"طرح {p['name']}" + (f"، {usd(p['monthly_usd'])} در ماه" if p.get("monthly_usd") else "") for p in plans)
    if SB.get("period_cost_usd") is not None:  # (vb is no longer drawn since the verdict became one line, 2026-10-13)
        vb.append(f"هزینهٔ واقعی این بازه {usd2(SB['period_cost_usd'])} است ({plan_txt}). ارزش معادل API همین مصرف {usd(SB['api_value_usd'])} است، "
                  f"یعنی {fa(SB['value_multiple'] or 0)} برابر هزینهٔ واقعی.")
    if weeks_eq is None:
        vb.append("برای بخشی از هفته‌ها ضریب تبدیلی در دسترس نبود، پس درصد ظرفیت محاسبه نشد.")
    # the verdict as one line (2026-10-13, row 6 of the site plan): the usage so far and, while the span runs, how it stands
    # against the time gone by; capacity, days and cost are in the window bar
    vline = VT
    PCE = D.get("pace") or {}
    if partial and PCE.get("pct") and PCE.get("n", 0) >= 2 and T(PCE["end"]) > T(PCE["start"]):
        a_, u_ = T(PCE["start"]), T(PCE["end"])
        gap = PCE["pct"][-1] - (u_ - a_).total_seconds() / max((pe - a_).total_seconds(), 1) * 100
        vline += (f"؛ مصرف {fa(abs(gap), 1)} واحد {'جلوتر' if gap > 0 else 'عقب‌تر'} از گذشت زمان است" if abs(gap) >= 0.05
                  else "؛ مصرف هم‌پای گذشت زمان است")
    vline += ("." if weeks_eq is not None else ". این مصرف از اعتبار API پرداخت شده و سقف هفتگی ندارد، پس درصد ظرفیت ندارد." if is_api(D)
              else ". برای بخشی از هفته‌ها ضریب تبدیلی در دسترس نبود، پس درصد ظرفیت محاسبه نشد.")
    cost_txt = (f"سهم این {plabel} از اشتراک {usd2(SB['period_cost_usd'])} است ({plan_txt}). هر ۱ درصد از ظرفیت آن "
                f"{usd2(SB['per_pct_usd'] or 0)} هزینه دارد و ارزش معادل API همین مصرف {fa(SB['value_multiple'] or 0)} برابر هزینهٔ واقعی است."
                if SB.get("period_cost_usd") is not None else "")
    PP = D.get("previous_period")
    prev_txt = ""
    if PP:
        pa, pb = T(PP["start"]), T(PP["end"])
        pspan = f"{jdm(pa)} تا {jdm(pb - dt.timedelta(days=1))}" if ptype != "billing" else f"{jdm(pa)} تا {jdm(pb)}"
        if PP.get("pct_points") is not None and tot.get("pct_points") is not None:
            PC = PP.get("capacity") or {}
            pext = (f"، که با بازنشانی رایگان {fa(PC['weeks'], 2)} هفتهٔ پر بود" if (PC.get("extra_pct") or 0) >= 0.5 else "")
            prev_txt = f"در {plabel} قبل ({pspan}) {P(PP['pct_points'], 1)} از ظرفیت همان {cw}{pext} مصرف شده بود ({usd(PP['cost_usd'])})."
        else:
            prev_txt = f"{VAL()} {plabel} قبل ({pspan}) {usd(PP['cost_usd'])} بود."
    notes = []
    if Pd.get("anchor") == "calendar":
        notes.append("تاریخ آغاز اشتراک هنوز ثبت نشده است، پس ماه تقویمی میلادی به کار رفت.")
    elif Pd.get("anchor") == "subscription":
        notes.append("روز آغاز هر دوره از تاریخ ساخت اشتراک گرفته شده است. اگر تاریخ تمدید در صفحهٔ صورت‌حساب Claude روز دیگری است، "
                     "آن تاریخ را یک بار ثبت کنید تا دوره‌ها از همان روز آغاز شوند.")
    if any(w.get("calibration") == "borrowed" for w in D.get("weeks") or []):
        notes.append("برای هفته‌هایی که عدد رسمی ثبت نشده است (ثبت از ۱۳ مهر ۱۴۰۵ آغاز شد)، ضریب از نزدیک‌ترین اندازهٔ رسمی گرفته شده و درصد آن‌ها تقریبی است.")
    if SB.get("plan_assumed_before_first_seen") and not is_api(D):
        notes.append("طرح اشتراک برای بخشی از این بازه ثبت نشده بود و همان طرحی فرض شده که نخستین بار دیده شد.")
    lf = Pd.get("ledger_first")
    if lf and T(lf) > ps:
        notes.append(f"بایگانی از {jfullyear(T(lf))} داده دارد؛ روزهای پیش از آن در این گزارش خالی‌اند.")
    first_kind = {
        "billing": ("دورهٔ اشتراک", "هر ماه از روز و ساعت آغاز اشتراک تا همان روز و ساعت ماه بعد شمرده می‌شود، چون مبلغ اشتراک برای همین دوره پرداخت می‌شود."),
        "day": ("روز", f"از ساعت ۰۰:۰۰ تا پایان همان روز، {TZ}. ظرفیت یک روز یک‌هفتم سقف هفتگی است، پس روزی که بیش از میانگین هفته کار شده "
                       "بیش از ۱۰۰٪ ظرفیت خود را نشان می‌دهد."),
        "shamsi_week": ("هفتهٔ شمسی", f"از شنبه ساعت ۰۰:۰۰ تا پایان جمعه، {TZ}."),
        "shamsi_month": ("ماه شمسی", f"از روز اول ماه ساعت ۰۰:۰۰ تا پایان روز آخر همان ماه، {TZ}."),
        "custom": ("بازهٔ زمانی دلخواه", f"از ساعت ۰۰:۰۰ روز اول تا پایان روز آخر، {TZ}."),
    }[ptype if ptype in PTYPE else "custom"]
    METHOD = [
        first_kind,
        ("درصد از ظرفیت بازه", f"هر پاسخ با ضریب تبدیل هفتهٔ خودش به سقف هفتگی تبدیل می‌شود و سپس به درصد از ظرفیت این {cw}، پس ۱۰۰٪ یعنی همهٔ ظرفیت آن. "
                               "ظرفیت استاندارد شمار روزها تقسیم بر ۷ است، یعنی یک سقف هفتگی برای هر هفته. در هفته‌ای که بازنشانی رایگان سقف هفتگی به کار رفته، "
                               "یک سقف کامل به ظرفیت همان هفته افزوده می‌شود، و بازه به نسبت روزهایی که از آن هفته در بر دارد از این افزوده سهم می‌برد. "
                               "چون ظرفیت هر هفته به نسبت روزها تقسیم می‌شود، بازه‌ای که فقط بخشی از یک پنجرهٔ هفتگی را در بر دارد و مصرف آن پنجره در همان روزها متمرکز بوده، "
                               "می‌تواند بیش از ۱۰۰٪ ظرفیت خود را نشان دهد. "
                               "«سهم از مصرف» چیز دیگری است: سهم هر بخش از کل مصرف همین بازه، که جمعش ۱۰۰٪ است."),
        ("هزینهٔ واقعی", ("مبلغ ماهانهٔ طرح به نسبت روزهایی که هر طرح فعال بوده است میان دوره تقسیم می‌شود. " if ptype == "billing" else
                          "سهم هر روز از اشتراک برابر مبلغ ماهانه × ۱۲ ÷ ۳۶۵ است و سهم بازه جمع روزهای آن است. ")
                         + "هر ۱ درصد از ظرفیت یک‌صدم هزینهٔ بازه است؛ اگر بیش از ظرفیت مصرف شده باشد، هزینه به نسبت مصرف تقسیم می‌شود."
                         + (" هر مبلغ دلاری این صفحه همین هزینهٔ واقعی است: درصدی که از ظرفیت برده ضرب‌در هزینهٔ هر ۱ درصد." if REAL() else "")),
        ("ارزش معادل API", "قیمت همین توکن‌ها اگر از API خریده می‌شد. "
                           + ("این مصرف با کلید API انجام شده، پس همین دلار مبلغی است که از اعتبار API کم شده است." if is_api(D) else
                              "پرداخت واقعی نیست و فقط وزن نسبی مصرف را می‌سنجد" + ("، تا روشن شود هر پاسخ چند درصد از سقف را برده است." if REAL() else "."))),
        ("سیستم‌ها", f"این گزارش ثبت‌های سیستم‌های {'، '.join(D['central']['systems'])} را دارد که خلاصهٔ مصرف خود را به مرکز می‌فرستند.")
        if (D.get("central") or {}).get("systems") else ("دستگاه‌های دیگر", "این گزارش فقط ثبت‌های همین سیستم را دارد."),
    ]
    return locals()


def _days_html(D, g, unit_pct):
    """Stacked day columns, oldest on the left; above 62 days the columns become 7-day blocks."""
    days = D.get("days") or []
    pc = g["pc"]
    if len(days) > 62:
        blocks = []
        for i in range(0, len(days), 7):
            ch = days[i:i + 7]
            by = collections.Counter()
            for d in ch:
                by.update(d["by_project_cost_usd"])
            blocks.append({"date": ch[0]["date"], "to": ch[-1]["date"], "future": all(d["future"] for d in ch),
                           "cost_usd": sum(d["cost_usd"] for d in ch),
                           "pct_points": sum(d["pct_points"] or 0 for d in ch) if unit_pct else None, "by_project_cost_usd": dict(by)})
        days, step, kind = blocks, 2, "هر ستون ۷ روز است"
    else:
        step, kind = None, "هر ستون یک روز تقویمی است"

    # the two days, weeks or months before, day by day from their start, as a dashed (1) or dotted (2) mark on each column
    # (2026-10-24); not on 7-day blocks
    early = {str(E["k"]): E["days"] for E in D.get("earlier") or [] if E and step is None and (E["unit"] == "pct") == bool(unit_pct)}
    have = set(early)

    def chart(days):
        st = step or (1 if len(days) <= 10 else 5)
        vals = [(d["pct_points"] if unit_pct and d.get("pct_points") is not None else d["cost_usd"]) for d in days]
        pv = {k: [x[i] if i < len(x) else None for i in range(len(days))] for k, x in early.items()}
        big, sty = cmp_scale(have, lambda es: max([v for v, d in zip(vals, days) if not d["future"]]
                                                  + [x or 0 for k in es if k in pv for x in pv[k]] + [0.0001]))
        # the day still running is drawn lighter, so it is not read against whole days (2026-10-13, row 21 of the site plan)
        part = max([i for i, d in enumerate(days) if not d["future"]], default=-1) if g["partial"] and st != 2 else -1
        fv = (lambda x: P(x, 1)) if unit_pct else usdv
        cols = ""
        for i, d in enumerate(days):
            t0 = T(d["date"] + " 00:00")
            lab = jdm(t0) if "to" not in d else f"{jdm(t0)} تا {jdm(T(d['to'] + ' 00:00'))}"
            show = jdm(t0) if i % st == 0 else ""
            marks = "".join(f'<b class="dm e{k}" style="bottom:{pv[k][i] / big * 100:.2f}%"></b>' for k in sorted(pv) if pv[k][i] is not None)

            def more(es, i=i):
                return "".join(f"\n{fa(int(k), 0)} {CW()} قبل: {fv(pv[k][i])}" for k in es.replace("0", "") if k in pv and pv[k][i] is not None)
            if d["future"]:
                tips = cmp_tips(have, lambda es: f"{lab}\nهنوز نرسیده" + more(es))
                cols += f'<div class="dcol fut" {tips}><div class="dst">{marks}</div><span class="dl">{show}</span></div>'
                continue
            v = vals[i]
            ratio = (v / d["cost_usd"]) if d["cost_usd"] else 0
            segs = ([(pc.get(n, "so"), c) for n, c in sorted(d["by_project_cost_usd"].items(), key=lambda kv: -kv[1])] if not g["SYSV"] else [("bar", d["cost_usd"])])
            inner = "".join(f'<i class="{c}" style="height:{c_ * ratio / big * 100:.2f}%"></i>' for c, c_ in segs if c_ > 0)
            tip = f"{lab}" + (" (تا اکنون)" if i == part else "") + "\n" + (f"{P(v, 1)} از ظرفیت {CW()}\n{usdv(d['cost_usd'])}" if unit_pct else f"{usdv(v)}")
            cols += (f'<div class="dcol{" part" if i == part else ""}" {cmp_tips(have, lambda es: tip + more(es))}><div class="dst">{inner}{marks}</div>'
                     f'<span class="dl">{show}</span></div>')
        return f'<div class="dchart" style="{sty}">{cols}</div>'
    # «تا اکنون»: the days that have come, but at least a quarter of the span, so one or two columns do not fill the width
    k = sum(1 for d in days if not d["future"])
    lz = 0 < k < len(days)
    body = lcz_pair(chart(days), chart(days[:max(k, math.ceil(len(days) / 4))])) if lz else chart(days)
    tools = (LCZ_BAR if lz else "") + (CMP_BAR_SLOT if have else "")
    return (f'<section id="days">{sec_head("مصرف روزانه", tools)}<p class="lede">{f"درصد از ظرفیت {CW()}" if unit_pct else VAL()}؛ {kind} '
            f'(از نیمه‌شب تا نیمه‌شب، {g["TZ"]})' + ("، به تفکیک پروژه." if not g["SYSV"] else ".") + f'</p>{body}</section>')


def _hours_html(D, g, unit_pct):
    hv = D.get("hours_values") if unit_pct else D.get("hours_cost_usd")
    if not hv or sum(hv) <= 0:
        return ""
    U = (lambda v: P(v, 1)) if unit_pct else usd
    tot_ = sum(hv)
    peak = sorted(range(24), key=lambda i: -hv[i])[:3]
    mx = max(hv)
    peak_txt = "، ".join(hlab(i) for i in sorted(peak))
    # no column chart since 2026-10-13 (row 20 of the site plan): its columns were the sums of the heatmap's, now its top row
    lede = (f"ردیف «جمع» در بالای نقشه، جمع همهٔ روزهای بازه در هر ساعت است ({g['TZ']}، {'درصد از ظرفیت ' + CW() if unit_pct else VAL()}) "
            f"و رنگش با مقیاس خودش سنجیده می‌شود. بیشترین مصرف در ساعت‌های {peak_txt} بوده است ({PR(sum(hv[i] for i in peak) / tot_)} از کل).")
    usd_h = D.get("hours_cost_usd") or []
    htable = ("<details><summary>جدول ساعت‌ها</summary><div class=\"inner\"><table><thead><tr><th>ساعت</th>"
              + f"<th>{'از ظرفیت ' + CW() if unit_pct else VAL()}</th>" + (f"<th>{VAL()}</th>" if unit_pct and usd_h else "") + "</tr></thead><tbody>"
              + "".join(f'<tr><td class="n">{hlab(i)}:۰۰</td><td class="n">{U(v)}</td>' + (f'<td class="n">{usd(usd_h[i])}</td>' if unit_pct and usd_h else "") + "</tr>"
                        for i, v in enumerate(hv)) + "</tbody></table></div></details>")
    # heatmap: one row per day, or per weekday above 62 days
    rows = D.get("day_hour_values") or []
    long_ = len(rows) > 62
    if long_:
        agg = {k: [0.0] * 24 for k in range(7)}
        for r in rows:
            wd = (T(r["date"] + " 00:00").weekday() + 2) % 7  # Saturday first
            for h, v in enumerate(r["hours"]):
                agg[wd][h] += v
        names = ["شنبه", "یکشنبه", "دوشنبه", "سه‌شنبه", "چهارشنبه", "پنج‌شنبه", "جمعه"]
        hrows = [(names[k], names[k], agg[k]) for k in range(7)]
    else:
        hrows = [(jfull(T(r["date"] + " 00:00")), jdm(T(r["date"] + " 00:00")), r["hours"]) for r in rows]
    hm_ = max([v for _, _, hs in hrows for v in hs] + [0])
    unit_h = unit_pct and D.get("day_hour_unit") == "pct_points"
    UH = (lambda v: P(v, 2 if v < 1 else 1)) if unit_h else usd
    cells = '<span></span>' + "".join(f'<span class="hh">{hlab(i) if i % 3 == 0 else ""}</span>' for i in range(24))
    cells += '<span class="hl tot"><b class="lw">جمع</b><b class="ln">جمع</b></span>'
    for h, v in enumerate(hv):
        cells += f'<i class="hc h{heat_level(v, mx)}" data-tip="{esc(f"جمع، ساعت {hlab(h)} تا {hlab(h + 1)}{chr(10)}" + (U(v) if v > 0 else "بی‌مصرف"))}"></i>'
    cells += '<span class="hsp"></span>'
    best = None
    for lab, short_, hs in hrows:
        cells += f'<span class="hl"><b class="lw">{esc(lab)}</b><b class="ln">{esc(short_)}</b></span>'
        for h, v in enumerate(hs):
            lv = heat_level(v, hm_)
            if best is None or v > best[2]:
                best = (lab, h, v)
            tip = f"{lab}، ساعت {hlab(h)} تا {hlab(h + 1)}\n" + (UH(v) if v > 0 else "بی‌مصرف")
            cells += f'<i class="hc h{lv}" data-tip="{esc(tip)}"></i>'
    heat_lede_ = ("هر خانه یک ساعت از یک روز است و هرچه پررنگ‌تر باشد، مصرف آن ساعت بیشتر بوده است."
                  if not long_ else "بازه بلندتر از ۶۲ روز است، پس هر ردیف یک روز هفته است و هر خانه جمع همان ساعت در همهٔ آن روزهاست.")
    if best and best[2] > 0:
        heat_lede_ += f" پرمصرف‌ترین خانه {best[0]}، ساعت {hlab(best[1])} تا {hlab(best[1] + 1)} بود: {UH(best[2])}."
    legend = ('<div class="legend hlg"><span>بی‌مصرف</span><i class="h0"></i><span class="gap">کم</span><i class="h1"></i><i class="h2"></i>'
              '<i class="h3"></i><i class="h4"></i><i class="h5"></i><span>زیاد</span></div>')
    return (f'<section id="hours"><h2>مصرف در ساعت‌های شبانه‌روز</h2><p class="lede">{esc(lede)}</p><p class="lede">{esc(heat_lede_)}</p>'
            f'<div class="hgrid">{cells}</div>{legend}{htable}</section>')


def sess_who(D, s):
    """The first cell of a top session: its title over its project; on the central report, where titles never arrive, the
    project as the report names it over its system (2026-10-13, row 22 of the site plan)."""
    g = s.get("group")
    if D.get("central") and g:
        sy = s["project"]
        g = g[len(sy) + 3:] if g.startswith(sy + " · ") else g
        return f'<bdi class="st" dir="auto"><!--keep-->{esc(g)}<!--/keep--></bdi><bdi class="lat sp">{esc(sy)}</bdi>'
    return f'<bdi class="st" dir="auto">{esc(s.get("title") or "بدون عنوان")}</bdi><bdi class="lat sp">{esc(s["project"])}</bdi>'


def sess_head(D):
    """The heading of that cell: «پروژه و سیستم» on the central report (the second word is swapped there), else «عنوان و پروژه»."""
    return "<!--keep-->پروژه و <!--/keep-->پروژه" if D.get("central") and any(s.get("group") for s in D.get("top_sessions") or []) else "عنوان و پروژه"


def _table_more(head, rows, n=5, cls="et"):
    """A table of its first `n` rows, the rest behind «نمایش همه» (2026-10-13, row 25 of the site plan: ten rows of hex ids
    in a row were not read). VT_JS opens it."""
    if len(rows) <= n + 1:  # one row is not worth a button
        return _table(head, rows, cls)
    rows = rows[:n] + [r.replace("<tr", '<tr class="xr"', 1) for r in rows[n:]]
    return (f'<div class="tmore">{_table(head, rows, cls)}'
            f'<button type="button" class="tmb" aria-expanded="false" data-all="نمایش همه ({fa(len(rows))})" data-few="نمایش {fa(n)} ردیف نخست">'
            f'نمایش همه ({fa(len(rows))})</button></div>')


def _sessions_html(D, g, unit_pct):
    top = D.get("top_sessions") or []
    if not top or g["SYSV"]:
        return ""
    rows = ""
    for i, s in enumerate(top):
        f0, l0 = T(s["first_activity"]), T(s["last_activity"])
        v = (P(s["est_pct_points"], 1), usd(s["cost_usd"])) if unit_pct and s.get("est_pct_points") is not None else (usd(s["cost_usd"]), "")
        rows += f'''<div class="srow" data-tip="شناسهٔ کامل: {esc(s['session_id'])}">
 <div class="sk"><span class="rk">{fa(i + 1)}</span><span class="dot {g["pc"].get(s["project"], "so")}"></span><div class="sx">{sess_who(D, s)}</div></div>
 <div class="sv" data-label="از ظرفیت {CW()}"><b>{v[0]}</b><span>{v[1]}</span></div>
 <div class="sd" data-label="بازهٔ فعالیت">{jdm(f0)} {hm(f0)} ← {jdm(l0)} {hm(l0)}</div>
 <div class="sr" data-label="پاسخ‌ها">{fa(s["responses"])}</div>
 <div class="sa" data-label="سهم زیرعامل">{share(s["subagent_cost_share"])}</div>
 <code class="sid" dir="ltr">{esc(s["session_id"].split("-")[0])}</code></div>'''
    return (f'<section id="sessions"><h2>پرمصرف‌ترین نشست‌ها</h2><p class="lede">ده نشستی که در این بازه بیشترین مصرف را داشتند؛ فقط مصرف درون بازه شمرده شده است.</p>'
            f'<div class="shead"><span>{sess_head(D)}</span><span>از ظرفیت {CW()}</span><span>بازهٔ فعالیت</span><span>پاسخ‌ها</span><span>زیرعامل</span><span>شناسه</span></div>{rows}</section>')


def _cur_window_html(D):
    """The current Claude window on a period page, one line under the verdict line (2026-10-13; in the summary tiles before)."""
    cw = D.get("current_window")
    if not cw or is_api(D):  # usage paid from API credit has no weekly limit
        return ""
    t = f"پنجرهٔ هفتگی جاری Claude (تا {jfull(T(cw['end']))}، {hm(T(cw['end']))}): برآورد اکنون {P(cw['now_pct'], 1) if cw.get('now_pct') is not None else '—'}"
    if cw.get("at_reset_pct") is not None:
        t += f"، پیش‌بینی در بازنشانی {P(cw['at_reset_pct'], 1)}"
    if cw.get("hits_100_at"):
        h = T(cw["hits_100_at"])
        t += f"؛ با آهنگ فعلی حدود {jfull(h)}، {hm(h)} به سقف می‌رسد"
    if cw.get("approx"):
        t += ("؛ عدد رسمی این پنجره هنوز نیامده و برآوردها تقریبی‌اند: برای عدد دقیق، Claude Code را "
              + ("روی یکی از سیستم‌های متصل به مرکز" if D.get("central") else "روی همین رایانه")
              + " باز کنید یا در آن دستور \u2066/usage\u2069 را بزنید")
    lk =f' <a href="{esc(cw["href"])}">گزارش کامل پنجرهٔ جاری</a>' if cw.get("href") else ""
    return f'<p class="note cw">{esc(t)}.{lk}</p>'


# ================================================================= comparing the projects (2026-10-07)
# On the central report a project is a system, and the owner called «سهم سیستم‌ها» the most important part of the report: these
# sections put the projects side by side (this period against the same stretch of the previous one, the last eight weeks, the
# cumulative course, how each one works, and the hours each one works at). Colour follows the project (`pc`, by first appearance
# in the ledger), never its rank.
CMP_CSS = """<style>
.cmp-lg{margin:2px 0 10px}
.dot.hd{background:repeating-linear-gradient(45deg,var(--ink2) 0 2px,transparent 2px 4px);box-shadow:inset 0 0 0 1.5px var(--ink2)}
.cprow{display:grid;grid-template-columns:minmax(6em,11em) minmax(0,1fr) 10.5em;gap:4px 14px;align-items:center;padding:8px 0;border-top:1px solid var(--grid)}
.cprow .cpn{display:flex;align-items:center;min-width:0;font-weight:600}.cprow .cpn bdi{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.cpb{display:flex;flex-direction:column;gap:3px;min-width:0}.cpb .track{height:9px;flex:none}
.cpv{line-height:1.35;font-variant-numeric:tabular-nums}.cpv b{font-size:1rem}.cpv span{display:block;font-size:.76rem;color:var(--muted)}
.cprow.idle .cpn{color:var(--ink2);font-weight:400}
@media (max-width:560px){.cprow{grid-template-columns:minmax(0,1fr) auto}.cprow .cpb{grid-column:1/-1;grid-row:2}}
.lc{position:relative;direction:ltr;height:500px;margin:10px 0 4px;padding:22px 104px 30px 44px}
.lc .pl{position:relative;width:100%;height:100%}
.lc .gl{position:absolute;left:0;right:0;border-top:1px solid var(--grid)}.lc .gl.z{border-top-color:var(--axis)}
.lc .yl{position:absolute;right:100%;margin-right:6px;font-size:.7rem;color:var(--muted);transform:translateY(50%);white-space:nowrap}
.lc .xt{position:absolute;top:100%;height:4px;border-left:1px solid var(--axis)}
.lc .xl{position:absolute;top:100%;margin-top:7px;font-size:.7rem;color:var(--muted);transform:translateX(-50%);white-space:nowrap}
.lc svg{position:absolute;left:0;top:0;width:100%;height:100%;overflow:visible}
.lc svg path{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round;vector-effect:non-scaling-stroke}
.lc svg path.s1{stroke:var(--s1)}.lc svg path.s2{stroke:var(--s2)}.lc svg path.s3{stroke:var(--s3)}.lc svg path.s4{stroke:var(--s4)}.lc svg path.so{stroke:var(--so)}
.lc svg path.s5{stroke:var(--s5)}.lc svg path.s6{stroke:var(--s6)}.lc svg path.s7{stroke:var(--s7)}.lc svg path.s8{stroke:var(--s8)}.lc svg path.s9{stroke:var(--s9)}.lc svg path.s10{stroke:var(--s10)}
.s5{background:var(--s5)}.s6{background:var(--s6)}.s7{background:var(--s7)}.s8{background:var(--s8)}.s9{background:var(--s9)}.s10{background:var(--s10)}
.lc .ep{position:absolute;width:9px;height:9px;border-radius:50%;transform:translate(-50%,50%);box-shadow:0 0 0 2px var(--surface);pointer-events:none}
.lc .el{position:absolute;margin-left:10px;transform:translateY(50%);font-size:.76rem;line-height:1.2;white-space:nowrap;pointer-events:none}
.lc .el span{color:var(--muted)}.lc .el bdi{font-weight:600}
details.ppk{position:relative}details.ppk summary{list-style:none;cursor:pointer;font-size:.82rem;line-height:1.5;padding:3px 13px;border-radius:999px;border:1px solid var(--tb-line);background:var(--surface);color:var(--tb-ink);white-space:nowrap}
details.ppk summary::-webkit-details-marker{display:none}details.ppk summary:hover{background:var(--tb-hover)}details.ppk[open] summary{border-color:var(--tb-on)}
details.ppk summary b{font-weight:600}
.ppm{position:absolute;right:0;top:calc(100% + 4px);z-index:8;width:min(21em,86vw);max-height:min(62vh,460px);overflow:auto;padding:8px;background:var(--surface);border:1px solid var(--tb-line);border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.18)}
.ppm .ppb{display:flex;flex-wrap:wrap;gap:5px;margin:0 0 6px;padding-bottom:7px;border-bottom:1px solid var(--grid)}
.ppm .ppb button{font:inherit;font-size:.78rem;padding:2px 11px;border-radius:999px;border:1px solid var(--tb-line);background:var(--surface);color:var(--tb-ink);cursor:pointer}
.ppm .ppb button:hover{background:var(--tb-hover)}
.ppm label{display:flex;align-items:center;gap:7px;padding:4px 4px;border-radius:6px;font-size:.84rem;cursor:pointer}.ppm label:hover{background:var(--tb-hover)}
.ppm label .dot{margin:0}.ppm label bdi{flex:1;min-width:0;text-align:right;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.ppm label small{color:var(--muted);font-size:.74rem;white-space:nowrap}.ppm label.ppo{margin-top:4px;border-top:1px solid var(--grid);border-radius:0;padding-top:7px;color:var(--ink2)}
.lc .now{position:absolute;top:0;bottom:0;border-left:1.5px dashed var(--axis);pointer-events:none}
.lc .now span{position:absolute;top:-19px;right:4px;font-size:.7rem;color:var(--muted);white-space:nowrap}.lc .now.r span{right:auto;left:4px}
.lc .hz{position:absolute;top:0;bottom:0;z-index:2}.lc .hz:hover{background:rgba(128,128,128,.12)}
@media (max-width:560px){.lc{height:440px;padding-right:84px;padding-left:36px}.lc .xl.alt{display:none}.lc .el{font-size:.7rem}}
.wkc{position:relative;display:flex;direction:ltr;gap:10px;height:210px;margin:30px 0 46px;border-bottom:1px solid var(--axis)}
.wkc .wc{flex:1;min-width:0;height:100%;position:relative}
.wkc .ws{position:absolute;bottom:0;left:50%;transform:translateX(-50%);width:min(100%,58px);display:flex;flex-direction:column-reverse;gap:2px}
.wkc .ws i{display:block;width:100%;min-height:1px}.wkc .ws i:last-child{border-radius:4px 4px 0 0}
.wkc .wt{position:absolute;left:0;right:0;text-align:center;font-size:.76rem;font-weight:600;white-space:nowrap;margin-bottom:4px;font-variant-numeric:tabular-nums}
.wkc .wl{position:absolute;top:100%;left:50%;transform:translateX(-50%);margin-top:6px;font-size:.7rem;color:var(--muted);white-space:nowrap;text-align:center;line-height:1.4}
.wkc .wc.part .ws{outline:1.5px dashed var(--axis);outline-offset:2px}
.wkc .wc.inr .wl{color:var(--ink);font-weight:600}
.wkc .lim{position:absolute;left:0;right:0;border-top:1.5px dashed var(--ink2);pointer-events:none;z-index:1}
.wkc .lim span{position:absolute;right:0;bottom:2px;font-size:.7rem;color:var(--ink2);background:var(--surface);padding:0 4px}
@media (max-width:560px){.wkc{gap:4px}.wkc .wt{font-size:.64rem}.wkc .wl{font-size:.62rem}}
table.cst td{white-space:nowrap}table.cst th{white-space:normal;min-width:4.5em}table.cst td.nm{font-weight:600}
.ib{display:inline-block;vertical-align:middle;width:52px;height:8px;background:var(--grid);border-radius:3px;margin-inline-start:6px;overflow:hidden}
.ib i{display:block;height:100%}
table.pst td{vertical-align:top;line-height:1.45}table.pst td small{display:block;color:var(--muted);font-size:.74rem;font-weight:400;white-space:nowrap}
table.pst td.nm{font-weight:600;white-space:nowrap}table.pst td.nm .pm{display:block;font-weight:400;font-size:.74rem;color:var(--muted)}
table.pst tr.idle td{color:var(--ink2)}table.pst td.pbc{min-width:120px;width:24%;vertical-align:middle}
table.pst .cpb .track{height:8px}td.chg{white-space:nowrap}
@media (max-width:560px){table.pst .pbc{display:none}}
.wlost{font-size:.76rem;color:var(--ink2);margin-top:3px}
.phm{display:grid;grid-template-columns:minmax(4.5em,9em) repeat(24,minmax(0,1fr));gap:2px;direction:ltr;align-items:center;margin:8px 0 6px}
.phm .hn{display:flex;align-items:center;justify-content:flex-end;direction:rtl;font-size:.78rem;white-space:nowrap;overflow:hidden;padding-left:6px;min-width:0}
.phm .hn .dot{margin-inline-end:6px}
.phm .hh{font-size:.66rem;color:var(--muted);text-align:center}
.phm .hc{display:block;height:22px;border-radius:2px}
.phm .h0{background:var(--h0)}.phm .h1{background:var(--h1)}.phm .h2{background:var(--h2)}.phm .h3{background:var(--h3)}.phm .h4{background:var(--h4)}.phm .h5{background:var(--h5)}
@media (max-width:560px){.phm .hh.alt{visibility:hidden}.phm .hc{height:18px}}
.shrow{display:grid;grid-template-columns:minmax(7em,11em) minmax(0,1fr) 4.6em;gap:4px 12px;align-items:start;padding:6px 0}
.shrow .shw{position:relative;min-width:0}
.shrow .sht{font-weight:700;font-size:.86rem;padding-top:5px;font-variant-numeric:tabular-nums;white-space:nowrap}
.shlim{position:absolute;top:-4px;height:38px;border-inline-start:1.5px dashed var(--ink2);z-index:1;pointer-events:none}
.shrow .shl{font-size:.82rem;color:var(--ink2);padding-top:5px}
.shfocus{margin:0 0 14px}.shfocus .shb .sbar{height:44px}.shfocus .shb .slab{font-size:.9rem;margin-top:5px}
.shdet{display:flex;flex-wrap:wrap;gap:2px 22px;margin:4px 0 0;font-size:.86rem;color:var(--ink2);line-height:1.9}.shdet .nm{white-space:nowrap}@media (max-width:560px){.shdet .nm{white-space:normal}}.shdet b{color:var(--ink)}.shdet .dot{margin-inline-end:5px}
.shrow.wk{padding:4px 0}.shrow.wk .sht{font-weight:600}.shrow.wk.inr .shl,.shrow.wk.inr .sht{color:var(--ink);font-weight:700}
.shb{min-width:0}
tr.fgh th{padding-top:14px;font-size:.95rem;color:var(--ink);text-align:start}
.shb .sbar{display:flex;gap:2px;height:30px}
.shb .sbar i{display:block;height:100%;min-width:3px}
.shb .sbar i:first-child{border-radius:0 6px 6px 0}.shb .sbar i:last-child{border-radius:6px 0 0 6px}.shb .sbar i:only-child{border-radius:6px}
.shb .slab{display:flex;gap:2px;margin-top:3px;font-size:.8rem;line-height:1.35;font-variant-numeric:tabular-nums}
.shb .slab span{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;text-align:center}
.sall{margin-top:3px;font-size:.8rem;line-height:1.5;font-variant-numeric:tabular-nums}.sall>span{white-space:nowrap}
.shb.sm .sbar{height:14px}.shb.sm .sbar i:first-child{border-radius:0 3px 3px 0}.shb.sm .sbar i:last-child{border-radius:3px 0 0 3px}.shb.sm .sbar i:only-child{border-radius:3px}
.shb.sm .slab{font-size:.7rem;margin-top:1px;color:var(--ink2)}
@media (max-width:560px){.shrow{grid-template-columns:minmax(0,1fr) auto}.shrow .shl{padding-top:0;grid-column:1/-1}.shrow .sht{padding-top:0}table.cst .usdc{display:none}}
.mtr{display:grid;grid-template-columns:minmax(7em,10em) minmax(0,1fr);gap:4px 12px;align-items:end;padding:16px 0 8px;border-top:1px solid var(--grid)}
.mtl{display:flex;flex-direction:column;gap:2px;font-size:.86rem;font-weight:600;padding-bottom:2px;min-width:0}
.mtl span.nm{display:flex;align-items:center;min-width:0}.mtl bdi{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mtl .mtt{font-weight:400;font-size:.76rem;color:var(--muted);font-variant-numeric:tabular-nums}
.mtg{display:flex;direction:ltr;align-items:flex-end;gap:3px;height:150px;border-bottom:1px solid var(--grid);min-width:0}
.mtk{flex:1 1 0;min-width:0;height:100%;display:flex;align-items:flex-end;border-radius:3px 3px 0 0}
.mtk:hover{background:var(--grid)}.mtk.d0{margin-left:4px}
.mtk.fut{background:repeating-linear-gradient(45deg,var(--grid) 0 1px,transparent 1px 6px);opacity:.55}
.mtb{width:100%;display:flex;flex-direction:column-reverse;gap:1px;border-radius:3px 3px 0 0;overflow:hidden}
.mtb i{display:block;width:100%;min-height:0}
.mtn{grid-column:2;font-size:.8rem;color:var(--ink2);line-height:1.6}
.mtx{display:flex;direction:ltr;gap:2px;grid-column:2;min-width:0}
.mtx span{flex:1 1 0;padding-top:2px;min-width:0;text-align:center;font-size:.66rem;color:var(--muted);white-space:nowrap;overflow:visible;font-variant-numeric:tabular-nums}
.mtx span.alt{visibility:hidden}
@media (max-width:560px){.mtr{grid-template-columns:minmax(0,1fr)}.mtl{flex-direction:row;flex-wrap:wrap;gap:2px 10px;align-items:baseline}.mtn,.mtx{grid-column:1}
 .mtg{height:120px;gap:2px}.mtx span.alt2{visibility:hidden}}
</style>"""

FAMILY = {"fable": ("m1", "Fable"), "sonnet": ("m2", "Sonnet"), "opus": ("m3", "Opus"), "haiku": ("mo", "سایر"), "other": ("mo", "سایر")}


def _nice(m):
    raw = m / 4
    if not raw > 0:
        return 1
    p = 10 ** math.floor(math.log10(raw))
    for c in (1, 2, 5, 10):
        if c * p >= raw * 0.999:
            return c * p
    return 10 * p


def _slot(name, pc, D):
    if name in pc:
        return pc[name]
    ci = (D.get("project_colors") or {}).get(name)
    return f"s{ci + 1}" if ci is not None and ci < 4 else "so"


def _vtoggle(views, label="به تفکیک"):
    """Panes of one section shown one at a time, with buttons above them (2026-10-13, rows 16 and 19 of the site plan);
    VT_JS switches them. `views` = [(key, label html, pane html)]; one view is drawn without buttons."""
    views = [v for v in views if v[2]]
    if not views:
        return ""
    if len(views) == 1:
        return views[0][2]
    btns = ""
    for i, (k, lab, _) in enumerate(views):
        on = ' class="on" aria-pressed="true"' if i == 0 else ' aria-pressed="false"'
        btns += f'<button type="button" data-v="{k}"{on}>{lab}</button>'
    panes = "".join(f'<div class="vp" data-v="{k}"{"" if i == 0 else " hidden"}>{h}</div>' for i, (k, _, h) in enumerate(views))
    return f'<div class="vt" role="group"><span>{esc(label)}</span>{btns}</div><div class="vps">{panes}</div>'


def _fund_slots(D):
    """The colours of the central report's projects (the funds groups): the four with the most usage in this period, then on
    the whole tab, wear s1 … s4 and the rest one grey «سایر», so a project has one colour in the projects tab and in the
    weeks of the time tab."""
    F = D.get("funds") or {}
    G = F.get("groups") or []
    if not G:
        return None
    pct = F.get("unit") == "pct"
    pval = lambda g: (g.get("prev_pct_points") if pct else g.get("prev_cost_usd")) or 0
    seen = collections.defaultdict(float)
    for g in G:
        seen[g["key"]] += g["cost_usd"] + (g.get("prev_cost_usd") or 0)
    for w in D.get("trend_weeks") or F.get("weeks") or []:
        for k, x in (w.get("by_group") or {}).items():
            seen[k] += x.get("cost_usd") or 0
    curc = {g["key"]: g["cost_usd"] for g in G if g["cost_usd"] > 0 or pval(g)}
    top = sorted(seen, key=lambda k: (-curc.get(k, 0), -seen[k]))[:4]
    slots = collections.defaultdict(lambda: "so", {k: f"s{i + 1}" for i, k in enumerate(top) if seen[k] > 0})
    return {"top": top, "slots": slots, "names": {g["key"]: g["name"] for g in G}, "seen": seen}


def pshare_html(D, pc, pct, ctx, notes=""):
    """«سهم پروژه‌ها» (2026-10-13, row 11 of the site plan): the three sections that said each project's share — «سهم هر
    پروژه از کل مصرف», the projects' rows and «… در برابر … قبل» — in one: this period's bar, the totals, the largest rise
    and fall in the lede, and one table with each project's % of the capacity, share, the previous period up to the same
    point, the change, the pair of bars (this period solid, the previous one hatched), responses and sessions. `ctx` as for
    compare_html; `notes` go under the table. Not in the system view."""
    if D.get("view") == "system":
        return ""
    projects = D.get("projects") or []
    have = {p["name"] for p in projects}
    idle = [p for p in D.get("idle_projects") or [] if p["name"] not in have]
    if not projects and not idle:
        return f'<section id="projects"><h2>سهم پروژه‌ها</h2><p class="empty">در این بازه هیچ پروژه‌ای مصرف ثبت نکرده است.</p>{notes}</section>'
    C = D.get("compare") or {}
    pend = ctx["pend"]
    a = T(C["start"]) if C.get("start") else None
    upto = T(C["end"]) if C.get("end") else pend
    running = upto < pend
    cur_l, prev_l = ctx["cur"], ctx["prev"]
    cur_lt = cur_l + (" (تا اکنون)" if running else "")
    pctc = pct and all(p.get("est_pct_points") is not None for p in projects)
    full = ctx.get("prev_full") or {}
    sp = (C.get("same_point") or {}).get("projects") or {}
    if sp:  # the previous period up to the same elapsed time, as the engine measured it
        cu = pctc and all(v.get("pct") is not None for v in sp.values())
        prev = {n: (v.get("pct") if cu else v.get("usd")) or 0 for n, v in sp.items()}
        prev_h = f"{prev_l} تا همین نقطه" if running else prev_l
    else:  # else the whole of it, in the page's unit
        cu = pctc
        prev = dict(full) if (pctc or not pct) else {}
        prev_h = prev_l + (" (کامل)" if running else "")
    has_prev = sum(v or 0 for v in prev.values()) > 0

    def F(v):
        if abs(v) < 0.005:
            return "۰٪" if cu else "۰ دلار"
        return P(v, 1) if cu else usd(v)
    FP = (lambda v: P(v, 1)) if pct else usd
    rows = [(p, (p.get("est_pct_points") if cu else p.get("cost_usd")) or 0, False) for p in projects] + [(p, 0, True) for p in idle]
    mx = max([c for _, c, _ in rows] + [prev.get(p["name"]) or 0 for p, _, _ in rows] + [0]) or 1

    tc = sum(p.get("cost_usd") or 0 for p in projects)
    order = sorted([p for p in projects if (p.get("cost_usd") or 0) > 0], key=lambda p: -p["cost_usd"])
    lines = []
    if order:
        parts = [f'<bdi class="lat">{esc(p["name"])}</bdi> {share(p["cost_usd"] / tc)}' for p in order[:6]]
        if len(order) > 6:
            parts.append(f"{fa(len(order) - 6)} پروژهٔ دیگر روی هم {share(sum(p['cost_usd'] for p in order[6:]) / tc)}")
        lines.append(f"از کل مصرف {esc(cur_lt)}، " + (parts[0] if len(parts) == 1 else "، ".join(parts[:-1]) + " و " + parts[-1]) + " بوده است.")
    if has_prev:
        ct, pt = sum(c for _, c, _ in rows), sum(prev.get(p["name"]) or 0 for p, _, _ in rows)
        lines.append(f"جمع پروژه‌ها از {F(pt)} در {esc(prev_h)} به {F(ct)} در {esc(cur_lt)} رسیده است.")
        moves = sorted(((c - (prev.get(p["name"]) or 0), p["name"]) for p, c, _ in rows), reverse=True)
        if len(rows) > 1:
            if moves[0][0] > 0.05:
                lines.append(f'بیشترین افزایش: <bdi class="lat">{esc(moves[0][1])}</bdi> ({F(moves[0][0])}).')
            if moves[-1][0] < -0.05:
                lines.append(f'بیشترین کاهش: <bdi class="lat">{esc(moves[-1][1])}</bdi> ({F(-moves[-1][0])}).')
        if running and sp and a:
            lines.append(f"چون {esc(cur_l)} هنوز تمام نشده است، با همان {dur_dhm((upto - a).total_seconds() / 60)} نخست {esc(prev_l)} مقایسه شده است، نه با کل آن.")
        if pctc and not cu:
            lines.append(f"برای بخشی از بازهٔ قبل ضریب تبدیل در دسترس نبود، پس این مقایسه به {VAL()} است.")
    lines.append("سهم‌ها از هزینه حساب شده‌اند." if REAL() else "سهم‌ها از ارزش معادل API حساب شده‌اند.")

    bar = ""
    if tc > 0:
        ci = _fold({p["name"]: p.get("cost_usd") or 0 for p in projects}, pc, D)
        tot_v = sum(p["est_pct_points"] for p in projects) if pctc else tc
        bar = (f'<div class="shfocus"><div class="shrow"><div class="shl">{esc(cur_lt)}</div><div class="shw">{_sbar(ci, False, 1.0)}</div>'
               f'<div class="sht">{P(tot_v, 1) if pctc else usd(tot_v)}</div></div></div>')
    trs = ""
    for p, c, idle_ in rows:
        n, k = p["name"], _slot(p["name"], pc, D)
        s_ = prev.get(n) or 0
        rc = p.get("real_cost_usd")
        if idle_:
            capc = f'<b>{"۰٪" if pctc else "۰ دلار"}</b>'
            shc = "۰٪"
        else:
            if pctc:
                dol = (f"{usd2(rc)} هزینهٔ واقعی" + ("" if REAL() else f" · {usd(p['cost_usd'])} ارزش API")) if rc is not None else usdv(p.get("cost_usd") or 0)
                capc = f'<b>{P(p["est_pct_points"], 1)}</b><small>{dol}</small>'
            else:
                capc = f'<b>{usd(p.get("cost_usd") or 0)}</b>' + (f"<small>{usd2(rc)} هزینهٔ واقعی</small>" if rc is not None and not REAL() else "")
            shc = share(p.get("cost_share") or 0) + (f'<small>{share(p["token_share"])} از توکن‌ها</small>' if p.get("token_share") is not None else "")
        fv = full.get(n)
        tip = [n] + ([f"در این بازه مصرفی ندارد"] if idle_ else [f"{fa(p.get('responses') or 0)} پاسخ", f"{fa(p.get('sessions') or 0)} نشست"]
                     + ([f"{tok(p['tokens']['total'])} توکن"] if (p.get("tokens") or {}).get("total") is not None else [])
                     + ([f"سهم زیرعامل {share(p['subagent_cost_share'])}"] if p.get("subagent_cost_share") is not None else []))
        cells = f'<td class="n">{capc}</td><td class="n">{shc}</td>'
        if has_prev:
            d = c - s_
            chg = "—" if abs(d) < 0.005 else ("▲ " if d > 0 else "▼ ") + F(abs(d))
            cells += (f'<td class="n">{F(s_)}' + (f'<small>کل: {FP(fv)}</small>' if sp and running and fv is not None else "") + "</td>"
                      f'<td class="n chg">{chg}</td>'
                      f'<td class="pbc"><div class="cpb"><div class="track"><i class="fill {k}" style="width:{max(c / mx * 100, 0.6 if c else 0):.2f}%"></i></div>'
                      f'<div class="track"><i class="hatch {k}" style="width:{max(s_ / mx * 100, 0.6 if s_ else 0):.2f}%"></i></div></div></td>')
            tip.append(f"{prev_h}: {F(s_)}")
        cells += f'<td class="n">{"—" if idle_ else fa(p.get("responses") or 0)}</td><td class="n">{"—" if idle_ else fa(p.get("sessions") or 0)}</td>'
        trs += (f'<tr{" class=idle" if idle_ else ""} data-tip="{esc(chr(10).join(tip))}"><td class="nm"><span class="dot {k}"></span><bdi class="lat">{esc(n)}</bdi>'
                + ('<span class="pm">مصرفی ندارد</span>' if idle_ else "") + f"</td>{cells}</tr>")
    head = (f'<tr><th>پروژه</th><th>{"از ظرفیت " + CW() if pctc else VAL()}</th><th>سهم از مصرف</th>'
            + (f'<th>{esc(prev_h)}</th><th>تغییر</th><th class="pbc">{esc(cur_l)} و {esc(prev_l)}</th>' if has_prev else "")
            + "<th>پاسخ‌ها</th><th>نشست‌ها</th></tr>")
    lg = (f'<div class="legend cmp-lg"><span><span class="dot bar"></span>{esc(cur_l)}</span><span><span class="dot hd"></span>{esc(prev_h)}</span></div>'
          if has_prev else "")
    return (f'<section id="projects"><h2>سهم پروژه‌ها</h2><p class="lede">{" ".join(lines)}</p>{bar}'
            f'<div class="inner"><table class="pst"><thead>{head}</thead><tbody>{trs}</tbody></table></div>{lg}{notes}</section>')


def weeks_html(D, pc, pct, ctx, table=""):
    """«هفته‌های اخیر» (2026-10-13, rows 12, 15, 17 and 19 of the site plan), in the time tab: one bar per recent Claude
    window (trend_weeks), its length that window's % of its capacity on one scale with a dashed 100 % line, split by
    project, by the central report's projects or by model at a button's choice, with a line under the bar for what staying
    on an old model took from it. It replaces the weeks' bars of the projects tab, «پروژه‌ها در … پنجرهٔ هفتگی اخیر» and
    «هزینهٔ ماندن روی مدل قدیمی در هفته‌های اخیر»; on a period page `table` (the old «هفته‌های این بازه») goes under it."""
    W = D.get("trend_weeks") or []
    sysv = D.get("view") == "system"
    window = D.get("kind") not in ("period", "monthly")
    if len(W) < 2:
        return f'<section id="weeks"><h2>هفته‌های این بازه</h2>{table}</section>' if table else ""
    pend = ctx["pend"]
    a = T(D["compare"]["start"]) if (D.get("compare") or {}).get("start") else None
    wpct = pct and all(w.get("pct_points") is not None for w in W)
    tots = [(w["pct_points"] if wpct else w["cost_usd"]) or 0 for w in W]
    ymax = max(tots + ([100] if wpct else [])) or 1
    lim = f'<b class="shlim" style="inset-inline-start:{100 / ymax * 100:.2f}%"></b>' if wpct else ""
    lpct = wpct and all(w.get("lost_pct_points") is not None for w in W)
    lfmt = (lambda v: fa(v, 1) + " واحد درصد") if lpct else usd
    lost = [((w.get("lost_pct_points") if lpct else w.get("lost_usd")) or 0) for w in W]
    lmin = 0.05 if lpct else 0.01
    old = {m["model"]: bool(m.get("superseded_by")) for m in D.get("models") or []}
    mt = collections.Counter()
    for w in W:
        for k, x in (w.get("by_model") or {}).items():
            mt[k] += x.get("cost_usd") or 0
    morder = [k for k, _ in mt.most_common()]
    FS = _fund_slots(D) if D.get("central") and not sysv else None

    def by_project(w):
        return _fold({n: x.get("cost_usd") or 0 for n, x in (w.get("by_project") or {}).items()}, pc, D)

    def by_model(w):
        bm = w.get("by_model") or {}
        return [(mcls(m, old.get(m, False)), m, bm[m].get("cost_usd") or 0) for m in morder if m in bm]

    def by_group(w):
        bg = w.get("by_group") or {}
        its, rest = [], 0.0
        for k in [k for k in FS["top"] if k in bg] + [k for k in bg if k not in FS["top"]]:
            v = bg[k].get("cost_usd") or 0
            if FS["slots"][k] == "so":
                rest += v
            else:
                its.append((FS["slots"][k], FS["names"].get(k, k), v))
        return its + ([("so", "سایر", rest)] if rest > 0 else [])

    def pane(items_of, latin=True, keep=False):
        rows, seen = "", []
        for w, t, lv in reversed(list(zip(W, tots, lost))):  # the newest window on top
            wa, wb = T(w["start"]), T(w["end"])
            its = items_of(w)
            for k_, n_, v_ in its:
                n_ = "سایر" if k_ == "so" else n_  # the folded projects are one legend item, however many they are in a week
                if v_ > 0 and (k_, n_) not in seen:
                    seen.append((k_, n_))
            lab = (f"{jdm(wa)} تا {jdm(wb - dt.timedelta(minutes=1))}" + (" (تا اکنون)" if w.get("partial") else "")
                   + (" · بازنشانی" if w.get("resets") else ""))
            inr = a is not None and wa < pend and wb > a
            bar = _sbar(its, False, t / ymax, latin) or '<span class="pm">بی‌مصرف</span>'
            tt = ("≈" if wpct and w.get("calibration") == "borrowed" else "") + (P(t, 0) if wpct else usd(t))
            ln = ""
            if lv >= lmin:
                lb = {} if sysv else (w.get("lost_by_project") or {})
                det = ("، ".join(f'<bdi class="lat">{esc(n)}</bdi> {lfmt((x.get("pct_points") if lpct else x.get("cost_usd")) or 0)}' for n, x in list(lb.items())[:3]))
                ln = f'<div class="wlost">ماندن روی مدل قدیمی: {lfmt(lv)}' + (f" ({det})" if len(lb) > 1 else "") + "</div>"
            rows += (f'<div class="shrow wk{" inr" if inr else ""}"><div class="shl">{esc(lab)}</div><div class="shw">{lim}{bar}{ln}</div>'
                     f'<div class="sht">{tt}</div></div>')
        bd = (lambda n: f'<bdi class="lat">{esc(n)}</bdi>') if latin else (lambda n: f"<bdi>{esc(n)}</bdi>")
        h = legend_html([(k_, bd(n_)) for k_, n_ in seen]) + rows
        return f"<!--keep-->{h}<!--/keep-->" if keep else h

    views = []
    if not sysv:
        views.append(("p", "پروژه", pane(by_project)))
    if FS and any(w.get("by_group") for w in W):
        views.append(("g", "<!--keep-->پروژه<!--/keep-->", pane(by_group, False, True)))  # a project here, a system above
    if morder:
        views.append(("m", "مدل", pane(by_model)))
    if not views:
        views.append(("t", "کل", pane(lambda w: [("bar", "کل", w.get("cost_usd") or 0)])))
    done = [t for w, t in zip(W, tots) if not w.get("partial")]
    lede = ("هر نوار یک پنجرهٔ هفتگی Claude است، تازه‌ترین در بالا. "
            + ("طول نوار مصرف کل آن هفته از ظرفیت همان هفته است و عدد کنارش همان را می‌گوید؛ خط‌چین عمودی ۱۰۰٪ ظرفیت است. " if wpct
               else f"طول نوار {VAL()} کل آن هفته است و عدد کنارش همان را می‌گوید. ")
            + "رنگ‌ها و درصدهای زیر نوار سهم هر بخش از مصرف همان هفته‌اند، به تفکیکی که دکمه‌های بالا برمی‌گزینند."
            + ("" if window else " هفته‌هایی که با همین بازه هم‌پوشانی دارند، برچسب پررنگ دارند.")
            + (f" میانگین {fa(len(done))} پنجرهٔ کامل {P(sum(done) / len(done), 0) if wpct else usd(sum(done) / len(done))} است." if done else "")
            + (" «بازنشانی» کنار تاریخ یعنی در آن هفته یک بازنشانی رایگان سقف هفتگی به کار رفته است؛ ظرفیت آن هفته یک سقف بیشتر است و مصرف پیش و پس از بازنشانی هر دو از همین ظرفیت شمرده شده است." if any(w.get("resets") for w in W) else "")
            + (f" خط زیر نوار می‌گوید ماندن روی مدل قدیمی چقدر از آن هفته گرفت: پاسخ‌هایی که پس از آمدن مدل تازه‌تر همان خانواده هنوز با مدل قدیمی داده شدند، منهای هزینهٔ همان پاسخ‌ها روی مدل تازه، هر هفته با ضریب تبدیل خودش؛ جمع {fa(len(W))} پنجره {lfmt(sum(lost))} است."
               if any(lv >= lmin for lv in lost) else ""))
    return f'<section id="weeks"><h2>هفته‌های اخیر</h2><p class="lede">{esc(lede)}</p>{_vtoggle(views)}{table}</section>'


def _lost_line(D, pct):
    """One line in the models tab for what staying on an old model took in the recent weeks, with a link to the weeks of
    the time tab (2026-10-13, row 17 of the site plan; a chart of its own before)."""
    W = D.get("trend_weeks") or []
    if len(W) < 2:
        return ""
    lpct = pct and all(w.get("lost_pct_points") is not None for w in W)
    t = sum(((w.get("lost_pct_points") if lpct else w.get("lost_usd")) or 0) for w in W)
    if t < (0.05 if lpct else 0.01):
        return ""
    v = f"{fa(t, 1)} واحد درصد از ظرفیت آن هفته‌ها" if lpct else f"{usd(t)} {VAL()}"
    return (f'<p class="note">در {fa(len(W))} پنجرهٔ هفتگی اخیر، ماندن روی مدل قدیمی پس از آمدن مدل تازه‌تر همان خانواده روی هم {v} گرفت. '
            f'<a class="tlink" href="#tab-time">هر هفته در زبانهٔ «{esc(TAB_TITLE["time"])}» ←</a></p>')


def models_section_html(D, models, projects, pc, rate, sysv, pct, note_extra=""):
    """«سهم مدل‌ها» (2026-10-13, row 16 of the site plan): each model split by project, or at a button each project split by
    model (the section «مدل‌های هر پروژه» before), and the old-model line."""
    if not models:
        return ""
    mrows, mnote = models_by_project_html(models, projects, pc, rate, sysv)
    # the buttons say what a bar is (2026-10-24: «به تفکیک: مدل | پروژه» did not say it, and the owner asked for the second
    # view, each project split by model, not seeing that it was there)
    views = [("m", "هر مدل", mrows)]
    if not sysv:
        views.append(("p", "هر پروژه", projects_by_model_html(projects, models, rate)))
    return (f'<section id="models"><h2>سهم مدل‌ها</h2><p class="lede">{mnote}{note_extra}</p>{_vtoggle(views, "یک نوار برای")}'
            f'{_lost_line(D, pct)}</section>')


def compare_html(D, pc, pct, ctx):
    """The comparison sections of the projects tab. `pct`: the page shows % of the weekly limit (else API-equivalent dollars).
    ctx: cur / prev (how this period and the one before are called), pend (the period's end), TZ, rate (window page: $ per 1 %),
    prev_full ({project: the whole previous period in the page's unit}). Returns '' in the system view or without data."""
    C = D.get("compare")
    if D.get("view") == "system" or not C or not C.get("style"):
        return ""
    a, upto, pend = T(C["start"]), T(C["end"]), ctx["pend"]
    pctc = pct and C.get("has_pct")

    def F(v):
        return P(v, 1) if pctc else usd(v)

    out = []  # CMP_CSS is the page's own (2026-10-13), since «سهم پروژه‌ها» and the weeks use it outside these sections
    out.append(_share_html(D, pc, pct, ctx, a, upto, pend))
    out.append(_cum_html(D, C, pc, pctc, F, a, upto, pend))
    out.append(_style_html(D, C, pc, pctc, F))
    out.append(_phours_html(D, C, pc, pctc, F, ctx["TZ"]))
    out.append(_mtime_html(D, C, pc, pctc, F))
    out.append(_funds_html(D, ctx))
    return "".join(out)


FCUM_LINES = 10  # projects with a line of their own in «مسیر مصرف پروژه‌ها» on the central report (s1 … s10)


def _funds_html(D, ctx):
    """The tab «پروژه‌ها» of the central report (2026-10-08; until then «منابع مالی», split by funding source): each project's
    share of the period and its % of the weekly limit, under the name given on the page /projects or its alias, and the recent
    Claude windows split by project. Every viewer sees it, each over the systems their page shows. The data is `funds`, the
    engine's funds_block with one group per project. The server swaps «پروژه» for «سیستم» on its pages; here a project is a
    project, so the text is kept as written."""
    F = D.get("funds")
    if not F or not F.get("groups") or D.get("view") == "system":
        return ""
    G = F["groups"]
    pct = F.get("unit") == "pct"
    fmt = (lambda v: P(v or 0, 1)) if pct else (lambda v: usd(v or 0))
    val = lambda g: (g.get("pct_points") if pct else g.get("cost_usd")) or 0
    pval = lambda g: (g.get("prev_pct_points") if pct else g.get("prev_cost_usd")) or 0
    G = sorted([g for g in G if g["cost_usd"] > 0 or pval(g)], key=lambda g: (-g["cost_usd"], -pval(g), g["name"]))
    if not G:
        return ""
    # colours for four projects, so one project wears one colour in every bar and line of this tab and in the weeks of the
    # time tab; the rest are one grey «سایر» (_fund_slots: the four with the most usage in this period first, 2026-10-10)
    FS = _fund_slots(D)
    seen, top, slots = FS["seen"], FS["top"], FS["slots"]
    names_of = {g["key"]: g["name"] for g in G}
    nm = lambda g: f"<bdi>{esc(g['name'])}</bdi>"
    cur_l, prev_l = ctx["cur"], ctx["prev"]
    running = T(D["compare"]["end"]) < ctx["pend"] if D.get("compare") else False
    cur_lt = cur_l + (" (تا اکنون)" if running else "")
    now = [g for g in G if g["cost_usd"] > 0]

    def listing(gs):
        parts = [f"{nm(g)} {share(g['share'])}" + (f" ({fmt(val(g))} از ظرفیت {CW()})" if pct else "") for g in gs[:5]]
        if len(gs) > 5:
            parts.append(f"{fa(len(gs) - 5)} پروژهٔ دیگر روی هم {share(sum(g['share'] for g in gs[5:]))}")
        return parts[0] if len(parts) == 1 else "، ".join(parts[:-1]) + " و " + parts[-1]
    lines = [f"از مصرف {esc(cur_lt)}، " + listing(now) + " بوده است." if now else f"در {esc(cur_lt)} مصرفی نبوده است."]
    has_prev = any(pval(g) for g in G)
    H = D.get("hidden") or {}
    if H.get("cost_usd"):
        lines.append("مصرف پروژه‌های کنارگذاشته در هیچ سهمی شمرده نشده است.")
    lines.append(("سهم‌ها از هزینه حساب شده‌اند" if REAL() else "سهم‌ها از ارزش معادل API حساب شده‌اند") + f"، و درصدها از ظرفیت {CW()}، هر پاسخ با ضریب تبدیل هفتهٔ خود همان پاسخ.")

    def items(key):
        its, rest = [], 0.0
        for g in sorted(G, key=lambda g: top.index(g["key"]) if g["key"] in top else 9):
            v = g.get(key) or 0
            if v <= 0:
                continue
            if slots[g["key"]] == "so":
                rest += v
            else:
                its.append((slots[g["key"]], g["name"], v))
        return its + ([("so", "سایر", rest)] if rest > 0 else [])
    # this period's bar alone (2026-10-13, row 15 of the site plan): the previous period is a column of the table
    tnow = sum(val(g) for g in G)
    bars = (f'<div class="shrow"><div class="shl">{esc(cur_lt)}</div><div class="shw">{_sbar(items("cost_usd"), False, 1.0, False)}</div>'
            f'<div class="sht">{fmt(tnow)}</div></div>') if tnow > 0 else ""
    lg = legend_html([(slots[k], f"<bdi>{esc(names_of.get(k, k))}</bdi>") for k in top if slots[k] != "so"]
                     + ([("so", "سایر")] if len(seen) > len(top) else []))
    # the system and the project in columns of their own, the dollars beside the % and the whole table as a CSV file
    # (2026-10-22, the owner's request): an alias «SY · پروژهٔ n» loses its «SY · » when SY is the system column already;
    # each cell's data-c is what the file gets, plain numbers a spreadsheet can add up (VT_JS writes the file)
    trs = ""
    chg = has_prev and not running  # a running period against the whole previous one would show a fall that is only time
    for g in G:
        ss = list(g.get("by_system") or {})
        sy = "، ".join(f'<bdi class="lat">{esc(n)}</bdi>' for n in ss) or "—"
        pn = g["name"][len(ss[0]) + 3:] if len(ss) == 1 and g["name"].startswith(ss[0] + " · ") else g["name"]
        d = val(g) - pval(g)
        trs += (f'<tr><td data-c="{esc("، ".join(ss))}">{sy}</td><td data-c="{esc(pn)}"><span class="dot {slots[g["key"]]}"></span><bdi>{esc(pn)}</bdi></td>'
                + f'<td class="n" data-c="{round(val(g), 3 if pct else 2)}">{fmt(val(g))}</td>'
                + (f'<td class="n" data-c="{g["cost_usd"]:.2f}">{usd(g["cost_usd"])}</td>' if pct else "")
                + f'<td class="n" data-c="{round(g["share"] * 100, 2)}">{share(g["share"])}</td>'
                + (f'<td class="n" data-c="{round(pval(g), 3 if pct else 2)}">{fmt(pval(g))}</td>' if has_prev else "")
                + (f'<td class="n chg" data-c="{round(d, 3 if pct else 2)}">{"—" if abs(d) < 0.005 else ("▲ " if d > 0 else "▼ ") + fmt(abs(d))}</td>' if chg else "")
                + f'<td class="n" data-c="{g["sessions"]}">{fa(g["sessions"])}</td></tr>')
    # a row «جمع» that adds the rows up as shown (2026-10-22, the owner's request: «واقعا جمع بزند که اگر خطایی هست مشخص
    # باشد»), and under it whether those sums agree with the page's own totals, which the engine counts from the records
    # apart from the projects: a project lost or counted twice would show here
    r2 = lambda x: round(x, 3 if pct else 2)
    sv, sc, ss = sum(val(g) for g in G), sum(g["cost_usd"] for g in G), sum(g["share"] for g in G)
    sp, sn = sum(pval(g) for g in G), sum(g["sessions"] for g in G)
    tfoot = (f'<tfoot><tr><td data-c="جمع">جمع</td><td data-c="">{fa(len(G))} پروژه</td><td class="n" data-c="{r2(sv)}">{fmt(sv)}</td>'
             + (f'<td class="n" data-c="{sc:.2f}">{usd(sc)}</td>' if pct else "")
             + f'<td class="n" data-c="{round(ss * 100, 2)}">{P(ss * 100, 1)}</td>'
             + (f'<td class="n" data-c="{r2(sp)}">{fmt(sp)}</td>' if has_prev else "")
             + (f'<td class="n chg" data-c="{r2(sv - sp)}">{("▲ " if sv > sp else "▼ ") + fmt(abs(sv - sp))}</td>' if chg else "")
             + f'<td class="n" data-c="{sn}">{fa(sn)}</td></tr></tfoot>')
    TT = D.get("totals") or {}
    bad = []
    if TT.get("cost_usd") is not None and abs(sc - TT["cost_usd"]) > 0.01 + 0.005 * len(G):
        bad.append(f"جمع ستون {VAL()} {usd(sc)} است ولی {VAL()} کل این صفحه {usd(TT['cost_usd'])}")
    if pct and TT.get("pct_points") is not None and abs(sv - TT["pct_points"]) > 0.01 + 0.0005 * len(G):
        bad.append(f"جمع درصدها {P(sv, 2)} است ولی کل این صفحه {P(TT['pct_points'], 2)} از ظرفیت {CW()}")
    if sc > 0 and abs(ss - 1) > 0.002 + 0.00005 * len(G):
        bad.append(f"جمع سهم‌ها {P(ss * 100, 1)} است، نه ۱۰۰٪")
    check = (f'<p class="tchk bad">ناهمخوانی: {"؛ ".join(bad)}.</p>' if bad else
             f'<p class="tchk">جمع ردیف‌ها با جمع کل همین صفحه، که جدا از پروژه‌ها از روی پاسخ‌ها شمرده می‌شود، یکی است ({usd(TT["cost_usd"])}'
             + (f"، {P(TT['pct_points'], 1)} از ظرفیت {CW()}" if pct and TT.get("pct_points") is not None else "") + ').</p>'
             if TT.get("cost_usd") is not None else "")
    unit = "٪" if pct else "دلار"
    table = (f'<div class="inner"><table id="funds-t"><thead><tr><th>سیستم</th><th>پروژه</th><th>{"از ظرفیت " + CW() + " (٪)" if pct else VAL() + " (دلار)"}</th>'
             + (f"<th>{VAL()} (دلار)</th>" if pct else "") + '<th>سهم از مصرف (٪)</th>'
             + (f"<th>{esc(prev_l)} ({'کامل، ' if running else ''}{unit})</th>" if has_prev else "") + (f"<th>تغییر ({unit})</th>" if chg else "")
             + f'<th>نشست‌ها</th></tr></thead><tbody>{trs}</tbody>{tfoot}</table></div>{check}'
             + f'<p class="tcsv"><button type="button" class="csv" data-for="funds-t" data-name="{esc(_csv_name(D, "project-shares"))}">دانلود جدول (CSV)</button></p>')
    can = (D.get("central") or {}).get("can_name")
    note = ('<p class="note">هر پروژه با نامی آمده است که در صفحهٔ «نام‌گذاری پروژه‌ها» به آن داده شده، و پروژهٔ بی‌نام با نام مستعارش، مانند «PC1 · پروژهٔ ۳». '
            'پروژه‌ای که روی دو سیستم یک نام گرفته، یک‌جا شمرده می‌شود.'
            + (' <a href="/projects">نام دادن و کنار گذاشتن پروژه‌ها ←</a>' if can else "") + '</p>')
    FP = F.get("path") or {}
    fser = FP.get("series") or {}
    if fser and FP.get("n", 0) >= 2:
        fpct = pct and FP.get("has_pct")
        k = "pct" if fpct else "usd"
        # every project with usage in the span can be drawn, the PATH_SHOW with the most at first and the rest as one grey
        # line (2026-10-24, the owner's request; until then the ten with the most, 2026-10-22, and four before that): the four
        # of the tab's colours keep theirs, the others take s5 … s10 in turn
        fv = {key: (s[k] or s["usd"]) for key, s in fser.items()}
        fpick = _projects_pick(fv, lambda x: names_of.get(x, x), lambda x: slots.get(x, "so"), cmp_lines(D, "groups", fpct, lambda key: key), fpct)
        flede = ((f"درصد از ظرفیت {CW()}" if fpct else f"{VAL()} (دلار)") + " که هر پروژه از آغاز بازه تا هر لحظه مصرف کرده است. "
                 "شیب تند یعنی کار پرمصرف در همان روزها؛ خط افقی یعنی پروژه در آن مدت کاری نکرده است. با بردن نشانگر روی نمودار، عدد هر پروژه در آن لحظه دیده می‌شود."
                 + (_pick_note(fpick) if fpick else ""))
        fcum = _path_chart("fcum", f"مسیر مصرف پروژه‌ها در {span_title(D)}", flede, [], T(FP["start"]), T(FP["end"]), ctx["pend"],
                           FP["step_hours"], FP["n"], fpct, fmt if fpct else (lambda v: usd(v or 0)), lat=False, keep=True,
                           pick=fpick) if fpick else ""
    else:
        fcum = ""
    out = fcum + (f'<section id="funds"><!--keep--><h2>سهم هر پروژه از مصرف</h2><p class="lede">{" ".join(lines)}</p>{lg}{bars}{table}{note}<!--/keep--></section>')

    return out


def _csv_name(D, base):
    """A table's CSV file name: `base` and the page's span, the way the viewer names a saved page."""
    w = D.get("window") or D.get("period") or {}
    stamp = lambda s: (s or "")[:10]
    return f"{base}-{stamp(w.get('start'))}_to_{stamp(w.get('end'))}.csv"


def _fold(vals, pc, D):
    """[(slot, name, value)] in colour order (s1 … s4), the projects without a colour of their own folded into one «سایر» item."""
    named, other = [], []
    for n, v in vals.items():
        k = _slot(n, pc, D)
        (other if k == "so" else named).append((k, n, v or 0))
    named.sort(key=lambda x: x[0])
    if other:
        named.append(("so", other[0][1] if len(other) == 1 else f"سایر ({fa(len(other))} پروژه)", sum(v for _, _, v in other)))
    return named


def _sbar(items, small=False, frac=1.0, latin=True):
    """One bar of the projects' shares, `frac` of the full width long (its length is the whole usage, against the longest bar
    beside it), with a row of labels under it that follows the same proportions. `latin`: the names are identifiers (a
    project, a system); a project's name given on the central server may be Persian and is not set in the Latin face."""
    tot = sum(v for _, _, v in items)
    if tot <= 0:
        return ""
    bd = (lambda n: f'<bdi class="lat">{esc(n)}</bdi>') if latin else (lambda n: f"<bdi>{esc(n)}</bdi>")
    segs = labs = ""
    for k, n, v in items:
        if v <= 0:
            continue
        r = v / tot
        segs += f'<i class="{k}" style="flex:{r:.5f} 1 0" data-tip="{esc(f"{n}\n{share(r)} از کل\n{usdv(v)}")}"></i>'
        w = r * frac
        lab = (f'{bd(n)} <b>{share(r)}</b>' if w >= 0.14 and not small
               else f"<b>{share(r)}</b>" if w >= (0.06 if small else 0.05) else "")
        labs += f'<span style="flex:{r:.5f} 1 0">{lab}</span>'
    sall = ""
    if not small and frac < 0.5:  # too short to write under each segment: every share on a line of the whole column instead
        sall = '<div class="sall">' + " · ".join(f'<span>{bd(n)} <b>{share(v / tot)}</b></span>' for k, n, v in items if v > 0) + "</div>"
        labs = ""
    return (f'<div class="shb{" sm" if small else ""}" style="width:{max(frac, 0.004) * 100:.2f}%">'
            f'<div class="sbar">{segs}</div>' + (f'<div class="slab">{labs}</div>' if labs else "") + f'</div>{sall}')


def _share_html(D, pc, pct, ctx, a, upto, pend):
    """The summary tab's short copy of the projects' shares (`sshare`): this period's bar, the shares in a sentence and, on
    the central report, the largest projects (row 8 of the site plan). Since 2026-10-13 the projects tab has the whole of it
    in «سهم پروژه‌ها» (pshare_html) and the recent weeks are in the time tab (weeks_html)."""
    projects = D.get("projects") or []
    cur = {p["name"]: p.get("cost_usd") or 0 for p in projects}
    tc = sum(cur.values())
    if tc <= 0:
        return ""
    ci = _fold(cur, pc, D)
    running = upto < pend
    cur_l, prev_l = ctx["cur"], ctx["prev"]
    cur_lt = cur_l + (" (تا اکنون)" if running else "")
    window = D.get("kind") not in ("period", "monthly")
    parts = [f'<bdi class="lat">{esc(n)}</bdi> {share(v / tc)}' for _, n, v in sorted([x for x in ci if x[2] > 0], key=lambda x: -x[2])]
    first = f"از کل مصرف {esc(cur_lt)}، " + (parts[0] if len(parts) == 1 else "، ".join(parts[:-1]) + " و " + parts[-1]) + " بوده است."
    pv = [p.get("est_pct_points") for p in projects]
    upct = pct and all(v is not None for v in pv)
    tot_c = sum(pv) if upct else tc
    tt = P(tot_c, 0 if tot_c >= 10 else 1) if upct else usd(tot_c)
    bar = f'<div class="shrow"><div class="shl">{esc(cur_lt)}</div><div class="shw">{_sbar(ci, False, 1.0)}</div><div class="sht">{tt}</div></div>'
    # on the central report, where this section is the systems, the largest projects under it (2026-10-13, row 8 of the
    # site plan), so the summary says where the usage went by project too
    fg = sorted([x for x in (D.get("funds") or {}).get("groups") or [] if (x.get("cost_usd") or 0) > 0], key=lambda x: -x["cost_usd"])
    topp = ""
    if fg and D.get("central") and D.get("view") != "system":
        tops = [f"<bdi>{esc(x['name'])}</bdi> {share(x.get('share') or 0)}" for x in fg[:5]]
        rest = f" و {fa(len(fg) - 5)} پروژهٔ دیگر" if len(fg) > 5 else ""
        topp = (f'<p class="note"><!--keep-->پروژه‌های پرمصرف: {"، ".join(tops)}{rest}. '
                f'<a class="tlink" href="#tab-funds">زبانهٔ «پروژه‌ها» ←</a><!--/keep--></p>')
    return (f'<section id="sshare"><h2>سهم پروژه‌ها از مصرف {esc(cur_l)}</h2><p class="lede">{first}</p>{bar}{topp}'
            f'<p class="note"><a href="#tab-projects">{"مقایسه با " + esc(prev_l) + "، در" if not window or ctx.get("prev_full") else "همهٔ سهم‌ها، در"} زبانهٔ «{esc(TAB_TITLE["projects"])}»</a>'
            f' · <a href="#tab-time">هفته‌های اخیر، در زبانهٔ «{esc(TAB_TITLE["time"])}»</a></p></section>')


def _cum_html(D, C, pc, pctc, F, a, upto, pend):
    ser = C.get("series") or {}
    if not ser or C["n"] < 2:
        return ""
    k = "pct" if pctc else "usd"
    vals = {n: s[k] or s["usd"] for n, s in ser.items()}
    pick = _projects_pick(vals, lambda n: n, lambda n: _slot(n, pc, D), cmp_lines(D, "projects", pctc, lambda key: key), pctc)
    if not pick:
        return ""
    lede = ((f"درصد از ظرفیت {CW()}" if pctc else f"{VAL()} (دلار)") + " که هر پروژه از آغاز بازه تا هر لحظه مصرف کرده است. "
            "شیب تند یعنی کار پرمصرف در همان روزها؛ خط افقی یعنی پروژه در آن مدت کاری نکرده است. با بردن نشانگر روی نمودار، عدد هر پروژه در آن لحظه دیده می‌شود."
            + _pick_note(pick))
    return _path_chart("pcum", f"مسیر مصرف پروژه‌ها در {span_title(D)}", lede, [], a, upto, pend, C["step_hours"], C["n"], pctc, F, pick=pick)


def _projects_pick(vals, name, base, early, pctc):
    """path_pick for the projects of a path chart: `vals` {key: cumulative values}, `name(key)` its name, `base(key)` the
    colour it wears in the rest of the page ("so" for none), `early` cmp_lines keyed by key. Projects with no usage in the
    span are left out of the choice; their earlier usage goes into the grey line."""
    keys = sorted((x for x in vals if vals[x][-1] > 0), key=lambda x: (-vals[x][-1], name(x)))
    fixed = [base(x) for x in keys]
    # the colours the page does not give a project of its own, in turn, so each chosen line has a colour of its own (s1 … s10)
    free = [f"s{i}" for i in range(1, FCUM_LINES + 1) if f"s{i}" not in fixed] or [f"s{i}" for i in range(5, FCUM_LINES + 1)]
    cols, j = [], 0
    for c in fixed:
        if c == "so":
            c, j = free[j % len(free)], j + 1
        cols.append(c)
    ks = set(keys)
    rest = {}
    for k, _, acc in early:
        vs = [v for key, v in acc.items() if key not in ks]
        if vs:
            rest[k] = _psum(vs)
    return path_pick([(name(x), c, vals[x], {k: acc[x] for k, _, acc in early if x in acc}) for x, c in zip(keys, cols)],
                     rest, {k: sh for k, sh, _ in early}, "سایر پروژه‌ها", "pct" if pctc else "usd")


def _pick_note(pick):
    """The lede's sentence on which projects a path chart draws at first and how to choose others."""
    n, d = len(pick["items"]), pick["def"]
    if n < 2:
        return ""
    if n > d:
        return (f" {fa(d)} پروژهٔ پرمصرف‌تر رنگ خود را دارند و " + ("پروژهٔ دیگر خاکستری است" if n - d == 1 else
                f"{fa(n - d)} پروژهٔ دیگر روی هم یک خط خاکستری «سایر پروژه‌ها»اند")
                + "؛ با دکمهٔ «پروژه‌ها» در بالای نمودار می‌توان پروژه‌های دیگری را برگزید.")
    return " با دکمهٔ «پروژه‌ها» در بالای نمودار می‌توان پروژه‌هایی را از نمودار برداشت تا بقیه درشت‌تر دیده شوند."


def _xticks(a, pend, X):
    """The x axis of a path chart over [a, pend): a tick every 3 or 6 hours on a day or two (the date at midnight), else a
    date every 1, 5 or more days. `X(t)` = the fraction of the width."""
    days = (pend - a).total_seconds() / 86400
    xs, j = "", 0
    if days <= 2.01:  # a day or two (the day period): a tick every 3 or 6 hours, the date at midnight
        hstep = 3 if days <= 1.01 else 6
        t = a.replace(minute=0, second=0, microsecond=0)
        while t < a or t.hour % hstep:
            t += dt.timedelta(hours=1)
        while t < pend:
            x = X(t) * 100
            xs += (f'<div class="xt" style="left:{x:.2f}%"></div><span class="xl{" alt" if j % 2 else ""}" dir="rtl" '
                   f'style="left:{x:.2f}%">{jdm(t) if t.hour == 0 else hm(t)}</span>')
            t += dt.timedelta(hours=hstep)
            j += 1
    else:
        every = 1 if days <= 8.5 else 5 if days <= 40 else max(7, round(days / 6))
        t = dt.datetime(a.year, a.month, a.day) + (dt.timedelta(days=1) if (a.hour or a.minute) else dt.timedelta())
        while t < pend:
            x = X(t) * 100
            xs += f'<div class="xt" style="left:{x:.2f}%"></div><span class="xl{" alt" if j % 2 else ""}" dir="rtl" style="left:{x:.2f}%">{jdm(t)}</span>'
            t += dt.timedelta(days=every)
            j += 1
    return xs


LCZ_BAR = ('<div class="vt lcz" role="group"><span>محور زمان</span>'
           '<button type="button" data-z="all" class="on" aria-pressed="true">کل بازه</button>'
           '<button type="button" data-z="now" aria-pressed="false">تا اکنون</button></div>')


def lcz_pair(full, now):
    """A chart of a running span drawn twice, its time axis running to the span's end and only to now; LCZ_BAR's buttons
    «کل بازه» / «تا اکنون» go in the section's heading row (sec_head) (2026-10-23, the owner's request: early in a month the
    lines and columns were a sliver at the start). VT_JS switches every such chart of the page together and remembers the
    choice; the full span is the default."""
    return f'<div class="zv" data-z="all">{full}</div><div class="zv" data-z="now" hidden>{now}</div>'


# Comparison with the two spans before the page's (2026-10-24, the owner's request): «۱ هفته قبل» and «۲ هفته قبل» (or روز,
# ماه, بازه), each switched on and off by itself, every chart of the page together, the choice remembered like the time axis.
# The page's state is <html data-cmp>: "0", "1", "2" or "12". A chart draws an earlier span's lines dashed (1) or dotted (2) in
# the same colours; what depends on the y scale (grid, end labels, tooltips) is written once per state it can be in (`_cv`).
CMP_STATES = ("0", "1", "2", "12")
CMP_BAR_SLOT = "<!--cmpbar-->"  # where a chart wants the comparison buttons; render_html puts in cmp_bar(D)


def cmp_bar(D):
    """The buttons «مقایسه با ۱ … قبل / ۲ … قبل», for the spans before the page's that have any usage."""
    ks = [e["k"] for e in D.get("earlier") or [] if e]
    if not ks:
        return ""
    b = "".join(f'<button type="button" data-c="{k}" aria-pressed="false"><i class="ln e{k}"></i>{fa(k, 0)} {CW()} قبل</button>' for k in ks)
    return f'<div class="vt cmpz" role="group"><span>مقایسه با</span>{b}</div>'


def sec_head(title, tools=""):
    """A section's heading, with the chart's buttons (time axis, comparison) on the same row at its other end, so they take
    no row of their own (2026-10-24, the owner's request); on a narrow screen they wrap under the title."""
    return f'<div class="sh"><h2>{title}</h2><div class="tools">{tools}</div></div>' if tools else f"<h2>{title}</h2>"


def cmp_eff(state, have):
    """The comparison lines a chart draws in a page state: those of the switched-on spans that it has."""
    return "".join(k for k in state if k in have) or "0"


def cmp_blocks(have, body):
    """`body(es)` once per comparison state a chart can be in, each shown in every page state that comes down to it."""
    groups = {}
    for s in CMP_STATES:
        groups.setdefault(cmp_eff(s, have), []).append(s)
    return "".join(f'<div class="cv" data-cs="{" ".join(ss)}">{body(es)}</div>' for es, ss in groups.items())


def cmp_tips(have, tip):
    """The hover text of a chart element in each comparison state: data-tip, and data-tip-<state> where it differs."""
    out = f'data-tip="{esc(tip("0"))}"'
    for s in CMP_STATES[1:]:
        es = cmp_eff(s, have)
        if es != "0":
            out += f' data-tip-{s}="{esc(tip(es))}"'
    return out


def cmp_scale(have, ymax_of):
    """The style of a chart's scaled box (`.sc`): drawn on the largest y scale of its states, stretched by --k<state> in the
    others so each state fills the frame. Returns (the largest scale, the style)."""
    ys = {s: ymax_of(cmp_eff(s, have)) for s in CMP_STATES}
    big = max(ys.values())
    return big, ";".join(f"--k{s}:{big / ys[s]:.5f}" for s in CMP_STATES)


def cmp_at(pts, e):
    """An earlier span's cumulative value at elapsed time `e` (seconds), from its points [(elapsed, value)]."""
    if not pts or e <= pts[0][0]:
        return 0.0
    for (e0, v0), (e1, v1) in zip(pts, pts[1:]):
        if e <= e1:
            return v0 + (v1 - v0) * (e - e0) / (e1 - e0) if e1 > e0 else v1
    return pts[-1][1]


def cmp_pts(step_h, vals, cut):
    """An earlier span's cumulative values as points [(elapsed seconds, value)] from 0, cut at `cut` seconds."""
    pts = [(0.0, 0.0)]
    for i, v in enumerate(vals):
        e = step_h * 3600 * (i + 1)
        if e >= cut:
            pts.append((cut, cmp_at(pts + [(e, v)], cut)))
            break
        pts.append((e, v))
    return pts


def cmp_lines(D, kind, pctc, line_of):
    """The earlier spans of D["earlier"] in the chart's unit, each as (k, step in hours, {line name: cumulative values}),
    their series of `kind` (projects, models, groups) summed into the chart's lines by `line_of(key)` (None: not drawn)."""
    out = []
    for E in D.get("earlier") or []:
        if not E or (E["unit"] == "pct") != bool(pctc):
            continue
        acc = {}
        src = {"": E["total"]} if kind == "total" else (E.get(kind) or {})
        for key, v in src.items():
            nm = line_of(key)
            if nm is None:
                continue
            acc[nm] = v if nm not in acc else [x + y for x, y in zip(acc[nm], v)]
        if acc:
            out.append((E["k"], E["step_hours"], acc))
    return out


def _path_chart(sid, title, lede, lines, a, upto, pend, step_h, n, pctc, F, lat=True, keep=False, earlier=(), pick=None):
    """A section with cumulative lines (name, colour slot, running totals at the end of each bucket of `step_h` hours from
    `a`), drawn as an SVG with non-scaling strokes inside an HTML frame, with end labels pushed apart, a «اکنون» line and
    hover bands. Used by «مسیر مصرف پروژه‌ها» (pcum), on the central report its projects tab's own (fcum, 2026-10-10), and
    «مسیر مصرف مدل‌ها» (mcum, 2026-10-12). `earlier` (cmp_lines): the same lines in the spans before, laid on this one's
    start, drawn when the comparison is on (2026-10-24).
    `pick` (path_pick): the lines are chosen in the page, the first PATH_SHOW drawn at first and the rest summed into one
    grey line; `lines` and `earlier` are then made from it, and PP_JS draws the chart again for another choice.
    `keep`: the text is about projects, not systems, so the central server must not swap the word."""
    if pick:
        lines, earlier = _pick_lines(pick, set(range(pick["def"])), True)
    if not lines or n < 2:
        return ""
    step = dt.timedelta(hours=step_h)
    times = [min(a + step * (i + 1), upto) for i in range(n)]
    cls = {nm: c for nm, c, _ in lines}
    have = {str(k) for k, _, _ in earlier}
    bd = '<bdi class="lat">' if lat else '<bdi dir="rtl">'
    running = upto < pend

    def plot(pe):  # the frame with its x axis running to `pe`: the span's end, or now
        span = (pe - a).total_seconds()

        def X(t):
            return max(0.0, min(1.0, (t - a).total_seconds() / span))
        # the earlier spans' lines up to the same elapsed time as the axis
        ep = {str(k): [(nm, cmp_pts(sh, v, span)) for nm, v in acc.items()] for k, sh, acc in earlier}
        top0 = max(max(v) for _, _, v in lines) or 1

        def ymax_of(es):
            top = max([top0] + [p[1] for k in es if k in ep for _, pts in ep[k] for p in pts])
            ys = _nice(top)
            return math.ceil(top / ys - 1e-9) * ys, ys
        big, sty = cmp_scale(have, lambda es: ymax_of(es)[0])
        xs = _xticks(a, pe, X)
        paths = "".join(f'<path class="{cls.get(nm, "so")} e{k}" d="M0 1000' + "".join(f"L{e / span * 1000:.1f} {1000 - v / big * 1000:.1f}" for e, v in pts[1:])
                        + '"/>' for k in sorted(ep, reverse=True) for nm, pts in ep[k])
        paths += "".join(f'<path class="{c}" d="M0 1000' + "".join(f"L{X(tt) * 1000:.1f} {1000 - vv / big * 1000:.1f}" for tt, vv in zip(times, v))
                         + '"/>' for nm, c, v in lines)
        xe = X(upto) * 100
        dots = "".join(f'<span class="ep {c}" style="left:{xe:.2f}%;bottom:{v[-1] / big * 100:.2f}%"></span>' for nm, c, v in lines)

        def state(es):  # the grid and the end labels on this state's own scale
            ymax, ys = ymax_of(es)
            grid = ""
            for i in range(int(round(ymax / ys)) + 1):
                y = i * ys
                grid += (f'<div class="gl{" z" if i == 0 else ""}" style="bottom:{y / ymax * 100:.2f}%"></div>'
                         f'<span class="yl" style="bottom:{y / ymax * 100:.2f}%">{fa(y, 1 if ys < 1 else 0)}{"٪" if pctc else ""}</span>')
            labels = sorted([v[-1] / ymax, nm, c, v[-1]] for nm, c, v in lines)
            for i in range(1, len(labels)):
                labels[i][0] = max(labels[i][0], labels[i - 1][0] + 0.045)
            over = labels[-1][0] - 1.0 if labels else 0
            if over > 0:
                for r in labels:
                    r[0] -= over
            # each name in its line's colour (2026-10-24, the owner's request), the number beside it grey
            ends = "".join(f'<span class="el" style="left:{xe:.2f}%;bottom:{y * 100:.2f}%;color:var(--{c})">{bd}{esc(nm)}</bdi> '
                           f'<span dir="rtl">{F(v)}</span></span>' for y, nm, c, v in labels)
            return grid + ends
        # «اکنون» above the plot, on the side of the line away from the end labels (2026-10-10: on top of the highest label it hid
        # the name), and on the right only near the start, where the left would run into the axis
        now = (f'<div class="now{" r" if xe < 12 else ""}" style="left:{xe:.2f}%"><span dir="rtl">اکنون</span></div>' if running else "")
        nb = min(n, 84)
        per = math.ceil(n / nb)
        hz = ""
        for b0 in range(0, n, per):
            e = min(b0 + per, n) - 1
            t0, t1 = a + step * b0, times[e]
            el1 = (t1 - a).total_seconds()

            def tip(es, e=e, t1=t1, el1=el1):
                vals = sorted(((v[e], nm) for nm, _, v in lines), reverse=True)
                rows = []
                for x, nm in vals:
                    row = f"{nm}: {F(x)}"
                    for k in es.replace("0", ""):
                        pts = dict(ep.get(k) or ()).get(nm)
                        if pts is not None:
                            row += f" · {fa(int(k), 0)} {CW()} قبل {F(cmp_at(pts, el1))}"
                    rows.append(row)
                return f"تا {jfull(t1)}، ساعت {hm(t1)}\n" + "\n".join(rows)
            hz += (f'<div class="hz" style="left:{X(t0) * 100:.2f}%;width:{max((X(t1) - X(t0)) * 100, 0.3):.2f}%"'
                   + (f' data-e="{e}"' if pick else "") + f' {cmp_tips(have, tip)}></div>')
        return (f'<div class="pl"' + (f' data-span="{span:.0f}"' if pick else "") + f'>{cmp_blocks(have, state)}{xs}<div class="sc" style="{sty}"><svg viewBox="0 0 1000 1000" preserveAspectRatio="none" '
                f'aria-hidden="true">{paths}</svg>{dots}</div>{now}{hz}</div>')
    # no legend (2026-10-22, the owner: every line has its name at its end already)
    k0, k1 = ("<!--keep-->", "<!--/keep-->") if keep else ("", "")
    # while the span runs, the x axis runs to its end or only to now (lcz_pair); the end labels sit in the frame's right margin
    # (2026-10-24: until then the axis ran on past now by 30 % of the time gone, which the owner found too empty)
    if a < upto < pend:
        chart = lcz_pair(f'<div class="lc">{plot(pend)}</div>', f'<div class="lc">{plot(upto)}</div>')
        tools = LCZ_BAR
    else:
        chart = f'<div class="lc">{plot(pend)}</div>'
        tools = ""
    if earlier:
        tools += CMP_BAR_SLOT
    pp = ""
    if pick:
        tools = _pick_html(pick, F) + tools
        r = lambda v: [round(x, 5) for x in v]
        js = {"it": [{"n": it["n"], "c": it["c"], "v": r(it["v"]), "e": {k: r(v) for k, v in it["e"].items()}} for it in pick["items"]],
              "rest": {k: r(v) for k, v in pick["rest"].items()}, "eh": pick["eh"], "o": pick["other"], "def": pick["def"],
              "sh": step_h, "n": n, "up": round((upto - a).total_seconds()), "pc": bool(pctc), "lat": lat, "cw": CW(), "f": pick["fmt"]}
        pp = f' data-pp="{esc(json.dumps(js, ensure_ascii=False, separators=(",", ":")))}"'
    return f'<section id="{sid}"{pp}>{k0}{sec_head(esc(title), tools)}<p class="lede">{esc(lede)}</p>{chart}{k1}</section>'


PATH_SHOW = 8  # lines a path chart with a choice draws at first (2026-10-24, the owner's request: «پیش‌فرضش ۸ تای اول»)


def path_pick(items, rest, eh, other, fmt):
    """What _path_chart needs to let the page choose its lines (2026-10-24, the owner's request). `items`: [(name, colour,
    cumulative values, {k: the earlier span's values})], largest first, only those with usage; `rest`: {k: the earlier span's
    values of everything not in items}, which goes into the grey line; `eh`: {k: that span's step in hours}; `other`: the grey
    line's name; `fmt`: "pct" or "usd", how PP_JS writes a number."""
    if not items:
        return None
    return {"items": [{"n": n, "c": c, "v": v, "e": {str(k): x for k, x in e.items()}} for n, c, v, e in items],
            "rest": {str(k): v for k, v in rest.items()}, "eh": {str(k): h for k, h in eh.items()}, "other": other,
            "def": min(PATH_SHOW, len(items)), "fmt": fmt}


def _psum(vs):
    return [sum(x) for x in zip(*vs)]


def _pick_lines(pick, sel, oth):
    """The lines and earlier lines of a path chart for the chosen items `sel` (indexes), and the rest as one grey line when
    `oth`. PP_JS does the same in the page."""
    items = pick["items"]
    lines = [(it["n"], it["c"], it["v"]) for i, it in enumerate(items) if i in sel]
    acc = {k: {} for k in pick["eh"]}
    for i, it in enumerate(items):
        if i in sel:
            for k, v in it["e"].items():
                acc[k][it["n"]] = v
    rest = [it for i, it in enumerate(items) if i not in sel]
    if oth and rest:
        on = pick["other"] if len(rest) > 1 else rest[0]["n"]
        lines.append((on, "so", _psum([it["v"] for it in rest])))
        for k in acc:
            vs = [it["e"][k] for it in rest if k in it["e"]] + ([pick["rest"][k]] if k in pick["rest"] else [])
            if vs:
                acc[k][on] = _psum(vs)
    return lines, [(k, pick["eh"][k], acc[k]) for k in pick["eh"] if acc[k]]


def _pick_html(pick, F):
    """The button «پروژه‌ها: ۸ از ۲۳» in a path chart's heading row, opening a list to tick the lines drawn (PP_JS)."""
    items, d = pick["items"], pick["def"]
    rows = "".join(f'<label><input type="checkbox" value="{i}"{" checked" if i < d else ""}><span class="dot {it["c"]}"></span>'
                   f'<bdi>{esc(it["n"])}</bdi><small>{F(it["v"][-1])}</small></label>' for i, it in enumerate(items))
    if len(items) > 1:
        rows += f'<label class="ppo"><input type="checkbox" value="o" checked><span class="dot so"></span><span>{esc(pick["other"])}: هر چه تیک نخورده، روی هم</span></label>'
    btns = (f'<button type="button" data-pp="top">{fa(d)} پرمصرف‌تر</button><button type="button" data-pp="all">همه</button>'
            '<button type="button" data-pp="none">هیچ‌کدام</button>')
    return (f'<details class="ppk"><summary>پروژه‌ها: <b>{fa(d)} از {fa(len(items))}</b></summary>'
            f'<div class="ppm"><div class="ppb">{btns}</div>{rows}</div></details>')


MCUM_CSS = """<style>
.lc svg path.m1{stroke:var(--m1)}.lc svg path.m2{stroke:var(--m2)}.lc svg path.m3{stroke:var(--m3)}.lc svg path.mo{stroke:var(--mo)}
.lc svg path.old{stroke-dasharray:6 4}
</style>"""


def _mcum_html(D):
    """«مسیر مصرف مدل‌ها» (2026-10-12, the owner's request: the path chart of the projects tab, for the models, at the top of
    the models tab): each model's cumulative usage through the span (`model_path` from the engine). A model wears its
    family's colour, as everywhere; a superseded one is dashed. Kept in the system view, which names no project."""
    MP = D.get("model_path") or {}
    ser = MP.get("series") or {}
    if not ser or MP.get("n", 0) < 2:
        return ""
    pctc = bool(MP.get("has_pct"))
    k = "pct" if pctc else "usd"
    old = {m["model"]: bool(m.get("superseded_by")) for m in D.get("models") or []}
    lines = sorted(((m, mcls(m, old.get(m)), s[k] or s["usd"]) for m, s in ser.items() if (s["usd"] or [0])[-1] > 0),
                   key=lambda x: -x[2][-1])
    if not lines:
        return ""
    a, upto = T(MP["start"]), T(MP["end"])
    pend = T(D["period"]["end"]) if D.get("kind") in ("period", "monthly") else T(D["window"]["end"])
    lede = ((f"درصد از ظرفیت {CW()}" if pctc else f"{VAL()} (دلار)") + " که هر مدل از آغاز بازه تا هر لحظه مصرف کرده است. "
            "شیب تند یعنی آن مدل در همان روزها پرکار بوده؛ خط افقی یعنی در آن مدت به کار نرفته است. رنگ هر مدل از خانوادهٔ آن می‌آید "
            "و نسخهٔ قدیمی‌تر خط‌چین است. با بردن نشانگر روی نمودار، عدد هر مدل در آن لحظه دیده می‌شود.")
    F = (lambda v: P(v, 1)) if pctc else (lambda v: usd(v or 0))
    shown = {m for m, _, _ in lines}
    sec = _path_chart("mcum", f"مسیر مصرف مدل‌ها در {span_title(D)}", lede, lines, a, upto, pend, MP["step_hours"], MP["n"], pctc, F,
                      earlier=cmp_lines(D, "models", pctc, lambda m: m if m in shown else None))
    return CMP_CSS + MCUM_CSS + sec if sec else ""


PACE_CSS = """<style>
.lc svg path.pu{stroke:var(--h4);stroke-width:2.5}.lc svg path.pt{stroke:var(--ink2);stroke-width:1.5;stroke-dasharray:5 4}
.lc svg path.pt.f{opacity:.45}
.lc svg path.ahead{fill:var(--crit);fill-opacity:.17;stroke:none}.lc svg path.behind{fill:var(--s3);fill-opacity:.17;stroke:none}
.lc .ep.pu{background:var(--h4)}.lc .ep.pt{background:var(--ink2)}
.pace-lg .dot.pu{background:var(--h4)}.pace-lg .dot.pt{background:repeating-linear-gradient(90deg,var(--ink2) 0 4px,transparent 4px 7px);height:3px;border-radius:0}
.pace-lg .dot.ahead{background:var(--crit);opacity:.35}.pace-lg .dot.behind{background:var(--s3);opacity:.35}
.pace-gap{font-weight:700}.pace-gap.ahead{color:var(--crit)}.pace-gap.behind{color:var(--s3)}
</style>"""


def _pace_html(D):
    """«مصرف در برابر گذشت زمان» (2026-10-10, the owner's request): the page's usage, cumulative in % of the span's capacity
    (`pace` from the engine), against a straight line from 0 at the start to 100 at the end, which is the share of the span's
    time gone by. Where usage runs above the line it is ahead of time (shaded red), where below behind it (shaded green).
    Nothing without rates or before the span has begun."""
    PC = D.get("pace") or {}
    v = PC.get("pct")
    if not v or PC.get("n", 0) < 2:
        return ""
    a, upto = T(PC["start"]), T(PC["end"])
    pend = T(D["period"]["end"]) if D.get("kind") in ("period", "monthly") else T(D["window"]["end"])
    if upto <= a or pend <= a:
        return ""
    span = (pend - a).total_seconds()
    step = dt.timedelta(hours=PC["step_hours"])
    n = PC["n"]
    times = [min(a + step * (i + 1), upto) for i in range(n)]

    def TL(t):  # the time line: % of the span gone by at `t`
        return max(0.0, min(1.0, (t - a).total_seconds() / span)) * 100
    tl = [TL(t) for t in times]
    u_now, t_now = v[-1], tl[-1]
    gap = u_now - t_now
    running = upto < pend
    cw = CW()

    def when(t):  # the end of a day bucket is the next midnight: say «24:00» of the day it ends
        return f"{jfull(t - dt.timedelta(days=1))} ساعت ۲۴:۰۰" if (t.hour, t.minute) == (0, 0) else f"{jfull(t)} ساعت {hm(t)}"

    def gap_txt(g):
        return (f"{fa(abs(g), 1)} واحد جلوتر از زمان" if g >= 0.05 else f"{fa(abs(g), 1)} واحد عقب‌تر از زمان" if g <= -0.05 else "هم‌پای زمان")

    earlier = cmp_lines(D, "total", True, lambda k: "")
    have = {str(k) for k, _, _ in earlier}

    def plot(pe):  # the frame with its x axis running to `pe`: the span's end, or now
        pspan = (pe - a).total_seconds()

        def X(t):
            return max(0.0, min(1.0, (t - a).total_seconds() / pspan))
        # the earlier spans' usage, each in % of its own capacity, up to the same elapsed time as the axis (2026-10-24)
        ep = {str(k): cmp_pts(sh, acc[""], pspan) for k, sh, acc in earlier}

        def ymax_of(es):
            top = max([max(v), TL(pe)] + [p[1] for k in es if k in ep for p in ep[k]])
            ys = _nice(top)
            return math.ceil(top / ys - 1e-9) * ys, ys
        big, sty = cmp_scale(have, lambda es: ymax_of(es)[0])

        def py(y):
            return f"{1000 - y / big * 1000:.1f}"
        xs = _xticks(a, pe, X)
        # the shading between the two lines: one polygon per run on the same side, split where they cross
        pts = [(0.0, 0.0, 0.0)] + [(X(t) * 1000, u, w) for t, u, w in zip(times, v, tl)]

        def close(run, side):
            if len(run) < 2 or side is None:
                return ""
            d = ("M" + "L".join(f"{x:.1f} {py(u)}" for x, u, _ in run) + "L"
                 + "L".join(f"{x:.1f} {py(w)}" for x, _, w in reversed(run)) + "Z")
            return f'<path class="{side}" d="{d}"/>'
        fills, run, side = "", [], None
        for x, u, w in pts:
            s_ = "ahead" if u > w + 1e-9 else "behind" if u < w - 1e-9 else side
            if run and side is not None and s_ != side:
                x0, u0, w0 = run[-1]
                d0, d1 = u0 - w0, u - w
                f = d0 / (d0 - d1) if d0 != d1 else 0
                cx, cy = x0 + (x - x0) * f, u0 + (u - u0) * f
                run.append((cx, cy, cy))
                fills += close(run, side)
                run = [(cx, cy, cy)]
            run.append((x, u, w))
            side = s_
        fills += close(run, side)
        use_d = "M0 1000" + "".join(f"L{X(t) * 1000:.1f} {py(u)}" for t, u in zip(times, v))
        prev_d = "".join(f'<path class="pu e{k}" d="M0 1000' + "".join(f"L{e / pspan * 1000:.1f} {py(u)}" for e, u in ep[k][1:]) + '"/>'
                         for k in sorted(ep, reverse=True))
        xe = X(upto) * 1000
        time_d = f'<path class="pt" d="M0 1000L{xe:.1f} {py(t_now)}"/>'
        if upto < pe:
            time_d += f'<path class="pt f" d="M{xe:.1f} {py(t_now)}L1000 {py(TL(pe))}"/>'
        xp = xe / 10
        dots = (f'<span class="ep pu" style="left:{xp:.2f}%;bottom:{u_now / big * 100:.2f}%"></span>'
                f'<span class="ep pt" style="left:{xp:.2f}%;bottom:{t_now / big * 100:.2f}%"></span>'
                + "".join(f'<span class="ep pu e{k}" style="left:{ep[k][-1][0] / pspan * 100:.2f}%;bottom:{ep[k][-1][1] / big * 100:.2f}%"></span>' for k in ep))

        def state(es):  # the grid and the end labels on this state's own scale
            ymax, ys = ymax_of(es)
            grid = ""
            for i in range(int(round(ymax / ys)) + 1):
                y = i * ys
                grid += (f'<div class="gl{" z" if i == 0 else ""}" style="bottom:{y / ymax * 100:.2f}%"></div>'
                         f'<span class="yl" style="bottom:{y / ymax * 100:.2f}%">{fa(y, 1 if ys < 1 else 0)}٪</span>')
            # the labels at each end, pushed apart where they share an x
            at = collections.defaultdict(list)
            at[round(xp, 1)] += [[u_now / ymax, f"مصرف {P(u_now, 1)}"], [t_now / ymax, f"زمان {P(t_now, 1)}"]]
            for k in es.replace("0", ""):
                if k in ep:
                    at[round(ep[k][-1][0] / pspan * 100, 1)].append([ep[k][-1][1] / ymax, f"{fa(int(k), 0)} {cw} قبل {P(ep[k][-1][1], 1)}"])
            ends = ""
            for x_, labs in at.items():
                labs.sort(key=lambda r: r[0])
                for i in range(1, len(labs)):
                    labs[i][0] = max(labs[i][0], labs[i - 1][0] + 0.09)
                if labs[-1][0] > 1:
                    o = labs[-1][0] - 1
                    for r in labs:
                        r[0] -= o
                ends += "".join(f'<span class="el" style="left:{x_:.2f}%;bottom:{y * 100:.2f}%"><b dir="rtl">{esc(t)}</b></span>' for y, t in labs)
            return grid + ends
        now = (f'<div class="now{" r" if xp < 12 else ""}" style="left:{xp:.2f}%"><span dir="rtl">اکنون</span></div>' if running else "")
        nb = min(n, 84)
        per = math.ceil(n / nb)
        hz = ""
        for b0 in range(0, n, per):
            e = min(b0 + per, n) - 1
            t0, t1 = a + step * b0, times[e]

            def tip(es, e=e, t1=t1):
                t = f"تا {when(t1)}\nمصرف: {P(v[e], 1)} از ظرفیت {cw}\nزمان: {P(tl[e], 1)} گذشته\nمصرف {gap_txt(v[e] - tl[e])}"
                for k in es.replace("0", ""):
                    if k in ep:
                        t += f"\n{fa(int(k), 0)} {cw} قبل تا همین نقطه: {P(cmp_at(ep[k], (t1 - a).total_seconds()), 1)}"
                return t
            hz += f'<div class="hz" style="left:{X(t0) * 100:.2f}%;width:{max((X(t1) - X(t0)) * 100, 0.3):.2f}%" {cmp_tips(have, tip)}></div>'
        return (f'<div class="lc"><div class="pl">{cmp_blocks(have, state)}{xs}<div class="sc" style="{sty}"><svg viewBox="0 0 1000 1000" '
                f'preserveAspectRatio="none" aria-hidden="true">{fills}{prev_d}{time_d}<path class="pu" d="{use_d}"/></svg>{dots}</div>{now}{hz}</div></div>')
    # while the span runs, the axes run to its end or only to now (lcz_pair; to a little past now until 2026-10-24)
    chart = lcz_pair(plot(pend), plot(upto)) if running else plot(pend)
    tools = (LCZ_BAR if running else "") + (CMP_BAR_SLOT if earlier else "")
    # the lede: where things stand, then the widest lead and lag so far
    cls = "ahead" if gap >= 0.05 else "behind" if gap <= -0.05 else ""
    head = (f"{'تا اکنون' if running else 'در پایان'} {P(u_now, 1)} از ظرفیت این {cw} مصرف {'شده' if running else 'شد'} و "
            f"{P(t_now, 1)} از زمانش {'گذشته است' if running else 'گذشت'}؛ مصرف "
            f'<span class="pace-gap {cls}">{gap_txt(gap)}</span> {"است" if running else "بود"}.')
    diffs = [u - w for u, w in zip(v, tl)]
    imax, imin = max(range(n), key=lambda i: diffs[i]), min(range(n), key=lambda i: diffs[i])
    more = []
    if diffs[imax] >= 0.5 and imax < n - 1:  # the last point is the gap already given
        more.append(f"بیشترین جلو افتادن {fa(diffs[imax], 1)} واحد بود، {when(times[imax])}.")
    if diffs[imin] <= -0.5 and imin < n - 1:
        more.append(f"بیشترین عقب ماندن {fa(-diffs[imin], 1)} واحد بود، {when(times[imin])}.")
    expl = ("خط‌چین خاکستری گذشت زمان است: از صفر در آغاز تا ۱۰۰٪ در پایان، با شیب یکنواخت. خط آبی مصرف انباشته است. "
            "جایی که خط آبی بالای خط‌چین است (سایهٔ سرخ) مصرف از زمان جلو زده است و اگر همین‌طور بماند، ظرفیت پیش از پایان تمام می‌شود؛ "
            "جایی که پایین آن است (سایهٔ سبز) مصرف از زمان عقب است. «واحد» یعنی واحد درصد.")
    if D.get("kind") not in ("period", "monthly"):
        expl += " مصرف این نمودار از ثبت‌های همین گزارش است، پس ممکن است کمی با برآورد بالای صفحه، که از عدد رسمی Claude می‌آید، فرق کند."
    lg = ('<div class="legend sw pace-lg"><span><span class="dot pu"></span>مصرف انباشته</span><span><span class="dot pt"></span>گذشت زمان</span>'
          '<span><span class="dot ahead"></span>مصرف جلوتر از زمان</span><span><span class="dot behind"></span>مصرف عقب‌تر از زمان</span></div>')
    return (f'{CMP_CSS}{PACE_CSS}<section id="pace">{sec_head("مصرف در برابر گذشت زمان در " + esc(span_title(D)), tools)}'
            f'<p class="lede">{head} {esc(" ".join(more))}</p>{lg}'
            f'{chart}<p class="note">{esc(expl)}</p></section>')


def _style_html(D, C, pc, pctc, F):
    st = C.get("style") or []
    if not st:
        return ""
    E = D.get("efficiency") or {}
    act = {x["project"]: x for x in (E.get("activity") or {}).get("by_project") or []}
    tl = {x["project"]: x for x in (E.get("tools") or {}).get("by_project") or []}
    rows = st[:12]
    per_h = {}
    for s in rows:
        x = act.get(s["name"]) or {}
        per_h[s["name"]] = x.get("pct_per_hour") if pctc else x.get("usd_per_hour")
    mxh = max([v for v in per_h.values() if v] + [0]) or 1
    trs = ""
    for s in rows:
        n, c = s["name"], _slot(s["name"], pc, D)
        x, t = act.get(n) or {}, tl.get(n) or {}
        v = s["pct_points"] if pctc else s["cost_usd"]
        ph = per_h[n]
        ps_ = (s["pct_points"] / s["sessions"]) if pctc and s["sessions"] else s.get("usd_per_session")
        la, lr = x.get("lines_added"), x.get("lines_removed")
        trs += (f'<tr><td class="nm"><span class="dot {c}"></span><bdi class="lat">{esc(n)}</bdi></td>'
                f'<td class="n">{F(v)}</td>'
                f'<td class="n">{fa(x["active_hours"], 1) if x.get("active_hours") is not None else "—"}</td>'
                f'<td class="n">{(P(ph, 2) if pctc else usd(ph)) if ph else "—"}<span class="ib"><i class="{c}" style="width:{(ph or 0) / mxh * 100:.1f}%"></i></span></td>'
                f'<td class="n">{(P(ps_, 2) if pctc else usd(ps_)) if ps_ is not None else "—"} <small>({fa(s["sessions"])})</small></td>'
                f'<td class="n">{fa(s["usd_per_response"], 3) if s.get("usd_per_response") is not None else "—"}</td>'
                f'<td class="n">{share(s["subagent_share"])}</td><td class="n">{share(s["cache_read_share"])}</td>'
                f'<td class="n">{share(t["error_rate"]) if t.get("calls") else "—"}</td>'
                f'<td class="n">{'<span dir="ltr">+' + fa(la) + " / −" + fa(lr or 0) + "</span>" if la is not None else "—"}</td>'
                f'<td class="n">{fa(s["days_active"])}</td></tr>')
    best = max(rows, key=lambda s: per_h.get(s["name"]) or 0)
    vw = "هزینه" if REAL() else "ارزش API"
    lede = (f"هر پروژه چگونه کار می‌کند، نه فقط چقدر: شدت مصرف در هر ساعت کار، مصرف هر نشست، {vw} هر پاسخ (دلار)، "
            f"سهم زیرعامل‌ها از {vw}، سهم خواندن از حافظهٔ نهان از توکن‌ها، خطای ابزارها، و سطرهای افزوده و حذف‌شده. "
            "ساعت کار یعنی زمانی که فاصلهٔ پاسخ‌های پیاپی کمتر از ۵ دقیقه بوده است. ترکیب مدل‌های هر پروژه در زبانهٔ «مدل‌ها» است.")
    if per_h.get(best["name"]) and len(rows) > 1:
        lede += f" پرشدت‌ترین پروژه در هر ساعت کار: {best['name']}."
    head = ("<tr><th>پروژه</th><th>" + ("از ظرفیت" if pctc else vw) + "</th><th>ساعت کار</th><th>در هر ساعت کار</th><th>هر نشست (شمار)</th>"
            "<th>هر پاسخ (دلار)</th><th>زیرعامل</th><th>خواندن از حافظهٔ نهان</th><th>خطای ابزار</th><th>سطرهای تغییر</th><th>روزهای فعال</th></tr>")
    return (f'<section id="pstyle"><h2>شیوهٔ کار هر پروژه</h2><p class="lede">{esc(lede)}</p>'
            f'<div class="inner"><table class="cst"><thead>{head}</thead><tbody>{trs}</tbody></table></div></section>')


def _phours_html(D, C, pc, pctc, F, TZ):
    H = C.get("hours") or {}
    if not H:
        return ""
    k = "pct" if pctc else "usd"
    cells = '<span></span>' + "".join(f'<span class="hh{" alt" if i % 3 else ""}">{hlab(i)}</span>' for i in range(24))
    for n, h in list(H.items())[:10]:
        v = h[k] or h["usd"]
        tot = sum(v) or 1
        mx = max(v) or 1
        c = _slot(n, pc, D)
        peak = sorted(range(24), key=lambda i: -v[i])[:3]
        cells += (f'<span class="hn" data-tip="{esc(n + "\nپرکارترین ساعت‌ها: " + "، ".join(hlab(i) + ":۰۰" for i in sorted(peak) if v[i] > 0))}">'
                  f'<span class="dot {c}"></span><bdi class="lat">{esc(n)}</bdi></span>')
        for i, x in enumerate(v):
            tip = f"{n} · {hlab(i)}:۰۰ تا {hlab((i + 1) % 24)}:۰۰\n{F(x)}\n{share(x / tot)} از مصرف این پروژه"
            cells += f'<span class="hc h{heat_level(x, mx)}" data-tip="{esc(tip)}"></span>'
    leg = ('<div class="legend hlg"><span>کم</span>' + "".join(f'<i class="h{i}"></i>' for i in range(6)) + '<span>زیاد، نسبت به پرمصرف‌ترین ساعت همان پروژه</span></div>')
    lede = (f"هر ردیف یک پروژه است و هر خانه یک ساعت از شبانه‌روز ({TZ}). هر ردیف جدا سنجیده می‌شود: تیره‌ترین خانه پرمصرف‌ترین ساعت همان پروژه است. "
            "پس این نمودار الگوی ساعت‌های کار هر پروژه را نشان می‌دهد، نه اندازهٔ مصرف آن را.")
    return f'<section id="phours"><h2>ساعت‌های کار هر پروژه</h2><p class="lede">{esc(lede)}</p><div class="phm">{cells}</div>{leg}</section>'


def _mtime_html(D, C, pc, pctc, F, limit=6):
    """«مدل‌های هر پروژه در طول زمان» (2026-10-07, in the models tab): for each project a row of columns, one per 6 hours,
    day or 7 days (`model_time` picks by the span's length). A column's height is that stretch's usage against the
    project's busiest column, so a quiet stretch looks quiet; its colours are the models' shares of it. Under each row, the
    largest change of a model's share between the first and the second half of the columns so far."""
    MT = C.get("model_time") or {}
    rows_d = [r for r in MT.get("projects") or [] if r.get("models")]
    if not rows_d or not MT.get("buckets"):
        return ""
    # only the projects that used at least 1 % of the capacity (of the usage without a rate) get a row; the rest are named
    # in the lede (2026-10-13, row 18 of the site plan: a row of two short columns took a whole row's room)
    usd_of = {r["name"]: sum(sum(v) for v in r["models"].values()) for r in rows_d}
    all_usd = sum(usd_of.values()) or 1
    big = [r for r in rows_d if (sum(r["pct"]) >= 1 if pctc and r.get("pct") else usd_of[r["name"]] / all_usd >= 0.01)]
    small = [r["name"] for r in rows_d if r not in big]
    rows_d = big or rows_d[:1]
    small = [n for n in small if n not in {r["name"] for r in rows_d}]
    B = [(T(b["start"]), T(b["end"]), b["future"]) for b in MT["buckets"]]
    n, step = len(B), MT.get("step_hours", 24)
    unit = {6: "چند ساعت", 24: "روز", 168: "هفت روز"}[step]
    mlist = D.get("models") or []
    old = {m["model"]: bool(m.get("superseded_by")) for m in mlist}
    order = {m["model"]: i for i, m in enumerate(mlist)}  # one stacking order for every column: the period's largest model at the bottom

    def hm(t):
        return f"{t.hour:02d}:{t.minute:02d}".translate(FA)

    def when(i):
        a, b, _ = B[i]
        if step == 6:
            return f"{jfull(a)}، {hm(a)} تا {hm(b) if b.hour or b.minute else '۲۴:۰۰'}"
        return f"{jdm(a)} تا {jdm(b - dt.timedelta(minutes=1))}" if step == 168 else jfull(a)

    used = set()

    def build(n):  # the rows and the time axis over the first n columns
        # the time axis: day numbers, with the month on the first label and wherever the month changes; with 6-hour columns one
        # label per day, centred under that day's columns
        if step == 6:
            groups = []
            for i in range(n):
                if groups and B[i][0].date() == B[groups[-1][0]][0].date():
                    groups[-1][1] += 1
                else:
                    groups.append([i, 1])
        else:
            every = 1 if n <= 16 else 2 if n <= 32 else max(2, math.ceil(n / 14))
            groups = [[i, 1] for i in range(n)]
        xl, shown, lastm = [], 0, None
        for i, k in groups:
            t0 = B[i][0]
            if (step != 6 and i % every) or (step == 6 and i == 0 and k < 2 and len(groups) > 1):  # a day cut to one column: no room for its name
                xl.append(f'<span class="alt" style="flex:{k} {k} 0"></span>')
                continue
            y, m, d = g2j(t0.year, t0.month, t0.day)
            txt = jdm(t0) if (m != lastm or step == 168) else fa(d, 0, False)
            lastm = m
            xl.append(f'<span class="{"alt2" if shown % 2 and len(groups) > 12 else ""}" style="flex:{k} {k} 0">{txt}</span>')
            shown += 1
        body = ""
        for r in rows_d[:limit]:
            nm = r["name"]
            mods = sorted(r["models"].items(), key=lambda kv: order.get(kv[0], 99))
            tot_usd = [sum(v[i] for _, v in mods) for i in range(n)]
            tot = r["pct"] if pctc and r.get("pct") else tot_usd
            mx = max(tot) or 1
            cols = ""
            for i in range(n):
                d0 = " d0" if step == 6 and i and B[i][0].hour == 0 and B[i][0].minute == 0 else ""  # a wider gap between days
                if B[i][2]:
                    cols += f'<span class="mtk fut{d0}" data-tip="{esc(nm + " · " + when(i) + "\nهنوز نیامده")}"></span>'
                    continue
                if tot_usd[i] <= 0:
                    cols += f'<span class="mtk{d0}" data-tip="{esc(nm + " · " + when(i) + "\nبی‌مصرف")}"></span>'
                    continue
                segs, parts = "", []
                for m, v in mods:
                    if v[i] <= 0:
                        continue
                    used.add(m)
                    sh = v[i] / tot_usd[i]
                    parts.append((sh, m))
                    segs += (f'<i class="{mcls(m, old.get(m))}" style="flex:{sh:.4f} 1 0" '
                             f'data-tip="{esc(f"{nm} · {when(i)}\n{m}: {share(sh)}\n{usdv(v[i])}")}"></i>')
                top = "\n".join(f"{m}: {share(sh)}" for sh, m in sorted(parts, reverse=True)[:3])
                h = max(tot[i] / mx * 100, 3)
                cols += (f'<span class="mtk{d0}" data-tip="{esc(f"{nm} · {when(i)}\nمجموع: {F(tot[i])}\n{top}")}">'
                         f'<span class="mtb" style="height:{h:.1f}%">{segs}</span></span>')
            # the largest change of a model's share between the first and the second half of the columns so far
            past = [i for i in range(n) if not B[i][2]]
            note = ""
            if len(past) >= 4:
                h1, h2 = past[:len(past) // 2], past[len(past) // 2:]
                s1, s2 = sum(tot_usd[i] for i in h1), sum(tot_usd[i] for i in h2)
                if s1 > 0 and s2 > 0:
                    best = None
                    for m, v in mods:
                        a1, a2 = sum(v[i] for i in h1) / s1, sum(v[i] for i in h2) / s2
                        if best is None or abs(a2 - a1) > abs(best[2] - best[1]):
                            best = (m, a1, a2)
                    m, a1, a2 = best
                    span = "روزهای گذشتهٔ این بازه" if any(b[2] for b in B) else "این بازه"
                    if abs(a2 - a1) >= 0.1:
                        note = (f'<div class="mtn">سهم <bdi class="lat">{esc(m)}</bdi> در نیمهٔ نخست {span} {share(a1)} بود و در نیمهٔ دوم '
                                f'{"به " + share(a2) + " رسید" if a2 > a1 else "به " + share(a2) + " کاهش یافت"}.</div>')
                    else:
                        note = f'<div class="mtn">سهم مدل‌ها در نیمهٔ نخست و دوم {span} کمابیش یکسان مانده است.</div>'
            c = _slot(nm, pc, D)
            body += (f'<div class="mtr"><div class="mtl"><span class="nm"><span class="dot {c}"></span><bdi class="lat">{esc(nm)}</bdi></span>'
                     f'<span class="mtt">کل {F(sum(tot))}</span><span class="mtt">بلندترین ستون {F(mx)}</span></div><div class="mtg">{cols}</div>{note}</div>')
        body += f'<div class="mtr" style="border-top:0;padding-top:0"><span></span><div class="mtx">{"".join(xl)}</div></div>'
        return body
    k = sum(1 for b in B if not b[2])  # the columns that have come; at least a quarter of the span, as in the days chart
    lz = 0 < k < n
    body = lcz_pair(build(n), build(max(k, math.ceil(n / 4)))) if lz else build(n)
    lg = legend_html([(mcls(m["model"], old.get(m["model"])), f'<bdi class="lat">{esc(m["model"])}</bdi>') for m in mlist if m["model"] in used])
    more = len(rows_d) - limit
    each = {6: "شش ساعت", 24: "یک روز", 168: "هفت روز"}[step]
    lede = (f"هر ردیف یک پروژه است و هر ستون {each} از این بازه؛ رنگ‌های هر ستون سهم هر مدل از مصرف همان {unit} است. "
            "بلندی ستون مصرف آن را نسبت به پرمصرف‌ترین ستون همان پروژه نشان می‌دهد، پس هر ردیف مقیاس خودش را دارد و ستون کم‌مصرف کوتاه‌تر است. "
            "رنگ هر مدل از خانوادهٔ آن می‌آید و نسخهٔ قدیمی‌تر هاشورخورده است."
            + (f" {fa(more)} پروژهٔ کم‌مصرف‌تر نیامده است." if more > 0 else "")
            + (f" {'، '.join(small)} در این بازه کمتر از ۱٪ {'ظرفیت' if pctc else 'مصرف'} را داشته‌اند و ردیفی ندارند." if small else ""))
    return f'<section id="mtime">{sec_head("مدل‌های هر پروژه در طول زمان", LCZ_BAR if lz else "")}<p class="lede">{esc(lede)}</p>{lg}{body}</section>'


def render_monthly_html(D):
    g = _mmake(D)
    SB, tot, projects, models, pc = g["SB"], g["tot"], g["projects"], g["models"], g["pc"]

    def tile(label, value, sub):
        return f'<div class="tile"><div class="tl">{label}</div><div class="tv">{value}</div><div class="ts">{sub}</div></div>'
    tiles = ""  # the usage, the capacity and what is left are in the window bar (2026-10-13, row 10 of the site plan)
    PP = g["PP"]
    if PP and PP.get("pct_points") is not None and tot.get("pct_points") is not None:
        ch = tot["pct_points"] - PP["pct_points"]
        tiles += tile(f"{g['plabel']} قبل", P(PP["pct_points"], 1), ("این بازه " + ("+" if ch >= 0 else "−") + P(abs(ch), 1) + (" تا اکنون" if g["partial"] else "")))
    tiles += (tile("هزینهٔ مصرف‌شده", usd2(tot["cost_usd"]), f"{fa(tot['responses'])} پاسخ، {fa(tot['sessions'])} نشست") if REAL()
              else tile("ارزش معادل API", usd(tot["cost_usd"]), f"{fa(tot['responses'])} پاسخ، {fa(tot['sessions'])} نشست"))
    # the subscription's tiles go to the method tab, as on the weekly page (row 7)
    ctl = ""
    if SB.get("period_cost_usd") is not None:
        ctl += tile(f"هزینهٔ واقعی این {g['plabel']}", usd2(SB["period_cost_usd"]), g["plan_txt"])
        if SB.get("unused_usd") is not None:
            ctl += tile("مانده از ظرفیت" if g["partial"] else "مصرف‌نشده", usd2(SB["unused_usd"]),
                        f"{fa(SB['unused_pct'], 1)}٪ ظرفیت ({fa(SB['unused_pct'] * g['cap'] / 10000, 2)} هفته)" + ("، تا پایان بازه" if g["partial"] else ""))
        if SB.get("value_multiple"):
            ctl += tile("ارزش معادل API", usd(SB["api_value_usd"]), f"{fa(SB['value_multiple'])} برابر هزینهٔ واقعی")
    csec = (f'<section id="cost"><h2>هزینهٔ واقعی</h2><p class="lede">{esc(g["cost_txt"])}</p><div class="tiles">{ctl}</div></section>'
            if ctl else "")
    unit_pct = g["weeks_eq"] is not None
    pfull = {p["name"]: p.get("prev_pct_points") if unit_pct else p.get("prev_cost_usd") for p in projects + (D.get("idle_projects") or [])}
    ctx = {"cur": f"این {g['plabel']}", "prev": f"{g['plabel']} قبل", "pend": T(D["period"]["end"]), "TZ": g["TZ"],
           "prev_full": {k: v for k, v in pfull.items() if v is not None}}
    # one section «سهم پروژه‌ها» (2026-10-13, row 11 of the site plan), the models with their toggle (row 16), and the
    # weeks of the period as a table under «هفته‌های اخیر» (row 19)
    proj = pshare_html(D, pc, unit_pct, ctx, f'<p class="note">{esc(g["prev_txt"])}</p>' if g["prev_txt"] else "")
    wrows = "".join("<tr>" + "".join(f'<td{" class=n" if i in (1, 2, 3) else ""}>{c}</td>' for i, c in enumerate(r)) + "</tr>" for r in _mweeks_rows(D))
    wtable = (f'<details><summary>جدول هفته‌های این بازه</summary><p class="note">هفته‌ها همان پنجره‌های سقف هفتگی Claude‌اند؛ هفتهٔ اول و آخر ممکن است فقط بخشی در این بازه باشند. '
              f'درصد هر هفته از ظرفیت همان هفته است: یک سقف هفتگی، و یک سقف دیگر برای هر بازنشانی رایگانی که در آن به کار رفته است.</p>'
              f'<div class="inner"><table><thead><tr><th>هفته</th><th>از ظرفیت آن هفته</th><th>{VAL()}</th><th>ضریب (هر ۱٪ سقف هفتگی)</th><th>منبع ضریب</th><th>بازنشانی رایگان میانهٔ هفته</th></tr></thead>'
              f'<tbody>{wrows}</tbody></table></div></details>') if wrows else ""
    weeks = weeks_html(D, pc, unit_pct, ctx, wtable)
    msec = models_section_html(D, models, projects, pc, None, g["SYSV"], unit_pct)
    pmsec = CMP_CSS + compare_html(D, pc, unit_pct, ctx)
    toks = tokens_html(D.get("tokens_breakdown"), None, pc, projects, models, g["SYSV"])
    dsec = _days_html(D, g, unit_pct)
    hsec = _hours_html(D, g, unit_pct)
    ssec = _sessions_html(D, g, unit_pct)
    method = "".join(f"<li><b>{esc(k)}.</b> {esc(v)}</li>" for k, v in g["METHOD"])
    files = "".join(f'<tr><td><a class="lat" dir="ltr" href="{esc(quote(n))}">{esc(n)}</a></td></tr>' for n in (D.get("files") or []))
    fsec = "" if D.get("served") or not files else f'<section id="files"><h2>فایل‌های تولیدشده</h2><table><tbody>{files}</tbody></table></section>'
    notes = "".join(f'<p class="note">{esc(n)}</p>' for n in g["notes"])
    css = re.search(r"<style>.*?</style>", TEMPLATE, re.S).group(0)
    js = re.search(r'var tip=document.getElementById\("tip"\);.*?document.addEventListener\("scroll",hideTip,\{passive:true\}\);', TEMPLATE, re.S).group(0)
    extra_css = ("<style>.dchart{display:flex;direction:ltr;align-items:flex-end;gap:2px;height:180px;margin:8px 0 22px;border-bottom:1px solid var(--axis)}"
                 ".dcol{flex:1;min-width:0;height:100%;position:relative;display:flex;align-items:flex-end}.dst{display:flex;flex-direction:column-reverse;width:100%;height:100%;gap:1px}"
                 ".dst i{display:block;width:100%}.dst i.bar{background:var(--bar)}.dst i.fi{background:var(--ink)}.dchart.hchart{height:150px}"
                 ".dcol.fut{border-bottom:2px dashed var(--grid)}.dl{position:absolute;top:100%;left:0;font-size:.7rem;color:var(--muted);white-space:nowrap}"
                 ".hgrid{display:grid;grid-template-columns:auto repeat(24,minmax(0,1fr));gap:2px;direction:ltr;margin:8px 0 4px;align-items:center}"
                 ".hgrid .hh{font-size:.68rem;color:var(--muted);text-align:center;overflow:visible;white-space:nowrap}"
                 ".hgrid .hl{font-size:.72rem;color:var(--ink2);white-space:nowrap;padding-right:6px;text-align:right;direction:rtl}.hgrid .hl b{font-weight:400}.hgrid .ln{display:none}"
                 ".hgrid .hc{display:block;height:20px;border-radius:2px}.hc.h0{background:var(--h0)}.hc.h1{background:var(--h1)}.hc.h2{background:var(--h2)}"
                 ".hc.h3{background:var(--h3)}.hc.h4{background:var(--h4)}.hc.h5{background:var(--h5)}"
                 ".hgrid .hl.tot b{font-weight:700;color:var(--ink)}.hgrid .hsp{grid-column:1/-1;height:4px}.dcol.part .dst{opacity:.45}"
                 "@media (max-width:560px){.hgrid .lw{display:none}.hgrid .ln{display:inline}.hgrid .hc{height:16px}}</style>" + EFF_CSS)
    return f'''<!doctype html>
<html lang="fa" dir="rtl">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="light dark">
<title>{esc(g["TITLE"])} | {SITE_NAME}</title>{css}{extra_css}</head>
<body><div class="wrap">
<header><p class="brand">{SITE_ICON}<span>{SITE_NAME}</span></p><h1>{esc(g["TITLE"])}</h1><p class="sub">{g["head_sub"]}</p>{xlinks_html(D, "report")}</header>
{g["wbar"]}
{verdict_line("info", g["vline"], bool(g["who"]))}
{_cur_window_html(D)}
{money_html(D)}{capacity_html(D)}{hidden_html(D)}
<section id="status"><h2>خلاصه</h2><div class="tiles two">{tiles}</div>{notes}</section>
{problems_box_html(D, None)}
{weeks}{proj}{msec}{pmsec}{toks}{dsec}{hsec}{ssec}{csec}
<section id="method"><h2>این عددها چگونه ساخته می‌شوند</h2><ul class="method">{method}</ul></section>
{fsec}
</div><div id="tip"></div>
<script>(function(){{"use strict";{js}}})();</script>{COPY_JS}
</body></html>
'''


# ================================================================= efficiency: the problems box and the efficiency page (2026-10-06)
EFF_CSS = """<style>
.callout.pbox{border-inline-start-color:var(--s1);background:var(--surface)}
.pbox>p.lede{color:var(--ink2);font-size:.88rem;margin:0 0 4px}
ol.probs{margin:6px 0 0;padding:0;list-style:none}
ol.probs>li{padding:10px 0;border-top:1px solid var(--grid)}
ol.probs>li>p{margin:0 0 6px;color:var(--ink2);font-size:.9rem}
ol.probs>li>p b{color:var(--ink)}
.pbox.short ol.probs>li{padding:7px 0}.pbox.short ol.probs>li>p{margin:0}
.pbox.short ol.probs b{display:block}.pbox.short .pe{display:block;font-size:.86rem;color:var(--ink2)}
.pact{display:flex;flex-wrap:wrap;gap:6px 14px;align-items:flex-start}
button.cp{font:inherit;font-size:.8rem;line-height:1.6;padding:3px 12px;border-radius:6px;border:1px solid var(--s1);background:transparent;color:var(--ink);cursor:pointer;white-space:nowrap}
button.cp:hover{background:var(--s1);color:#fff}button.cp.done{border-color:var(--s3);background:var(--s3);color:#fff}
.pact details{margin:0;flex:1;min-width:14em}.pact summary{font-size:.8rem}
.pact pre{white-space:pre-wrap;overflow-wrap:anywhere;direction:ltr;text-align:left;font:12px/1.6 Consolas,"Cascadia Mono",monospace;color:var(--ink);
 background:var(--page);border:1px solid var(--border);border-radius:6px;padding:8px 10px;margin:6px 0 0;max-height:18em;overflow:auto}
.xlinks{margin:-10px 0 16px;font-size:.88rem}.xlinks a{color:var(--s1);font-weight:600;text-decoration:none}.xlinks a:hover{text-decoration:underline}
.pfoot{font-size:.8rem;color:var(--muted);margin:8px 0 0}.pfoot a{color:var(--s1);font-weight:600}
.k1{background:var(--h4)}.k2{background:var(--h2)}
table.et td small,table.et td .d{display:block;color:var(--muted);font-size:.76rem;line-height:1.5}
table.et td{line-height:1.5}table.et td small{text-align:right}
.mn.rt{direction:rtl}
.tiles.six{grid-template-columns:repeat(3,1fr)}
</style>"""

COPY_JS = r"""<script>(function(){document.querySelectorAll("button.cp").forEach(function(b){b.addEventListener("click",function(){
var t=document.getElementById(b.getAttribute("data-for")).textContent,o=b.getAttribute("data-label")||b.textContent;
function ok(){b.textContent="کپی شد";b.classList.add("done");setTimeout(function(){b.textContent=o;b.classList.remove("done")},1800)}
function fb(){var a=document.createElement("textarea");a.value=t;a.setAttribute("readonly","");a.style.position="fixed";a.style.opacity="0";document.body.appendChild(a);a.select();
try{document.execCommand("copy");ok()}catch(e){}document.body.removeChild(a)}
if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(ok,fb)}else{fb()}})})})();</script>"""

KIND_TITLE = {"old_model": "مدل قدیمی", "inherited_agents": "زیرعامل‌هایی که مدل گران را به ارث برده‌اند",
              "long_context": "زمینهٔ بلند در نشست‌های اصلی", "cache_rebuilds": "ساخت دوبارهٔ حافظهٔ نهان پس از مکث", "tool_errors": "خطای ابزارها"}
EFFORT_FA = {"low": "کم (low)", "medium": "متوسط (medium)", "high": "زیاد (high)", "xhigh": "خیلی زیاد (xhigh)", "max": "بیشینه (max)", "None": "ثبت‌نشده", None: "ثبت‌نشده"}


def L(x):
    return f'<bdi class="lat">{esc(x)}</bdi>'


def amt(pct, usd_):
    """'۴۵٫۹ درصد از ظرفیت هفته (۲۱ دلار)', or only the dollars when there is no weight."""
    if pct is not None:
        return f"{fa(pct, 1)} درصد از ظرفیت {CW()} ({usdv(usd_)})"
    return usdv(usd_)


def ktok(n):
    """A round threshold in thousands: '۳۰۰ هزار'."""
    return f"{fa(n / 1000)} هزار" if n >= 1000 else fa(n)


def ctx_label(lo, hi):
    if not lo:
        return f"زیر {fa(hi / 1000)} هزار توکن"
    if hi is None:
        return f"بیش از {fa(lo / 1000)} هزار توکن"
    return f"{fa(lo / 1000)} تا {fa(hi / 1000)} هزار توکن"


def problem_html(p, E):
    """One problem as HTML: its Persian description from the numbers (names isolated as Latin)."""
    k = p["kind"]
    th = (E.get("thresholds") or {})
    if k == "old_model":
        cl = []
        if p.get("inherited_runs"):
            cl.append(f"{fa(p['inherited_runs'])} زیرعامل که مدلی تعیین نکرده و مدل نشست اصلی را به ارث برده‌اند")
        if p.get("asked_runs"):
            cl.append(f"{fa(p['asked_runs'])} زیرعامل که با نام کوتاه مدل همین نسخه را گرفته‌اند")
        clause = f"، از جمله پاسخ‌های {' و '.join(cl)}" if cl else ""
        return (f"{fa(p['responses'])} پاسخ با مدل {L(p['model'])} اجرا شده است{clause}. اگر همین کار با جانشین آن، {L(p['successor'])}، "
                f"انجام می‌شد، حدود {amt(p.get('saving_pct_points'), p['saving_usd'])} کمتر مصرف می‌کرد.")
    if k == "inherited_agents":
        t = (f"{fa(p['runs'])} اجرای زیرعامل مدلی تعیین نکرده و مدل نشست اصلی ({' و '.join(L(m) for m in p['models'])}) را به ارث برده‌اند. "
             f"این اجراها {amt(p.get('pct_points'), p['cost_usd'])} مصرف کرده‌اند، یعنی {PR(p['project_share'])} مصرف این پروژه.")
        if p.get("cheap_model") and p.get("saving_usd"):
            t += (f" اگر همین کار با {L(p['cheap_model'])} انجام می‌شد و شمار توکن‌ها تغییر نمی‌کرد، حدود "
                  f"{amt(p.get('saving_pct_points'), p['saving_usd'])} کمتر مصرف می‌شد.")
        return t
    if k == "long_context":
        lt = th.get("long_context_tokens", 300000)
        return (f"{PR(p['long_share'])} مصرف نشست‌های اصلی، یعنی {amt(p.get('pct_points'), p['cost_usd'])}، از پاسخ‌هایی بوده که زمینه‌شان بیش از "
                f"{ktok(lt)} توکن بوده است. میانهٔ زمینهٔ هر پاسخ {tok(p['median_context'])} توکن و بزرگ‌ترین آن {tok(p['max_context'])} توکن بود. "
                "هر پاسخ کل زمینه را دوباره می‌خواند، پس نشست طولانی هر نوبت را گران‌تر می‌کند.")
    if k == "cache_rebuilds":
        return (f"{fa(p['count'])} بار پس از مکثی بیش از ۵ دقیقه میان دو فراخوانی مدل، بیشتر زمینه دوباره در حافظهٔ نهان نوشته شد. "
                f"این نوشتن‌ها {amt(p.get('pct_points'), p['cost_usd'])} مصرف کردند، یعنی {PR(p['project_share'])} مصرف این پروژه؛ "
                f"{fa(p['sub_count'])} مورد آن در زیرعامل‌ها بود.")
    if k == "tool_errors":
        tl = "، ".join(f"{L(t['name'] or '?')} ({fa(t['errors'])})" for t in p.get("tools") or [])
        return (f"{fa(p['errors'])} فراخوانی از {fa(p['calls'])} فراخوانی ابزار ({PR(p['error_rate'], 1)}) خطا برگرداند"
                + (f"؛ بیشترین خطاها در {tl}" if tl else "") + ". هر فراخوانی ناموفق یک نوبت کامل مدل را روی کل زمینه هزینه می‌کند.")
    return ""


def problem_public_html(p):
    k, n = p["kind"], fa(p["projects"])
    if k == "old_model":
        return (f"در {n} پروژه بخشی از کار با مدل قدیمی ({' و '.join(L(m) for m in p.get('models') or [])}) انجام شده است؛ "
                f"با مدل جانشین حدود {amt(p.get('saving_pct_points'), p.get('saving_usd') or 0)} کمتر مصرف می‌شد.")
    if k == "inherited_agents":
        return (f"در {n} پروژه، {fa(p.get('runs') or 0)} اجرای زیرعامل مدل گران نشست اصلی را به ارث برده‌اند و "
                f"{amt(p.get('pct_points'), p.get('cost_usd') or 0)} مصرف کرده‌اند.")
    if k == "long_context":
        return f"در {n} پروژه بخش بزرگی از مصرف نشست‌های اصلی، یعنی {amt(p.get('pct_points'), p.get('cost_usd') or 0)}، از پاسخ‌هایی با زمینهٔ بسیار بلند بوده است."
    if k == "cache_rebuilds":
        return f"در {n} پروژه، {fa(p.get('count') or 0)} بار حافظهٔ نهان پس از مکث از نو ساخته شد و {amt(p.get('pct_points'), p.get('cost_usd') or 0)} مصرف کرد."
    if k == "tool_errors":
        return f"در {n} پروژه نرخ خطای ابزارها بالا بوده است ({fa(p.get('errors') or 0)} خطا در {fa(p.get('calls') or 0)} فراخوانی)."
    return ""


KIND_TAB = {"old_model": "models", "inherited_agents": "sessions", "long_context": "efficiency", "cache_rebuilds": "efficiency", "tool_errors": "efficiency"}


def problem_effect(p):
    """One problem's size in a few words, for the short box of the summary tab: «۱۳٫۹ درصد از ظرفیت هفته (۱۷ دلار)»."""
    k = p["kind"]
    if k == "tool_errors":
        return f"{fa(p.get('errors') or 0)} خطا در {fa(p.get('calls') or 0)} فراخوانی ابزار ({PR(p.get('error_rate') or 0, 1)})" if p.get("error_rate") is not None \
            else f"{fa(p.get('errors') or 0)} خطا در {fa(p.get('calls') or 0)} فراخوانی ابزار"
    if k == "old_model":
        return "با مدل جانشین " + amt(p.get("saving_pct_points"), p.get("saving_usd") or 0) + " کمتر"
    if k == "inherited_agents" and p.get("saving_usd"):
        return amt(p.get("pct_points"), p.get("cost_usd") or 0) + "؛ با مدل ارزان‌تر " + amt(p.get("saving_pct_points"), p["saving_usd"]) + " کمتر"
    return amt(p.get("pct_points"), p.get("cost_usd") or 0)


def problems_list_html(D, limit=None, prefix="p", start=0, tab_links=False, here=None):
    E = D.get("efficiency") or {}
    probs = (E.get("problems") or [])[start:]
    sysv = D.get("view") == "system"
    shown = probs[:limit] if limit else probs
    lis = ""
    for j, p in enumerate(shown):
        i = start + j
        tl = ""
        if tab_links and KIND_TAB.get(p["kind"]) and KIND_TAB[p["kind"]] != here:
            t = KIND_TAB[p["kind"]]
            tl = f' <a class="tlink" href="#tab-{t}">زبانهٔ «{TAB_TITLE[t]}» ←</a>'
        if sysv or "prompt" not in p:
            lis += f'<li><p><b>{KIND_TITLE.get(p["kind"], p["kind"])}.</b> {problem_public_html(p)}{tl}</p></li>'
            continue
        pid = f"{prefix}{i}"
        lis += (f'<li><p><b>{KIND_TITLE.get(p["kind"], p["kind"])}، {L(p["project"])}.</b> {problem_html(p, E)}{tl}</p>'
                f'<div class="pact"><button type="button" class="cp" data-for="{pid}" data-label="کپی دستور برای Claude Code">کپی دستور برای Claude Code</button>'
                f'<details><summary>متن دستور (انگلیسی)</summary><pre id="{pid}" dir="ltr">{esc(p["prompt"])}</pre></details></div></li>')
    return f'<ol class="probs" start="{start + 1}">{lis}</ol>', len(probs) - len(shown)


def eff_link(D):
    ln = D.get("links") or {}
    return ln.get("efficiency")


def hidden_html(D):
    """The note that some usage was left out of the page (usage_engine.hidden_block): the central report leaves out the
    projects a system marked as unrelated. The limit, the estimate and the forecast still count them: the limit is the
    account's. Its text is wrapped in <!--keep--> so the central server's wording swap (پروژه → سیستم) leaves it alone."""
    H = D.get("hidden")
    weekly = D.get("kind") not in ("monthly", "period")
    if D.get("only_projects"):
        return projects_only_html(D, H, D["only_projects"], weekly)
    if not H:
        return ""
    only = (D.get("central") or {}).get("only")
    if only:
        return only_html(D, H, only, weekly)
    who = []
    for p in H.get("projects") or []:
        if p.get("system"):
            who.append(f"پروژه‌های غیرمرتبط سیستم «{p['system']}»")
        else:
            who.append(f"پروژهٔ «{p['name']}»")
    amount = (f"{fa(H['pct_points'], 1)} درصد از ظرفیت این {CW()}، با {VAL()} {usd(H['cost_usd'])}" if H.get("pct_points") is not None
              else f"{VAL()} {usd(H['cost_usd'])}")
    body = (f"مصرف {'، '.join(who)} در این گزارش شمرده نشده است: {amount}، یعنی {fa(H['share_of_cost'] * 100, 1)}٪ از کل مصرف این "
            f"{'پنجره' if weekly else 'بازه'}. ")
    if weekly:
        body += ("عدد رسمی، برآورد کنونی و پیش‌بینی همچنان همهٔ مصرف حساب را نشان می‌دهند، چون سقف هفتگی برای کل حساب است. "
                 "برای همین جمع سهم سیستم‌ها از برآورد کنونی کمتر است.")
    else:
        body += "سهم‌ها، روزها و ساعت‌ها بی‌این مصرف حساب شده‌اند."
    return (f'<div class="callout hidden-note" role="note"><!--keep--><p class="vl">کنار گذاشته</p>'
            f'<h2>بخشی از مصرف کنار گذاشته شده است</h2><p>{esc(body)}</p><!--/keep--></div>')


def and_list(xs):
    return xs[0] if len(xs) == 1 else "، ".join(xs[:-1]) + " و " + xs[-1]


def projects_only_html(D, H, op, weekly):
    """The page limited to one or more chosen projects (the viewers' «پروژه‌ها» picker, 2026-10-10): what it shows and what
    stays the account's. `op` are their names (None each in the system view, which names no project)."""
    only = (D.get("central") or {}).get("only")
    q = [f"«{n}»" for n in op if n]
    one = len(op) == 1
    if q and len(q) <= 3:
        title = ("این گزارش فقط پروژهٔ " if one else "این گزارش فقط پروژه‌های ") + and_list(q)
    else:
        title = "این گزارش فقط یک پروژهٔ انتخابی" if one else f"این گزارش فقط {fa(len(op))} پروژهٔ انتخابی"
    title += (f" از سیستم «{only}»" if only else "") + " است"
    body = f"روزها، ساعت‌ها، مدل‌ها، نشست‌ها، ابزارها و سهم‌ها فقط مصرف {'این پروژه' if one else 'این پروژه‌ها'} را نشان می‌دهند. "
    if len(q) > 3:
        body += f"پروژه‌های انتخابی: {and_list(q)}. "
    span = "پنجره" if weekly else "بازه"
    if H and H.get("cost_usd"):
        amount = (f"{fa(H['pct_points'], 1)} درصد از ظرفیت این {CW()}، با {VAL()} {usd(H['cost_usd'])}" if H.get("pct_points") is not None
                  else f"{VAL()} {usd(H['cost_usd'])}")
        body += (f"مصرف پروژه‌های دیگر در این صفحه شمرده نشده است: {amount}، یعنی {fa(H['share_of_cost'] * 100, 1)}٪ "
                 f"از کل مصرف این {span}. ")
    else:
        body += f"در این {span} پروژهٔ دیگری مصرف نداشته است. "
    if weekly:
        body += "سقف هفتگی، عدد رسمی، برآورد کنونی و پیش‌بینی همچنان مال کل حساب‌اند، چون سقف برای همهٔ پروژه‌ها یکی است."
    else:
        body += (f"عدد بزرگ بالای صفحه سهم {'همین پروژه' if one else 'همین پروژه‌ها'} از ظرفیت کل حساب در این بازه است. "
                 "درصدها از ضریب تبدیل هر پنجرهٔ هفتگی ساخته شده‌اند، که از مصرف همهٔ پروژه‌ها به دست می‌آید، چون سقف برای همه یکی است.")
    return (f'<div class="callout hidden-note" role="note"><!--keep--><p class="vl">{"پروژهٔ انتخابی" if one else "پروژه‌های انتخابی"}</p>'
            f'<h2>{esc(title)}</h2><p>{esc(body)}</p><!--/keep--></div>')


def only_html(D, H, only, weekly):
    """The central report limited to one system (suggestion 5, 2026-10-07): what the page shows and what stays the account's."""
    others = [p for p in H.get("projects") or [] if not p.get("unrelated")]
    amount = (f"{fa(H['pct_points'], 1)} درصد از ظرفیت این {CW()}، با {VAL()} {usd(H['cost_usd'])}" if H.get("pct_points") is not None
              else f"{VAL()} {usd(H['cost_usd'])}")
    names = [f"«{p['system']}»" for p in others]
    who = ("سیستم " if len(names) == 1 else "سیستم‌های ") + (" و ".join(names) if len(names) < 3 else "، ".join(names[:-1]) + " و " + names[-1]) if names else ""
    if any(p.get("unrelated") for p in H.get("projects") or []):
        who = (who + " و " if who else "") + "پروژه‌های غیرمرتبط"
    who = who or "سیستم‌های دیگر"  # a viewer who sees one system is not told the others' names (2026-10-08)
    body = (f"روزها، ساعت‌ها، مدل‌ها، نشست‌ها، ابزارها و سهم‌ها فقط مصرف سیستم «{only}» را نشان می‌دهند. "
            f"مصرف {who} در این صفحه شمرده نشده است: {amount}، "
            f"یعنی {fa(H['share_of_cost'] * 100, 1)}٪ از کل مصرف این {'پنجره' if weekly else 'بازه'}. ")
    if weekly:
        body += "سقف هفتگی، عدد رسمی، برآورد کنونی و پیش‌بینی همچنان مال کل حساب‌اند، چون سقف برای همهٔ سیستم‌ها یکی است."
    else:
        body += ("عدد بزرگ بالای صفحه سهم همین سیستم از ظرفیت کل حساب در این بازه است. "
                 "درصدها از ضریب تبدیل هر پنجرهٔ هفتگی ساخته شده‌اند، که از مصرف همهٔ سیستم‌ها به دست می‌آید، چون سقف برای همهٔ سیستم‌ها یکی است.")
    return (f'<div class="callout hidden-note" role="note"><!--keep--><p class="vl">فقط یک سیستم</p>'
            f'<h2>این گزارش فقط سیستم «{esc(only)}» است</h2><p>{esc(body)}</p><!--/keep--></div>')


def problems_box_html(D, rate):
    """The box «چه چیزی را می‌شود بهتر کرد» of the summary tab; without efficiency data, the old-model callout as before.
    Since 2026-10-13 (rows 9 and 24 of the site plan) each problem is two lines here, its title and its size, and the whole
    text with the «copy» button is at the top of the efficiency tab (the section `problems` of _eff_secs)."""
    E = D.get("efficiency")
    if not E:
        return oldbox_html(old_rows(D), rate)
    probs = E.get("problems") or []
    if not probs:
        return ""
    sysv = D.get("view") == "system"
    lis = ""
    for p in probs[:4]:
        who = "" if sysv or not p.get("project") else f"، {L(p['project'])}"
        lis += f'<li><p><b>{KIND_TITLE.get(p["kind"], p["kind"])}{who}</b><span class="pe">{problem_effect(p)}</span></p></li>'
    more = f"و {fa(len(probs) - 4)} مورد دیگر. " if len(probs) > 4 else ""
    go = (f'{more}<a class="tlink" href="#tab-efficiency">شرح کامل هر مورد' + ("" if sysv else " و دستور رفع آن برای Claude Code")
          + f'، در زبانهٔ «{TAB_TITLE["efficiency"]}» ←</a>')
    return (f'<div class="callout pbox short" role="note"><p class="vl">پیشنهاد</p><h2>چه چیزی را می‌شود بهتر کرد</h2>'
            f'<ol class="probs">{lis}</ol><p class="pfoot">{go}</p></div>')


def xlinks_html(D, page):
    """Static pages: a link from the report to its efficiency page and back (the viewer has its own tabs)."""
    ln = D.get("links") or {}
    if D.get("served") or not ln:
        return ""
    if page == "efficiency" and ln.get("report"):
        return f'<p class="xlinks"><a href="{esc(ln["report"])}">→ گزارش مصرف همین بازه</a></p>'
    return ""


def _eff_frame(D):
    """Title, subtitle, window bar and time zone of the efficiency page, from the report the data belongs to."""
    if D.get("kind") in ("monthly", "period"):
        g = _mmake(D)
        base = "تحلیل کارایی " + g["ptitle"].replace("گزارش ", "")
        title = f"تحلیل کارایی {g['plabel']} مصرف Claude Code در سیستم {g['sysname']}" if g["SYSV"] else base
        if g["ptype"] == "shamsi_month" and not g["SYSV"]:
            title += f": {jmonth_name(g['ps'])}"
        if g["ptype"] == "day" and not g["SYSV"]:
            title += f": {jfullyear(g['ps'])}"
        return title, g["head_sub"], g["wbar"], g["TZ"], None
    g = _make(D)
    title = (f"تحلیل کارایی هفتگی مصرف Claude Code در سیستم {g['sysname']}" if g["SYSV"] else "تحلیل کارایی هفتگی مصرف Claude Code")
    sub = f'پنجرهٔ هفتگی اشتراک | تهیه‌شده {jfull(g["gen"])}، ساعت {hm(g["gen"])}'
    return title, sub, window_bar(g["ws"], g["we"], g["gen"], "پنجره", "مانده تا بازنشانی", g["TZ"], reset=g["RS_AT"],
                                  usage=week_usage(g, D)), g["TZ"], reset_lines(g)


def _tile(label, value, sub):
    return f'<div class="tile"><div class="tl">{label}</div><div class="tv">{value}</div><div class="ts">{sub}</div></div>'


def _table(head, rows, cls="et"):
    if not rows:
        return ""
    th = "".join(f"<th>{h}</th>" for h in head)
    return f'<div class="inner"><table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>'


def _vcell(pts, usd_):
    if pts is not None:
        return f'<td class="n">{P(pts, 1)}<small>{usd(usd_)}</small></td>'
    return f'<td class="n">{usd(usd_)}</td>'


def _re_id(h):
    m = re.match(r'<section[^>]*\bid="([^"]+)"', h)
    return m.group(1) if m else ""


def _eff_secs(D):
    """The efficiency sections as [(id, html)], with the frame and the two notes that belong above them."""
    E = D.get("efficiency") or {}
    sysv = D.get("view") == "system"
    title, sub, wbar, TZ, RL = _eff_frame(D)
    A, C, CM, CR, EF, SK, TL, AC = (E.get(k) or {} for k in ("agents", "context", "compactions", "cache_rebuilds", "effort", "skills", "tools", "activity"))
    th = E.get("thresholds") or {}
    has_pts = E.get("pct_points") is not None
    secs = []

    def _add(h):
        secs.append((_re_id(h), h))

    # ---- summary
    tiles = _tile("سهم زیرعامل‌ها", PR(A.get("share") or 0), f"{fa(A.get('runs') or 0)} اجرا، {amt(A.get('pct_points'), A.get('cost_usd') or 0)}")
    tiles += _tile(f"زمینهٔ بیش از {ktok(C.get('long_threshold') or 300000)} توکن", PR(C.get("long_share") or 0), "سهم این پاسخ‌ها از کل مصرف")
    tiles += _tile("ساخت دوبارهٔ حافظهٔ نهان", PR(CR.get("share") or 0), f"{fa(CR.get('count') or 0)} بار پس از مکثی بیش از ۵ دقیقه")
    tiles += _tile("ساعت کار فعال", f"{fa(AC.get('active_hours') or 0, 1)} ساعت",
                   (f"در هر ساعت {fa(AC['pct_per_hour'], 2)}٪ ظرفیت ({usd(AC['usd_per_hour'])})" if AC.get("pct_per_hour") is not None
                    else f"در هر ساعت {usdv(AC.get('usd_per_hour') or 0)}"))
    tiles += _tile("خطای ابزارها", PR(TL.get("error_rate") or 0, 1), f"{fa(TL.get('errors') or 0)} از {fa(TL.get('calls') or 0)} فراخوانی")
    tiles += _tile("فشرده‌سازی زمینه", f"{fa(CM.get('count') or 0)} بار", f"{fa(CM.get('manual') or 0)} دستی، {fa(CM.get('auto') or 0)} خودکار")
    dnote = rnote = ""
    df, ef = E.get("detail_from"), E.get("from")
    if df and ef and df > ef:
        dnote = (f'<p class="note">فراخوانی ابزارها، فشرده‌سازی‌ها و خطاهای اتصال از {jfullyear(T(df))} ثبت شده‌اند؛ '
                 "برای پیش از آن لاگی روی دیسک نمانده بود و آن بخش‌ها خالی‌اند.</p>")
    if RL:
        rnote = f'<p class="note reset">{esc(RL["share"])} عددهای این زبانه کل پنجره را در بر دارند.</p>'
    notes = dnote + rnote.replace("این زبانه", "این صفحه")
    _add(f'<section id="status"><h2>خلاصه</h2><p class="lede">این صفحه از همان لاگ‌های گزارش مصرف ساخته شده و نشان می‌دهد مصرف کجا رفته و کجا '
                f'می‌شود کمترش کرد. هر سهم، سهمی از مصرف همین بازه است.</p><div class="tiles six">{tiles}</div>{notes}</section>')

    # ---- problems
    probs = E.get("problems") or []
    if probs:
        lst, _ = problems_list_html(D, prefix="pe", tab_links=True, here="efficiency")
        lede = ("هر مورد از آستانه‌ای گذشته که در بخش «روش» آمده است و به ترتیب اندازه آمده‌اند." + (
            "" if sysv else " دکمهٔ هر مورد دستوری انگلیسی کپی می‌کند که می‌توانید در Claude Code همان پروژه بدهید تا علت را پیدا و رفع کند؛ "
                            "متن دستور هم زیر هر مورد باز می‌شود."))
        foot = "اندازهٔ موردها روی هم می‌افتد، پس جمع زدنشان درست نیست."
        if not sysv:
            foot += " اگر موردی عمدی است، نام پروژه (یا «پروژه/نوع مورد») را در report-settings.json زیر efficiency.ignore بنویسید."
        _add(f'<section id="problems"><h2>چه چیزی را می‌شود بهتر کرد</h2><p class="lede">{esc(lede)}</p>{lst}<p class="pfoot">{esc(foot)}</p></section>')
    else:
        _add('<section id="problems"><h2>چه چیزی را می‌شود بهتر کرد</h2><p class="lede">در این بازه موردی پیدا نشد که از آستانه‌های بخش «روش» بگذرد.</p></section>')

    # ---- agents
    if A.get("runs"):
        lede = (f"{fa(A['runs'])} اجرای زیرعامل {amt(A.get('pct_points'), A['cost_usd'])} مصرف کرده‌اند، یعنی {PR(A['share'])} کل مصرف؛ "
                f"{fa(A.get('background') or 0)} اجرا در پس‌زمینه بود. میانهٔ مدت هر اجرا {dur(A['median_span_min'] or 0)} بود، "
                f"ده درصد اجراها بیش از {dur(A['p90_span_min'] or 0)} طول کشیدند و طولانی‌ترین {dur_dhm(A['max_span_min'] or 0)}. "
                f"هر زیرعامل با میانهٔ {tok(A['median_ctx_start'])} توکن زمینه آغاز کرده و به {tok(A['median_ctx_peak'])} رسیده است")
        lede += (f"؛ زمینهٔ نشست اصلی در لحظهٔ ساختن زیرعامل میانهٔ {tok(A['median_parent_ctx'])} توکن داشت." if A.get("median_parent_ctx") else ".")
        IE = A.get("inherited_expensive") or {}
        inh = ""
        if IE.get("runs"):
            inh = (f"{fa(IE['runs'])} اجرا مدلی تعیین نکرده و مدل گران نشست اصلی را به ارث برده‌اند ({usdv(IE['cost_usd'])})."
                   + (f" اگر همین کار با {IE['cheap_model']} انجام می‌شد و شمار توکن‌ها تغییر نمی‌کرد، حدود {amt(IE.get('saving_pct_points'), IE['saving_usd'])} کمتر مصرف می‌شد."
                      if IE.get("cheap_model") and IE.get("saving_usd") else ""))
        rows = []
        for x in A.get("by_type") or []:
            name = (f"سایر ({fa(x.get('groups') or 0)} گروه)" if x["type"] == "_other" else L(x["type"] or "نامعلوم"))
            rows.append(f'<tr><td>{name}</td><td>{L(x["model"]) if x.get("model") else "—"}</td><td class="n">{fa(x["runs"])}</td>{_vcell(x.get("pct_points"), x["cost_usd"])}'
                        f'<td class="n">{share(x["share"])}</td><td class="n">{dur(x["median_span_min"]) if x.get("median_span_min") is not None else "—"}</td>'
                        f'<td class="n">{dur(x["max_span_min"])}</td><td class="n">{tok(x["median_peak_ctx"]) if x.get("median_peak_ctx") else "—"}</td>'
                        f'<td class="n">{fa(x["inherited"])}</td><td class="n">{fa(x["background"])}</td></tr>')
        bt = _table(["نوع زیرعامل", "مدل", "اجرا", "مصرف", "سهم از کل", "میانهٔ مدت", "بیشترین مدت", "میانهٔ اوج زمینه", "به ارث برده", "پس‌زمینه"], rows)

        def run_rows(xs):
            out = []
            for x in xs:
                mdl = L(x["model"]) + (f'<small>خواسته: {L(x["requested_model"])}</small>' if x.get("requested_model") else
                                       ("<small>به ارث برده از نشست اصلی</small>" if x.get("meta") else ""))
                out.append(f'<tr><td>{L(x["project"])}<small dir="auto">{esc(x.get("title") or x["session_id"][:8])}</small></td>'
                           f'<td>{L(x.get("type") or "نامعلوم")}<small dir="auto">{esc(x.get("description") or "")}</small></td><td>{mdl}</td>'
                           f'<td class="n">{dur(x["span_min"])}<small>{jdm(T(x["start"]))}، {hm(T(x["start"]))}</small></td>{_vcell(x.get("pct_points"), x["cost_usd"])}</tr>')
            return out
        tops = ""
        if not sysv:  # the ten costliest and the ten longest runs as one table, sorted either way (2026-10-13, row 23 of the site plan)
            hd = ["پروژه و نشست", "نوع و کار", "مدل", "مدت", "مصرف"]
            runs, seen = [], set()
            for x in (A.get("top_cost") or []) + (A.get("top_span") or []):
                k = (x["session_id"], x["start"], x["end"], x.get("type"), x["model"])
                if k not in seen:
                    seen.add(k)
                    runs.append(x)
            if runs:
                both = len(runs) < len(A.get("top_cost") or []) + len(A.get("top_span") or [])
                tops = (f'<h3>پرمصرف‌ترین و طولانی‌ترین اجراها</h3><p class="note">ده اجرای پرمصرف و ده اجرای طولانی'
                        + ("، که برخی در هر دو فهرست بودند" if both else "") + f'؛ {fa(len(runs))} اجرا.</p>'
                        + _vtoggle([("c", "مصرف", _table(hd, run_rows(sorted(runs, key=lambda x: -x["cost_usd"])))),
                                    ("s", "مدت", _table(hd, run_rows(sorted(runs, key=lambda x: -x["span_min"]))))], "مرتب بر اساس"))
            if "agents.csv" in (D.get("files") or []) and not D.get("served"):
                tops += '<p class="note">فهرست همهٔ اجراها در فایل <a class="lat" href="agents.csv">agents.csv</a> کنار همین گزارش است.</p>'
        _add(f'<section id="agents"><h2>زیرعامل‌ها</h2><p class="lede">{esc(lede)}</p>' + (f'<p class="note">{esc(inh)}</p>' if inh else "")
                    + f'<h3>به تفکیک نوع و مدل</h3>{bt}{tops}</section>')

    # ---- context, compactions, costliest responses
    if C.get("buckets"):
        lt = C.get("long_threshold") or 300000
        lede = (f"هر پاسخ کل زمینهٔ گفت‌وگو را دوباره می‌خواند، پس زمینهٔ بزرگ هر نوبت را گران‌تر می‌کند. میانهٔ زمینهٔ پاسخ‌های نشست اصلی "
                f"{tok(C['median_main'])} و زیرعامل‌ها {tok(C['median_sub'])} توکن بود و بزرگ‌ترین زمینه {tok(C['max'])} توکن. "
                f"{PR(C['long_share'])} مصرف، یعنی {amt(C.get('long_pct_points'), (C['long_share'] or 0) * (E.get('cost_usd') or 0))}، از پاسخ‌هایی با زمینهٔ بیش از {ktok(lt)} توکن بوده است.")
        mx = max((b["main_cost_usd"] + b["sub_cost_usd"]) for b in C["buckets"]) or 1
        rows = ""
        for b in C["buckets"]:
            lab = ctx_label(b["from"], b["to"])
            segs = [("k1", b["main_cost_usd"], f"{lab} · نشست اصلی\n{usdv(b['main_cost_usd'])}"), ("k2", b["sub_cost_usd"], f"{lab} · زیرعامل\n{usdv(b['sub_cost_usd'])}")]
            rows += _row(f'<span class="mn rt">{lab}</span>', hbar(segs, (b["main_cost_usd"] + b["sub_cost_usd"]) / mx * 100),
                         _val(b["main_cost_usd"] + b["sub_cost_usd"], b.get("pct_points"), b["share"]), f"{lab}\n{fa(b['responses'])} پاسخ")
        lg = legend_html([("k1", "نشست اصلی"), ("k2", "زیرعامل")])
        hs = ""
        if not sysv and C.get("sessions_high_rows"):
            hr = [f'<tr><td><span dir="auto">{esc(x.get("title") or x["session_id"][:8])}</span><small>{L(x["project"])}</small></td>'
                  f'<td class="n">{tok(x["median_context"])}</td><td class="n">{tok(x["max_context"])}</td><td class="n">{fa(x["responses"])}</td>{_vcell(x.get("pct_points"), x["cost_usd"])}</tr>'
                  for x in C["sessions_high_rows"]]
            hs = (f'<h3>نشست‌های با زمینهٔ بلند</h3><p class="lede">{fa(C["sessions_high"])} نشست از {fa(C["sessions"])} نشست، میانهٔ زمینه‌شان بیش از {ktok(lt)} توکن بود؛ '
                  f'پرمصرف‌ترین‌ها:</p>' + _table_more(["نشست و پروژه", "میانهٔ زمینه", "بیشترین", "پاسخ", "مصرف"], hr))
        elif C.get("sessions"):
            hs = f'<p class="note">{fa(C["sessions_high"])} نشست از {fa(C["sessions"])} نشست، میانهٔ زمینه‌شان بیش از {ktok(lt)} توکن بود.</p>'
        if CM.get("count"):
            cm = (f"در این بازه {fa(CM['count'])} بار زمینه فشرده شد ({fa(CM['manual'])} بار با ‎/compact و {fa(CM['auto'])} بار خودکار). "
                  f"میانهٔ زمینه پیش از فشرده‌سازی {tok(CM['median_pre'])} و پس از آن {tok(CM['median_post'])} توکن بود و هر فشرده‌سازی میانهٔ "
                  f"{fa(CM['median_seconds'])} ثانیه طول کشید.")
            if not sysv and CM.get("by_project"):
                cm += " به تفکیک پروژه: " + "، ".join(f"{x['project']} {fa(x['count'])}" for x in CM["by_project"]) + "."
        else:
            cm = "در این بازه زمینه فشرده نشد."
        trs = []
        for r in E.get("top_responses") or []:
            who = "" if sysv else f'<td>{L(r["project"])}<small dir="auto">{esc(r.get("title") or r["session_id"][:8])}</small></td>'
            kind = ("زیرعامل" + (f" {L(r['agent_type'])}" if r.get("agent_type") else "")) if r["sub"] else "نشست اصلی"
            trs.append(f'<tr><td class="n">{jdm(T(r["at"]))}، {hm(T(r["at"]))}</td>{who}<td>{L(r["model"])}<small>{kind}{"، سریع" if r.get("fast") else ""}</small></td>'
                       f'<td class="n">{tok(r["context"])}</td><td class="n">{tok(r["output"])}</td>{_vcell(r.get("pct_points"), r["cost_usd"])}</tr>')
        tr = _table_more(["زمان"] + ([] if sysv else ["پروژه و نشست"]) + ["مدل", "زمینه", "خروجی", "مصرف"], trs)
        _add(f'<section id="context"><h2>اندازهٔ زمینه</h2><p class="lede">{esc(lede)}</p>{lg}{rows}{hs}'
                    f'<h3>فشرده‌سازی زمینه</h3><p class="lede">{esc(cm)}</p><h3>گران‌ترین پاسخ‌ها</h3>{tr}</section>')

    # ---- cache rebuilds
    if CR:
        lede = ("حافظهٔ نهان پیش‌فرض Claude پنج دقیقه زنده می‌ماند. اگر میان دو فراخوانی یک نشست یا زیرعامل بیش از پنج دقیقه فاصله بیفتد، "
                "زمینه باید دوباره در حافظهٔ نهان نوشته شود، و نوشتن از خواندن بسیار گران‌تر است. ")
        if CR.get("count"):
            lede += (f"در این بازه {fa(CR['count'])} بار چنین شد و این نوشتن‌ها {amt(CR.get('pct_points'), CR['cost_usd'])} مصرف کردند ({PR(CR['share'])} کل). "
                     f"{fa(CR['main']['count'])} مورد در نشست‌های اصلی ({usd(CR['main']['cost_usd'])}) و {fa(CR['sub']['count'])} مورد در زیرعامل‌ها "
                     f"({usd(CR['sub']['cost_usd'])}) بود. {fa(CR['gap_5_60']['count'])} مورد پس از مکث ۵ تا ۶۰ دقیقه و {fa(CR['gap_over_60']['count'])} "
                     f"مورد پس از مکثی بیش از یک ساعت بود؛ میانهٔ مکث {dur(CR.get('median_gap_min') or 0)}.")
        else:
            lede += "در این بازه چنین موردی پیدا نشد."
        rows = [] if sysv else [f'<tr><td>{L(x["project"])}</td><td class="n">{fa(x["count"])}</td>{_vcell(x.get("pct_points"), x["cost_usd"])}'
                                f'<td class="n">{share(x["project_share"])}</td><td class="n">{fa(x["sub_count"])}<small>{usd(x["sub_cost_usd"])}</small></td></tr>'
                                for x in CR.get("by_project") or []]
        _add(f'<section id="cache"><h2>ساخت دوبارهٔ حافظهٔ نهان پس از مکث</h2><p class="lede">{esc(lede)}</p>'
                    + _table(["پروژه", "دفعه", "مصرف", "سهم از مصرف پروژه", "در زیرعامل‌ها"], rows) + "</section>")

    # ---- effort and thinking
    if EF.get("levels"):
        mx = max(x["cost_usd"] for x in EF["levels"]) or 1
        rows = ""
        for x in EF["levels"]:
            lab = EFFORT_FA.get(x["effort"], x["effort"])
            rows += _row(f'<span class="mn rt">{esc(lab)}</span>', hbar([("bar", x["cost_usd"], f"{lab}\n{usdv(x['cost_usd'])}")], x["cost_usd"] / mx * 100),
                         f"<b>{share(x['share'])}</b> <small>{usd(x['cost_usd'])} | {fa(x['responses'])} پاسخ</small>")
        th_txt = (f"توکن‌های تفکر {PR(EF['thinking_share_of_output'])} توکن‌های خروجی بود ({tok(EF['thinking_tokens'])} توکن) و "
                  f"{usdv(EF['thinking_cost_usd'])} داشت، یعنی {PR(EF['thinking_share_of_cost'], 1)} کل مصرف.")
        bp = ""
        if not sysv and EF.get("by_project"):
            keys = [x["effort"] for x in EF["levels"]]
            hr = [f'<tr><td>{L(x["project"])}</td>' + "".join(f'<td class="n">{share(x["shares"].get(str(k), 0))}</td>' for k in keys) + "</tr>" for x in EF["by_project"]]
            bp = "<h3>به تفکیک پروژه (سهم از مصرف پروژه)</h3>" + _table(["پروژه"] + [esc(EFFORT_FA.get(k, k)) for k in keys], hr)
        _add(f'<section id="effort"><h2>سطح تلاش و تفکر</h2><p class="lede">Claude Code برای هر پاسخ سطح تلاش (effort) را ثبت می‌کند؛ سطح بالاتر یعنی تفکر '
                    f'بیشتر و معمولاً پاسخ گران‌تر. نوارها سهم هر سطح از مصرف را نشان می‌دهند.</p>{rows}<p class="note">{esc(th_txt)}</p>{bp}</section>')

    # ---- skills
    if SK.get("count"):
        mx = max([x["cost_usd"] for x in SK["rows"]] + [0.01])
        rows = "".join(_row(f'<span class="mn">{L(x["skill"])}</span>', hbar([("bar", x["cost_usd"], f"{x['skill']}\n{usdv(x['cost_usd'])}")], x["cost_usd"] / mx * 100),
                            _val(x["cost_usd"], x.get("pct_points"), x["share"]), f"{x['skill']}\n{fa(x['responses'])} پاسخ") for x in SK["rows"])
        _add(f'<section id="skills"><h2>مهارت‌ها</h2><p class="lede">{PR(SK["none_share"])} مصرف بیرون از هر مهارت (skill) بوده است. '
                    f'{fa(SK["count"])} مهارت در این بازه به کار رفته است؛ مصرف هر کدام، از جمله زیرعامل‌هایی که در آن ساخته شده‌اند:</p>{rows}</section>')

    # ---- tools and errors
    if TL.get("calls") is not None:
        api = TL.get("api_errors") or {}
        lede = (f"{fa(TL['calls'])} بار ابزار فراخوانی شد و {fa(TL['errors'])} فراخوانی ({PR(TL['error_rate'], 1)}) خطا برگرداند. "
                "هر فراخوانی ناموفق یک نوبت کامل مدل را روی کل زمینه هزینه می‌کند. ")
        if api.get("count"):
            lede += (f"Claude Code {fa(api['count'])} بار نتوانست به API برسد" + (f"، {fa(api['network'])} بار به علت قطع شبکه" if api.get("network") else "")
                     + f"، در {fa(api['sessions'])} نشست" + ("؛ پیام‌ها: " + "، ".join(f"«{m['text']}» ({fa(m['count'])} بار)" for m in api.get("messages") or []) if api.get("messages") else "") + ".")
        else:
            lede += "خطای اتصال به API ثبت نشده است."
        rows = [f'<tr><td>{L(x["name"])}</td><td class="n">{fa(x["calls"])}</td><td class="n">{fa(x["errors"])}</td>'
                f'<td class="n">{PR(x["errors"] / x["calls"], 1) if x["calls"] else "—"}</td></tr>' for x in TL.get("by_name") or []]
        bp = "" if sysv else "<h3>به تفکیک پروژه</h3>" + _table(["پروژه", "فراخوانی", "خطا", "نرخ خطا"], [
            f'<tr><td>{L(x["project"])}</td><td class="n">{fa(x["calls"])}</td><td class="n">{fa(x["errors"])}</td><td class="n">{PR(x["error_rate"], 1)}</td></tr>'
            for x in TL.get("by_project") or []])
        _add(f'<section id="tools"><h2>ابزارها و خطاها</h2><p class="lede">{esc(lede)}</p><h3>به تفکیک ابزار</h3>'
                    + _table(["ابزار", "فراخوانی", "خطا", "نرخ خطا"], rows) + bp + "</section>")

    # ---- active time and output
    if AC:
        per = (f"{fa(AC['pct_per_hour'], 2)} درصد از ظرفیت {CW()} ({usdv(AC['usd_per_hour'])})" if AC.get("pct_per_hour") is not None
               else f"{usdv(AC.get('usd_per_hour') or 0)}")
        lede = (f"زمان فعال جمع فاصله‌های کمتر از ۵ دقیقه میان پاسخ‌هاست، چه در نشست اصلی و چه در زیرعامل‌ها: {fa(AC.get('active_hours') or 0, 1)} ساعت. "
                f"در هر ساعت فعال {per} مصرف شد. در فایل‌ها {fa(AC.get('lines_added') or 0)} خط افزوده و {fa(AC.get('lines_removed') or 0)} خط حذف شد"
                + (f"؛ {fa(AC['lines_in_new_files'])} خط از افزوده‌ها در فایل‌های تازه بود." if AC.get("lines_in_new_files") else "."))
        rows = [] if sysv else [
            f'<tr><td>{L(x["project"])}</td><td class="n">{fa(x["active_hours"], 1)}</td>{_vcell(x.get("pct_points"), x["cost_usd"])}'
            f'<td class="n">{(fa(x["pct_per_hour"], 2) + "٪") if x.get("pct_per_hour") is not None else (usd(x["usd_per_hour"]) if x.get("usd_per_hour") else "—")}</td>'
            f'<td class="n">{fa(x["lines_added"])}</td><td class="n">{fa(x["lines_removed"])}</td></tr>' for x in AC.get("by_project") or []]
        _add(f'<section id="activity"><h2>زمان کار فعال و خروجی</h2><p class="lede">{esc(lede)}</p>'
                    + _table(["پروژه", "ساعت فعال", "مصرف", "مصرف در هر ساعت", "خط افزوده", "خط حذف‌شده"], rows) + "</section>")

    # ---- method
    cheap = (A.get("inherited_expensive") or {}).get("cheap_model") or th.get("cheap_agent_model")
    M = [
        ("ارزش معادل API و درصد ظرفیت", f"همان روش گزارش مصرف: هر پاسخ با قیمت API به دلار تبدیل می‌شود، با ضریب تبدیل هفتهٔ خودش به سقف هفتگی، و سپس به درصد از ظرفیت این {CW()}."
                                         + (" دلارهای این بخش هزینهٔ واقعی‌اند: همان درصد ضرب‌در هزینهٔ هر ۱ درصد از ظرفیت." if REAL() else "")),
        ("اجرای زیرعامل", "هر فایل لاگ زیرعامل یک اجراست. نوع، کار و مدل خواسته‌شده از فایل meta.json کنار آن می‌آید؛ اگر مدلی خواسته نشده باشد، زیرعامل مدل نشست اصلی را به ارث برده است. "
                           "مدت از نخستین تا آخرین پاسخ همان اجراست."),
        ("زمینه", "زمینهٔ هر پاسخ جمع ورودی، نوشتن در حافظهٔ نهان و خواندن از آن است، یعنی همهٔ متنی که مدل در آن نوبت خوانده است."),
        ("ساخت دوبارهٔ حافظهٔ نهان", "پاسخی که پس از مکثی بیش از ۵ دقیقه در همان نشست یا زیرعامل آمده، زمینه‌اش بیش از ۳۰ هزار توکن بوده و بیش از نیمی از آن را "
                                     "دوباره در حافظهٔ نهان نوشته است. فقط هزینهٔ همین نوشتن شمرده می‌شود."),
        ("صرفه‌جویی با مدل دیگر", f"همان توکن‌ها با قیمت مدل جانشین یا {cheap or 'مدل ارزان‌تر'} دوباره قیمت‌گذاری شده‌اند. مدل دیگر ممکن است توکن بیشتر یا کمتری مصرف کند، "
                                  "پس این عدد برآورد است، نه پیش‌بینی دقیق."),
        ("زمان فعال", "فاصله‌های تا ۵ دقیقه میان دو پاسخ پیاپی (در همهٔ نشست‌ها و زیرعامل‌ها با هم) جمع می‌شوند؛ مکث‌های بلندتر کار فعال شمرده نمی‌شوند."),
        ("خط‌های تغییرکرده", "از نتیجهٔ ابزارهای Edit و Write در لاگ شمرده می‌شوند. فایلی که با Write ساخته شده، همهٔ خط‌هایش افزوده شمرده می‌شود."),
    ]
    if th:
        M.append(("آستانهٔ موردها", f"یک مورد فقط برای پروژه‌ای می‌آید که دست‌کم {PR(th.get('min_project_share', 0.03))} مصرف بازه را داشته باشد. زمینهٔ بلند: بیش از "
                                    f"{PR(th.get('long_context_share', 0.4))} مصرف نشست‌های اصلی پروژه با زمینهٔ بیش از {ktok(th.get('long_context_tokens', 300000))} توکن. "
                                    f"زیرعامل‌های بی‌مدل: دست‌کم {PR(th.get('inherited_share', 0.1))} مصرف پروژه و {usd(th.get('inherited_min_usd', 20))}. "
                                    f"حافظهٔ نهان: دست‌کم {PR(th.get('cache_rebuild_share', 0.05))} مصرف پروژه و {usd(th.get('cache_rebuild_min_usd', 10))}. "
                                    f"خطای ابزار: نرخ دست‌کم {PR(th.get('tool_error_rate', 0.08))} در {fa(th.get('tool_error_min_calls', 100))} فراخوانی یا بیشتر. "
                                    "مدل قدیمی: همان قاعدهٔ گزارش مصرف. همهٔ این آستانه‌ها در report-settings.json زیر efficiency قابل تغییرند."))
    _add('<section id="method"><h2>این عددها چگونه ساخته می‌شوند</h2><ul class="method">'
                + "".join(f"<li><b>{esc(k)}.</b> {esc(v)}</li>" for k, v in M) + "</ul></section>")

    return title, sub, wbar, secs, dnote, rnote


def render_efficiency_html(D):
    """The efficiency analysis as a page of its own (the static folders had one until the topic tabs of 2026-10-06; the report
    now carries these sections in its tabs)."""
    title, sub, wbar, secs, dnote, rnote = _eff_secs(D)
    css = re.search(r"<style>.*?</style>", TEMPLATE, re.S).group(0)
    js = re.search(r'var tip=document.getElementById\("tip"\);.*?document.addEventListener\("scroll",hideTip,\{passive:true\}\);', TEMPLATE, re.S).group(0)
    return f'''<!doctype html>
<html lang="fa" dir="rtl">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="color-scheme" content="light dark">
<title>{esc(title)}</title>{css}{EFF_CSS}</head>
<body><div class="wrap">
<header><h1>{esc(title)}</h1><p class="sub">{sub}</p>{xlinks_html(D, "efficiency")}</header>
{wbar}
{"".join(h for _, h in secs)}
</div><div id="tip"></div>
<script>(function(){{"use strict";{js}}})();</script>{COPY_JS}
</body></html>
'''



# ================================================================= topic tabs (2026-10-06, private/designs/report-pages-split-design.md)
TABS = [
    # the chart first, as in the other tabs (2026-10-12): the period's pace, or the Claude window's forecast with its tiles
    # the verdict is one line above the tabs since 2026-10-13 (row 6 of the site plan), and «هزینهٔ واقعی» is in the method tab (row 7)
    ("summary", "خلاصه", ["pace", "forecast", "callout", "scngap", "sshare", "status", "pbox"]),
    # «سهم پروژه‌ها» is one section since 2026-10-13 (row 11): pshare and pcompare went into it, the weeks to the time tab
    ("projects", "پروژه‌ها", ["pcum", "projects", "pstyle"]),
    ("funds", "پروژه‌ها", ["fcum", "funds"]),  # the central report's projects (2026-10-08; «منابع مالی» until then); the projects tab there reads «سیستم‌ها»
    ("models", "مدل‌ها", ["mcum", "models", "mtime"]),  # its own tab since 2026-10-07; projmodels is a view of models and mlost a line since 2026-10-13
    ("time", "زمان", ["days", "weeks", "hours", "phours", "activity"]),  # weeks: every weekly chart of the site in one (row 19)
    ("sessions", "نشست‌ها", ["sessions", "agents"]),  # «نشست‌ها و زیرعامل‌ها» until 2026-10-13
    # «زمینه و حافظهٔ نهان» and «تلاش، مهارت‌ها و ابزارها» until 2026-10-13 (row 1 of the site plan); the whole problems box first (row 24)
    ("efficiency", "کارایی", ["problems", "tokens", "context", "cache", "effort", "skills", "tools"]),
    ("method", "روش", ["validity", "cost", "method", "eff-method", "files", "tech"]),  # «روش و اعتبار» until 2026-10-13
]
TAB_ALIAS = {"context": "efficiency", "tools": "efficiency"}  # the hashes of the tabs merged on 2026-10-13, in links saved before
TAB_TITLE = {k: t for k, t, _ in TABS}
TAB_OF = {sid: k for k, _, ids in TABS for sid in ids}
COMMON = ("header", "scn", "wbar", "verdict", "cw", "script", "style")

TAB_CSS = """<style>
/* the tab bar and the open pane are one framed block (2026-10-07: the owner found the content under the tabs looked
   detached from them): the bar is the frame's top edge, the active tab stands on the pane's blue top rule, and the pane
   is a tinted tray around the section cards */
:root{--tb-bg:#e3ebf6;--tb-ink:#1d4f91;--tb-hover:#d2dff0;--tb-on:#1d4f91;--tb-on-ink:#fff;--tb-line:rgba(29,79,145,.18);--tb-tray:#eef3fa}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){--tb-bg:#152338;--tb-ink:#a9c6ee;--tb-hover:#1d3150;--tb-on:#3a6fb8;--tb-line:rgba(169,198,238,.16);--tb-tray:#0f1a2a}}
:root[data-theme="dark"]{--tb-bg:#152338;--tb-ink:#a9c6ee;--tb-hover:#1d3150;--tb-on:#3a6fb8;--tb-line:rgba(169,198,238,.16);--tb-tray:#0f1a2a}
.tabbar{position:sticky;top:0;z-index:5;display:flex;flex-wrap:wrap;gap:4px;background:var(--tb-bg);border:1px solid var(--tb-line);
 border-bottom:0;border-radius:12px 12px 0 0;margin:0;padding:6px 6px 0;box-shadow:0 -1px 0 var(--tb-bg)}
.tabbar a{flex:none;padding:8px 15px 9px;color:var(--tb-ink);text-decoration:none;font-weight:600;white-space:nowrap;border-radius:9px 9px 0 0}
.tabbar a:hover{background:var(--tb-hover)}
.tabbar a.on{color:var(--tb-on-ink);background:var(--tb-on)}
.tabbar a.all{margin-inline-start:auto;font-weight:400;font-size:.8rem;color:var(--muted);align-self:center;padding:4px 10px;border-radius:7px}
.tabbar a.all.on{color:var(--tb-on-ink)}
.tabp{background:var(--tb-tray);border:1px solid var(--tb-line);border-top:3px solid var(--tb-on);border-radius:0 0 12px 12px;padding:16px 14px 2px}
.tabp>section:last-child{margin-bottom:14px}
.tabp[hidden]{display:none}
body.tab-all .tabp+.tabp{margin-top:18px;border-radius:12px;border-top-width:1px}
.tabp>.tabh{display:none;font-size:1.05rem;color:var(--muted);margin:26px 0 10px;border-bottom:1px solid var(--border);padding-bottom:6px}
body.tab-all .tabp>.tabh{display:block}
.tlink{white-space:nowrap;font-weight:600;color:var(--s1);text-decoration:none}.tlink:hover{text-decoration:underline}
details.pmore{margin:4px 0 10px}details.pmore>summary{cursor:pointer;font-weight:600;color:var(--s1)}
@media (max-width:560px){.tabbar{flex-wrap:nowrap;overflow-x:auto;scrollbar-width:none;border-radius:10px 10px 0 0}.tabbar::-webkit-scrollbar{display:none}
 .tabbar a{padding:7px 11px 8px;font-size:.92rem}.tabbar a.all{font-size:.76rem;padding:4px 8px}.tabp{padding:10px 8px 2px}}
@media print{.tabbar{display:none}.tabp{background:none;border:0;padding:0}}
.vt{display:flex;flex-wrap:wrap;align-items:center;gap:5px;margin:2px 0 12px}.vt>span{font-size:.82rem;color:var(--muted);margin-inline-end:2px}
.vt button{font:inherit;font-size:.82rem;line-height:1.5;padding:3px 13px;border-radius:999px;border:1px solid var(--tb-line);background:var(--surface);color:var(--tb-ink);cursor:pointer}
.vt button:hover{background:var(--tb-hover)}.vt button.on{background:var(--tb-on);border-color:var(--tb-on);color:var(--tb-on-ink)}
.vp[hidden]{display:none}
.sh{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:4px 14px;margin:0 0 4px}.sh>h2{margin:0}
.sh .tools{display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px}.sh .vt{margin:0}
.vt button .ln{display:inline-block;width:16px;height:0;border-top:2px dashed currentColor;vertical-align:middle;margin-inline-end:6px}.vt button .ln.e2{border-top:3px dotted currentColor}
.cv{display:none}
html:not([data-cmp]) .cv[data-cs~="0"],html[data-cmp="0"] .cv[data-cs~="0"],html[data-cmp="1"] .cv[data-cs~="1"],html[data-cmp="2"] .cv[data-cs~="2"],html[data-cmp="12"] .cv[data-cs~="12"]{display:contents}
.lc .sc{position:absolute;left:0;right:0;bottom:0;height:calc(var(--k0,1)*100%);pointer-events:none}
html[data-cmp="1"] .lc .sc{height:calc(var(--k1,1)*100%)}html[data-cmp="2"] .lc .sc{height:calc(var(--k2,1)*100%)}html[data-cmp="12"] .lc .sc{height:calc(var(--k12,1)*100%)}
html:not([data-cmp="1"]):not([data-cmp="12"]) .e1:not(.ln),html:not([data-cmp="2"]):not([data-cmp="12"]) .e2:not(.ln){display:none}
.lc svg path.e1{stroke-dasharray:7 5;opacity:.75}.lc svg path.e2{stroke-dasharray:1.5 4;opacity:.8}.lc .ep.e1,.lc .ep.e2{opacity:.6}
.dchart .dst{position:relative;height:calc(var(--k0,1)*100%)}
html[data-cmp="1"] .dchart .dst{height:calc(var(--k1,1)*100%)}html[data-cmp="2"] .dchart .dst{height:calc(var(--k2,1)*100%)}html[data-cmp="12"] .dchart .dst{height:calc(var(--k12,1)*100%)}
.dchart .dm{position:absolute;left:-3px;right:-3px;height:0;border-top:2px dashed var(--ink);pointer-events:none}.dchart .dm.e2{border-top:3px dotted var(--ink)}
.tmore:not(.open) tr.xr{display:none}
.tmb{font:inherit;font-size:.84rem;line-height:1.5;margin:8px 0 2px;padding:3px 14px;border-radius:999px;border:1px solid var(--tb-line);background:var(--surface);color:var(--tb-ink);cursor:pointer}
.tmb:hover{background:var(--tb-hover)}
details.fold>summary{list-style:none;cursor:pointer;display:flex;align-items:center;gap:8px}
details.fold>summary::-webkit-details-marker{display:none}
details.fold>summary::before{content:"◂";color:var(--muted);font-size:.9rem;width:1em;flex:none}
details.fold[open]>summary::before{content:"▾"}
details.fold>summary h2{margin:0}
details.fold[open]>summary{margin-bottom:10px}
@media print{.tmore tr.xr{display:table-row}.tmb{display:none}}
@media print{.vt{display:none}.vp[hidden]{display:block}}
#funds-t td{white-space:nowrap}
#funds-t tfoot td{font-weight:700;border-top:2px solid var(--axis);border-bottom:0}
.tchk{margin:8px 0 0;font-size:.8rem;color:var(--muted)}.tchk.bad{color:var(--crit);font-weight:700}
.tcsv{margin:8px 0 0;text-align:left}
button.csv{font:inherit;font-size:.8rem;line-height:1.6;padding:3px 12px;border-radius:6px;border:1px solid var(--s1);background:transparent;color:var(--ink);cursor:pointer}
button.csv:hover{background:var(--s1);color:#fff}
@media print{.tcsv{display:none}}
</style>"""

VT_JS = r"""<script>(function(){document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest(".vt button[data-v]");if(!b)return;
var box=b.parentNode,ps=box.nextElementSibling,v=b.getAttribute("data-v");
[].forEach.call(box.querySelectorAll("button[data-v]"),function(x){var on=x===b;x.classList.toggle("on",on);x.setAttribute("aria-pressed",on?"true":"false")});
if(ps)[].forEach.call(ps.children,function(p){p.hidden=p.getAttribute("data-v")!==v});
try{window.dispatchEvent(new Event("resize"))}catch(err){}});
function lcz(z){[].forEach.call(document.querySelectorAll(".lcz button[data-z]"),function(x){var on=x.getAttribute("data-z")===z;x.classList.toggle("on",on);x.setAttribute("aria-pressed",on?"true":"false")});
[].forEach.call(document.querySelectorAll(".zv[data-z]"),function(p){p.hidden=p.getAttribute("data-z")!==z});
document.documentElement.setAttribute("data-lcz",z);try{window.dispatchEvent(new Event("resize"))}catch(err){}}
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest(".lcz button[data-z]");if(!b)return;var z=b.getAttribute("data-z");lcz(z);
try{localStorage.setItem("pulse-lcz",z)}catch(err){}});
try{var z0=localStorage.getItem("pulse-lcz");if(z0==="now"&&document.querySelector(".lcz"))lcz(z0)}catch(err){}
function cmp(c){[].forEach.call(document.querySelectorAll(".cmpz button[data-c]"),function(x){var on=c.indexOf(x.getAttribute("data-c"))>=0;x.classList.toggle("on",on);x.setAttribute("aria-pressed",on?"true":"false")});
document.documentElement.setAttribute("data-cmp",c);try{window.dispatchEvent(new Event("resize"))}catch(err){}}
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest(".cmpz button[data-c]");if(!b)return;
var c=document.documentElement.getAttribute("data-cmp")||"0",k=b.getAttribute("data-c");c=c.replace("0","");c=c.indexOf(k)>=0?c.replace(k,""):c+k;
c=c.split("").sort().join("")||"0";cmp(c);try{localStorage.setItem("pulse-cmp",c)}catch(err){}});
try{var c0=document.querySelector(".cmpz")?localStorage.getItem("pulse-cmp"):null;cmp(/^(0|1|2|12)$/.test(c0||"")?c0:"0")}catch(err){cmp("0")}
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest("button.tmb");if(!b)return;
var o=b.parentNode.classList.toggle("open");b.textContent=b.getAttribute(o?"data-few":"data-all");b.setAttribute("aria-expanded",o?"true":"false")});
window.addEventListener("beforeprint",function(){[].forEach.call(document.querySelectorAll("details.fold"),function(d){d.open=true})});
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest("button.csv");if(!b)return;
var t=document.getElementById(b.getAttribute("data-for"));if(!t)return;
function q(s){s=String(s).replace(/\s+/g," ").trim();return /[",]/.test(s)?'"'+s.replace(/"/g,'""')+'"':s}
var rows=[].map.call(t.querySelectorAll("tr"),function(r){return [].map.call(r.children,function(c){return q(c.hasAttribute("data-c")?c.getAttribute("data-c"):c.textContent)}).join(",")});
var u=URL.createObjectURL(new Blob(["﻿"+rows.join("\r\n")+"\r\n"],{type:"text/csv;charset=utf-8"})),a=document.createElement("a");
a.href=u;a.download=b.getAttribute("data-name")||"table.csv";document.body.appendChild(a);a.click();a.remove();setTimeout(function(){URL.revokeObjectURL(u)},2000)});
})();</script>"""

# A path chart's choice of lines (2026-10-24, the owner's request): the section's data-pp holds every line it may draw
# (_path_chart, path_pick), and on a change of the ticks the chart's frames are drawn again the way _path_chart's plot() draws
# them (grid, end labels and hover text once per comparison state, the paths, the dots), so the time axis and the comparison
# keep working as they do. Not remembered: a new page starts with the PATH_SHOW largest.
PP_JS = r"""<script>(function(){var FAD="۰۱۲۳۴۵۶۷۸۹",ST=["0","1","2","12"];
function fa(n,d){var s=Number(n).toFixed(d||0),ng=s[0]==="-";if(ng)s=s.slice(1);var p=s.split(".");p[0]=p[0].replace(/\B(?=(\d{3})+(?!\d))/g,"٬");
return (ng?"-":"")+p.join("٫").replace(/\d/g,function(c){return FAD[+c]})}
function esc(t){return String(t).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;")}
function nice(m){var r=m/4;if(!(r>0))return 1;var p=Math.pow(10,Math.floor(Math.log(r)/Math.LN10)),c=[1,2,5,10];for(var i=0;i<4;i++)if(c[i]*p>=r*0.999)return c[i]*p;return 10*p}
function at(p,e){if(!p.length||e<=p[0][0])return 0;for(var i=1;i<p.length;i++){var a=p[i-1],b=p[i];if(e<=b[0])return b[0]>a[0]?a[1]+(b[1]-a[1])*(e-a[0])/(b[0]-a[0]):b[1]}return p[p.length-1][1]}
function pts(sh,v,cut){var p=[[0,0]];for(var i=0;i<v.length;i++){var e=sh*3600*(i+1);if(e>=cut){p.push([cut,at(p.concat([[e,v[i]]]),cut)]);break}p.push([e,v[i]])}return p}
function eff(s,hv){var o="";for(var i=0;i<s.length;i++)if(hv[s[i]])o+=s[i];return o||"0"}
function sum(a){var o=a[0].slice();for(var j=1;j<a.length;j++)for(var i=0;i<o.length;i++)o[i]+=a[j][i];return o}
function draw(sec){var P=JSON.parse(sec.getAttribute("data-pp")),sel={},oth=false,cnt=0;
[].forEach.call(sec.querySelectorAll(".ppm input"),function(b){if(b.value==="o")oth=b.checked;else if(b.checked){sel[b.value]=1;cnt++}});
var sb=sec.querySelector(".ppk summary b");if(sb)sb.textContent=fa(cnt)+" از "+fa(P.it.length);
var F=P.f==="pct"?function(v){return fa(v,1)+"٪"}:function(v){return fa(v,v<10?2:0)+" دلار"};
var L=[],acc={},rest=[],k;for(k in P.eh)acc[k]={};
P.it.forEach(function(it,i){if(sel[i]){L.push([it.n,it.c,it.v]);for(var q in it.e)acc[q][it.n]=it.e[q]}else rest.push(it)});
if(oth&&rest.length){var on=rest.length>1?P.o:rest[0].n;L.push([on,"so",sum(rest.map(function(x){return x.v}))]);
for(k in acc){var vs=rest.filter(function(x){return x.e[k]}).map(function(x){return x.e[k]});if(P.rest[k])vs.push(P.rest[k]);if(vs.length)acc[k][on]=sum(vs)}}
var hv={},cls={};for(k in acc)if(Object.keys(acc[k]).length)hv[k]=1;L.forEach(function(l){cls[l[0]]=l[1]});
var bd=P.lat?'<bdi class="lat">':'<bdi dir="rtl">',up=P.up,sh=P.sh;
[].forEach.call(sec.querySelectorAll(".pl[data-span]"),function(pl){var span=+pl.getAttribute("data-span");
function X(t){return Math.max(0,Math.min(1,t/span))}
var ep={};for(var q in hv){ep[q]=[];for(var nm in acc[q])ep[q].push([nm,pts(P.eh[q],acc[q][nm],span)])}
var top0=0;L.forEach(function(l){l[2].forEach(function(v){if(v>top0)top0=v})});top0=top0||1;
function ymx(es){var t=top0;for(var i=0;i<es.length;i++)(ep[es[i]]||[]).forEach(function(x){x[1].forEach(function(p){if(p[1]>t)t=p[1]})});var y=nice(t);return [Math.ceil(t/y-1e-9)*y,y]}
var ys={},big=0;ST.forEach(function(s){ys[s]=ymx(eff(s,hv))[0];if(ys[s]>big)big=ys[s]});
var sty=ST.map(function(s){return "--k"+s+":"+(big/ys[s]).toFixed(5)}).join(";");
function Y(v){return (1000-v/big*1000).toFixed(1)}
var ph="";Object.keys(ep).sort().reverse().forEach(function(q){ep[q].forEach(function(x){var d="M0 1000";x[1].slice(1).forEach(function(p){d+="L"+(p[0]/span*1000).toFixed(1)+" "+Y(p[1])});
ph+='<path class="'+(cls[x[0]]||"so")+" e"+q+'" d="'+d+'"/>'})});
L.forEach(function(l){var d="M0 1000";l[2].forEach(function(v,i){d+="L"+(X(Math.min(sh*3600*(i+1),up))*1000).toFixed(1)+" "+Y(v)});ph+='<path class="'+l[1]+'" d="'+d+'"/>'});
var xe=(X(up)*100).toFixed(2),dots="";L.forEach(function(l){dots+='<span class="ep '+l[1]+'" style="left:'+xe+'%;bottom:'+(l[2][l[2].length-1]/big*100).toFixed(2)+'%"></span>'});
function state(es){var r=ymx(es),ym=r[0],st=r[1],g="",m=Math.round(ym/st);
for(var i=0;i<=m;i++){var b=(i*st/ym*100).toFixed(2);g+='<div class="gl'+(i?"":" z")+'" style="bottom:'+b+'%"></div><span class="yl" style="bottom:'+b+'%">'+fa(i*st,st<1?1:0)+(P.pc?"٪":"")+"</span>"}
var lb=L.map(function(l){var v=l[2][l[2].length-1];return [v/ym,l[0],l[1],v]}).sort(function(a,b){return a[0]-b[0]||(a[1]<b[1]?-1:a[1]>b[1]?1:0)});
for(var j=1;j<lb.length;j++)lb[j][0]=Math.max(lb[j][0],lb[j-1][0]+0.045);
var ov=lb.length?lb[lb.length-1][0]-1:0;if(ov>0)lb.forEach(function(x){x[0]-=ov});
lb.forEach(function(x){g+='<span class="el" style="left:'+xe+'%;bottom:'+(x[0]*100).toFixed(2)+'%;color:var(--'+x[2]+')">'+bd+esc(x[1])+'</bdi> <span dir="rtl">'+F(x[3])+"</span></span>"});return g}
var gr={},od=[];ST.forEach(function(s){var e=eff(s,hv);if(!gr[e]){gr[e]=[];od.push(e)}gr[e].push(s)});
[].forEach.call(pl.querySelectorAll(":scope>.cv"),function(c){c.remove()});
pl.insertAdjacentHTML("afterbegin",od.map(function(e){return '<div class="cv" data-cs="'+gr[e].join(" ")+'">'+state(e)+"</div>"}).join(""));
var sc=pl.querySelector(".sc");sc.setAttribute("style",sty);sc.querySelector("svg").innerHTML=ph;
[].forEach.call(sc.querySelectorAll(".ep"),function(x){x.remove()});sc.insertAdjacentHTML("beforeend",dots);
[].forEach.call(pl.querySelectorAll(".hz[data-e]"),function(h){if(h._h===undefined)h._h=h.getAttribute("data-tip").split("\n")[0];
var e=+h.getAttribute("data-e"),el1=Math.min(sh*3600*(e+1),up);
function tip(es){return h._h+"\n"+L.map(function(l){return [l[2][e],l[0]]}).sort(function(a,b){return b[0]-a[0]||(a[1]<b[1]?1:a[1]>b[1]?-1:0)}).map(function(x){
var row=x[1]+": "+F(x[0]);es.replace("0","").split("").forEach(function(q){var p=null;(ep[q]||[]).forEach(function(y){if(y[0]===x[1])p=y[1]});
if(p)row+=" · "+fa(+q,0)+" "+P.cw+" قبل "+F(at(p,el1))});return row}).join("\n")}
h.setAttribute("data-tip",tip("0"));ST.slice(1).forEach(function(s){var es=eff(s,hv);if(es!=="0")h.setAttribute("data-tip-"+s,tip(es));else h.removeAttribute("data-tip-"+s)})})})}
document.addEventListener("change",function(e){var t=e.target,sec=t.closest&&t.closest(".ppm")&&t.closest("section[data-pp]");if(sec)draw(sec)});
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest(".ppm button[data-pp]");
if(b){var sec=b.closest("section[data-pp]"),d=JSON.parse(sec.getAttribute("data-pp")).def,w=b.getAttribute("data-pp");
[].forEach.call(sec.querySelectorAll(".ppm input"),function(x){if(x.value!=="o")x.checked=w==="all"||(w==="top"&&+x.value<d)});draw(sec);return}
[].forEach.call(document.querySelectorAll("details.ppk[open]"),function(x){if(!x.contains(e.target))x.open=false})});
document.addEventListener("keydown",function(e){if(e.key==="Escape")[].forEach.call(document.querySelectorAll("details.ppk[open]"),function(x){x.open=false})});
})();</script>"""


TAB_JS = r"""<script>(function(){
var bar=document.querySelector(".tabbar");if(!bar)return;
var tabs=[].slice.call(bar.querySelectorAll("a[data-tab]")),panes=[].slice.call(document.querySelectorAll(".tabp"));
var ALIAS={context:"efficiency",tools:"efficiency"};
function cur(){var m=location.hash.match(/^#tab-([a-z]+)$/);var t=m?m[1]:"summary";t=ALIAS[t]||t;
 return tabs.some(function(a){return a.getAttribute("data-tab")===t})?t:"summary"}
function show(){var t=cur(),all=t==="all";
 panes.forEach(function(p){p.hidden=!(all||p.getAttribute("data-tab")===t)});
 tabs.forEach(function(a){var on=a.getAttribute("data-tab")===t;a.classList.toggle("on",on);a.setAttribute("aria-selected",on?"true":"false");
  if(on&&a.scrollIntoView&&bar.scrollWidth>bar.clientWidth)a.scrollIntoView({block:"nearest",inline:"nearest"})});
 document.body.classList.toggle("tab-all",all);
 try{window.dispatchEvent(new Event("resize"))}catch(e){}
 try{document.dispatchEvent(new CustomEvent("tabchange",{detail:t}))}catch(e){}}
window.addEventListener("hashchange",function(){show();if(bar.getBoundingClientRect().top<0)window.scrollTo(0,bar.offsetTop)});
show();
})();</script>"""


class _TopLevel(HTMLParser):
    """Offsets of the direct children of <div class="wrap"> in a rendered page."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}

    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.text = text
        self.lines = [0]
        for m in re.finditer("\n", text):
            self.lines.append(m.end())
        self.depth = None   # None until the wrap opens; then depth inside it
        self.kids = []      # (start, end, tag, attrs)
        self.cur = None
        self.inner = None   # (start, end) of the wrap's content

    def off(self):
        ln, col = self.getpos()
        return self.lines[ln - 1] + col

    def handle_starttag(self, tag, attrs):
        if self.inner and self.inner[1] is not None:
            return
        a = dict(attrs)
        if self.depth is None:
            if tag == "div" and "wrap" in (a.get("class") or "").split():
                self.depth = 0
                self.inner = [self.text.index(">", self.off()) + 1, None]
            return
        if tag in self.VOID:
            return
        if self.depth == 0:
            self.cur = (self.off(), tag, a)
        self.depth += 1

    def handle_endtag(self, tag):
        if self.depth is None or (self.inner and self.inner[1] is not None) or tag in self.VOID:
            return
        if self.depth == 0:
            self.inner[1] = self.off()
            return
        self.depth -= 1
        if self.depth == 0 and self.cur:
            start, t, a = self.cur
            self.kids.append((start, self.text.index(">", self.off()) + 1, t, a))
            self.cur = None


def _kid_key(tag, a):
    cls = (a.get("class") or "").split()
    if tag in ("header", "script", "style"):
        return tag
    if "wbar" in cls:
        return "wbar"
    if "scnb" in cls:
        return "scn"
    if "cw" in cls:
        return "cw"
    if "verdict" in cls:
        return "verdict"
    if "pbox" in cls:
        return "pbox"
    if "callout" in cls:
        return "callout"
    return a.get("id") or "callout"


# The method tab's sections, closed under a heading of what they answer (2026-10-13, row 31 of the site plan: seventeen
# items in a row were not read); «اعتبار این گزارش» stays open.
FOLD = {"cost": "هزینه و ظرفیت چگونه حساب می‌شود", "method": "روش شمارش", "eff-method": "روش تحلیل کارایی",
        "files": "فایل‌های تولیدشده", "tech": "جزئیات فنی"}


def _mfold(h, sid):
    """A section of the method tab inside a closed <details> whose summary is FOLD's heading (its own h2 goes)."""
    if sid not in FOLD:
        return h
    m = re.match(r'(<section\b[^>]*>)\s*(<h2>.*?</h2>)?', h, re.S)
    head = m.group(1).replace("<section", '<section data-fold="1"', 1)
    return f'{head}<details class="fold"><summary><h2>{FOLD[sid]}</h2></summary>{h[m.end():-len("</section>")]}</details></section>'


def tabify(page, D):
    """Split a rendered report page into the topic tabs: the header and the window bar stay above the tab bar, every other
    block goes to the tab of its section, and the efficiency sections join the tabs they belong to."""
    tp = _TopLevel(page)
    tp.feed(page)
    if not tp.inner or tp.inner[1] is None:
        return page
    common, blocks = [], {}
    for start, end, tag, a in tp.kids:
        k = _kid_key(tag, a)
        h = page[start:end]
        if k in COMMON:
            common.append(h)
        else:
            blocks.setdefault(k, []).append(h)
    pre = {}
    if D.get("efficiency"):
        title, sub, wbar, secs, dnote, rnote = _eff_secs(D)
        for sid, h in secs:
            if sid == "status":
                continue  # the tiles are the report's own tabs now
            if sid == "method":
                sid = "eff-method"
                h = h.replace('<section id="method"><h2>این عددها چگونه ساخته می‌شوند</h2>', '<section id="eff-method"><h2>روش تحلیل کارایی</h2>', 1)
            blocks.setdefault(sid, []).append(h)
        pre["sessions"] = rnote
        pre["efficiency"] = rnote + dnote
    panes, bar = [], []
    for k, title, ids in TABS:
        body = "".join(h for sid in ids for h in blocks.pop(sid, []))
        if k == "method":
            body += "".join(h for hs in blocks.values() for h in hs)  # anything not placed above
            body = re.sub(r'<section\b[^>]*\bid="([a-z-]+)"[^>]*>.*?</section>', lambda m: _mfold(m.group(0), m.group(1)), body, flags=re.S)
        if not body.strip():
            continue
        t = f"<!--keep-->{esc(title)}<!--/keep-->" if k == "funds" else esc(title)  # a project here, not a system
        bar.append(f'<a href="#tab-{k}" data-tab="{k}" role="tab">{t}</a>')
        panes.append(f'<div class="tabp" id="pane-{k}" data-tab="{k}" role="tabpanel"><h2 class="tabh">{t}</h2>{pre.get(k, "")}{body}</div>')
    bar.append('<a href="#tab-all" data-tab="all" role="tab" class="all" title="همهٔ زبانه‌ها در یک صفحه، برای چاپ یا جست‌وجو">همه</a>')
    tabs = f'<nav class="tabbar" role="tablist" aria-label="موضوع‌های گزارش">{"".join(bar)}</nav>{"".join(panes)}{TAB_JS}{VT_JS}{PP_JS}'
    a, b = tp.inner
    out = page[:a] + "\n" + "\n".join(common) + "\n" + tabs + "\n" + page[b:]
    return out.replace("</head>", TAB_CSS + "</head>", 1)


TEMPLATE = r'''
<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>@@TITLE@@ | @@SITE@@</title>
<style>
:root{
  color-scheme:light;
  --page:#f9f9f7; --surface:#fcfcfb; --ink:#0b0b0b; --ink2:#52514e; --muted:#6e6c66; --grid:#e1e0d9; --axis:#c3c2b7; --border:rgba(11,11,11,.10);
  --s1:#2a78d6; --s2:#eb6834; --s3:#1baf7a; --s4:#eda100; --so:#898781; --bar:#6f6e69;
  --s5:#8b5cd6; --s6:#0e9fb8; --s7:#d23f5a; --s8:#9c6b3c; --s9:#c44fae; --s10:#6f9a1a;
  --crit:#d03b3b; --crit-bg:#fbeaea; --crit-ink:#8f1f1f; --warn-bg:#fdf3dc; --ok-bg:#e8f4ea; --neutral-bg:#efeeea;
  --hatch:rgba(11,11,11,.0);
  --font:Vazirmatn,"Segoe UI",Tahoma,"Noto Sans Arabic","Noto Naskh Arabic",system-ui,-apple-system,sans-serif;
}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){
  color-scheme:dark;
  --page:#0d0d0d; --surface:#1a1a19; --ink:#ffffff; --ink2:#c3c2b7; --muted:#a09f96; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10);
  --s1:#3987e5; --s2:#d95926; --s3:#199e70; --s4:#c98500; --so:#898781; --bar:#a8a79c;
  --s5:#a47de6; --s6:#26b4cc; --s7:#e45c74; --s8:#b98a5a; --s9:#d873c3; --s10:#8db83a;
  --crit:#e25d5d; --crit-bg:#2b1717; --crit-ink:#ffb4b4; --warn-bg:#2b2412; --ok-bg:#14261a; --neutral-bg:#222221;
}}
:root[data-theme="dark"]{
  color-scheme:dark;
  --page:#0d0d0d; --surface:#1a1a19; --ink:#ffffff; --ink2:#c3c2b7; --muted:#a09f96; --grid:#2c2c2a; --axis:#383835; --border:rgba(255,255,255,.10);
  --s1:#3987e5; --s2:#d95926; --s3:#199e70; --s4:#c98500; --so:#898781; --bar:#a8a79c;
  --s5:#a47de6; --s6:#26b4cc; --s7:#e45c74; --s8:#b98a5a; --s9:#d873c3; --s10:#8db83a;
  --crit:#e25d5d; --crit-bg:#2b1717; --crit-ink:#ffb4b4; --warn-bg:#2b2412; --ok-bg:#14261a; --neutral-bg:#222221;
}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%}
body{margin:0;background:var(--page);color:var(--ink);font:15px/1.75 var(--font);}
.wrap{max-width:1240px;margin:0 auto;padding:20px 16px 56px}
.lat{font-family:"Segoe UI",Consolas,system-ui,sans-serif;unicode-bidi:isolate;direction:ltr}
h1{font-size:1.45rem;line-height:1.4;margin:0 0 4px}
h2{font-size:1.15rem;margin:0 0 4px;line-height:1.5}
.sub{color:var(--ink2);font-size:.86rem;margin:0 0 18px}
.sub .chip{display:inline-block;background:var(--tb-bg,#e3ebf6);color:var(--tb-ink,#1d4f91);border-radius:999px;padding:0 10px;font-weight:600;margin-block:2px}
.brand{display:flex;gap:7px;align-items:center;margin:0 0 6px;color:var(--ink2);font-weight:700;font-size:.9rem}.brand .ico{width:18px;height:18px}
section{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:18px 18px 16px;margin:0 0 16px}
section>.lede{color:var(--ink2);font-size:.9rem;margin:0 0 12px}
.dot{display:inline-block;width:10px;height:10px;border-radius:3px;margin-inline-end:8px;flex:none}
.s1{background:var(--s1)}.s2{background:var(--s2)}.s3{background:var(--s3)}.s4{background:var(--s4)}.so{background:var(--so)}.bar{background:var(--bar)}

/* verdict */
.verdict{display:flex;gap:14px;align-items:flex-start;border-radius:12px;padding:16px 18px;margin:0 0 16px;border:1px solid var(--border);border-inline-start:6px solid var(--muted);background:var(--neutral-bg)}
.verdict.critical{background:var(--crit-bg);border-inline-start-color:var(--crit)}
.verdict.warning{background:var(--warn-bg);border-inline-start-color:var(--s4)}
.verdict.ok{background:var(--ok-bg);border-inline-start-color:var(--s3)}
.verdict .vi{width:30px;height:30px;flex:none;color:var(--crit);margin-top:2px}
.verdict.warning .vi{color:var(--s4)}.verdict.ok .vi,.verdict.none .vi,.verdict.past .vi{color:var(--muted)}
.verdict .vl{font-size:.78rem;font-weight:700;letter-spacing:0;color:var(--crit-ink);margin:0}
.verdict:not(.critical) .vl{color:var(--ink2)}
.verdict h2{font-size:1.2rem;line-height:1.6;margin:0 0 6px}
.verdict p{margin:0;color:var(--ink2);font-size:.93rem}
.verdict.vline{align-items:center;gap:10px;padding:9px 14px;margin:0 0 12px;border-inline-start-width:5px}
.verdict.vline .vi{width:20px;height:20px;margin:0}.verdict.info .vi{color:var(--s1)}
.verdict.vline p{color:var(--ink);font-size:.95rem;font-weight:600;line-height:1.7}
p.note.cw{border-inline-start:3px solid var(--ink2);padding-inline-start:10px;margin:-4px 0 12px}
.tiles.two{grid-template-columns:repeat(2,1fr)}

/* tiles */
.tiles{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin:0 0 12px}
.tile{border:1px solid var(--border);border-radius:10px;padding:10px 12px;background:var(--page)}
.tile .tl{font-size:.8rem;color:var(--ink2)}
.tile .tv{font-size:1.5rem;font-weight:700;line-height:1.35;margin:2px 0}
.tile .ts{font-size:.78rem;color:var(--muted);line-height:1.55}
.tile.crit .tv{color:var(--crit)}
.tile.aging .ts{color:var(--ink2)} .tile.stale .tv{color:var(--ink2)}
.chartbox{position:relative;width:100%;margin:6px 0 4px}
.chartbox svg{display:block;width:100%;height:auto;overflow:visible}
.legend{display:flex;flex-wrap:wrap;gap:6px 18px;font-size:.8rem;color:var(--ink2);margin:6px 0 0}
.legend span{display:inline-flex;align-items:center}
.legend i{display:inline-block;width:18px;height:0;border-top:2px solid var(--ink);margin-inline-end:6px}
.legend i.dash{border-top-style:dashed}.legend i.crit{border-top-color:var(--crit)}
.legend b.band{display:inline-block;width:14px;height:12px;background:var(--crit);opacity:.2;margin-inline-end:6px;border-radius:2px}
.note{font-size:.84rem;color:var(--ink2);margin:10px 0 0}
.empty{color:var(--ink2)}
.prow.idle,tr.idle{color:var(--ink2)}tr.idle .pm{font-size:.8rem;color:var(--muted)}

/* svg text */
svg text{font-family:var(--font);fill:var(--ink2);font-size:11.5px}
svg .t-ink{fill:var(--ink);font-weight:600}
svg .grid{stroke:var(--grid);stroke-width:1}
svg .axis{stroke:var(--axis);stroke-width:1}
svg .line{stroke:var(--ink);stroke-width:2;fill:none;stroke-linejoin:round;stroke-linecap:round}
svg .fc{stroke:var(--ink2);stroke-width:2;fill:none;stroke-dasharray:6 5}
svg .fc.over{stroke:var(--crit)}
svg .lim{stroke:var(--crit);stroke-width:1.5}
svg .band{fill:var(--crit);opacity:.14}
svg .mk{fill:var(--ink);stroke:var(--surface);stroke-width:2}
svg .mkc{fill:var(--crit);stroke:var(--surface);stroke-width:2}
svg .far{fill:var(--bar)}svg .f1{fill:var(--s1)}svg .f2{fill:var(--s2)}svg .f3{fill:var(--s3)}svg .f4{fill:var(--s4)}svg .fo{fill:var(--so)}svg .fb{fill:var(--bar)}svg .fi{fill:var(--ink)}
svg .seg{stroke:var(--surface);stroke-width:2}
svg .future{fill:none;stroke:var(--axis);stroke-dasharray:4 4}
svg .hit{fill:transparent}
svg .line.pre{stroke:var(--muted);stroke-dasharray:5 4}
svg .line.e1,svg .line.e2{stroke:var(--ink2);stroke-width:1.8;opacity:.8}svg .line.e1{stroke-dasharray:7 5}svg .line.e2{stroke-dasharray:1.5 4}
svg .dmk{stroke:var(--ink);stroke-width:2;stroke-dasharray:5 3}svg .dmk.e2{stroke-dasharray:1.5 3;stroke-linecap:round}
svg text.t-e{fill:var(--ink2);font-size:11px}
svg .ghost{stroke-opacity:.3}.legend i.ghost{opacity:.35}
svg .preband{fill:var(--muted);opacity:.08}
svg .rsl{stroke:var(--ink2);stroke-width:1.5;stroke-dasharray:3 3}
svg .ttl{stroke:var(--h3);stroke-width:1.5;fill:none}svg .ttl.f{stroke-opacity:.4}svg .ttl.pre{stroke-opacity:.35}
svg .gpa{fill:var(--crit);fill-opacity:.16;stroke:none}svg .gpb{fill:var(--s3);fill-opacity:.16;stroke:none}
.legend i.ttl{border-top:1.5px solid var(--h3)}.legend b.gpa,.legend b.gpb{display:inline-block;width:14px;height:12px;margin-inline-end:6px;border-radius:2px;background:var(--crit);opacity:.3}.legend b.gpb{background:var(--s3)}
.pace-gap{font-weight:700}.pace-gap.ahead{color:var(--crit)}.pace-gap.behind{color:var(--s3)}
svg .mkp{fill:var(--muted);stroke:var(--surface);stroke-width:2}
svg .dpre{opacity:.38}svg .dpart{opacity:.45}
.legend i.pre{border-top-color:var(--muted)}

/* project rows */
.phead,.prow{display:grid;grid-template-columns:minmax(0,1.7fr) minmax(0,1fr) minmax(0,1.6fr) minmax(0,1.6fr) minmax(0,.8fr) minmax(0,1.25fr);gap:6px 16px;align-items:center}
.phead{font-size:.78rem;color:var(--muted);border-bottom:1px solid var(--grid);padding:0 0 6px}
.prow{padding:11px 0;border-bottom:1px solid var(--grid)}
.prow:last-of-type{border-bottom:0}
.pn{display:flex;flex-wrap:wrap;align-items:center;gap:0 0;line-height:1.5}
.pn .lat{font-weight:600}
.pn .pm{flex-basis:100%;font-size:.76rem;color:var(--muted);padding-inline-start:18px}
.pp b{display:block;font-size:1.15rem;line-height:1.35}.pp span{font-size:.78rem;color:var(--muted)}
.pb{display:flex;align-items:center;gap:8px}
.pb em{font-style:normal;font-size:.88rem;min-width:3.2em}
.track{flex:1;height:10px;background:var(--grid);border-radius:3px;overflow:hidden;position:relative}
.track i{display:block;height:100%;border-radius:0 3px 3px 0}
html[dir=rtl] .track i{border-radius:3px 0 0 3px}
.track i.hatch{background-color:transparent;position:relative;box-shadow:inset 0 0 0 1.5px var(--hc,var(--ink2))}
.track i.hatch.s1{--hc:var(--s1);background-image:repeating-linear-gradient(45deg,var(--s1) 0 2px,transparent 2px 5px)}
.track i.hatch.s2{--hc:var(--s2);background-image:repeating-linear-gradient(45deg,var(--s2) 0 2px,transparent 2px 5px)}
.track i.hatch.s3{--hc:var(--s3);background-image:repeating-linear-gradient(45deg,var(--s3) 0 2px,transparent 2px 5px)}
.track i.hatch.s4{--hc:var(--s4);background-image:repeating-linear-gradient(45deg,var(--s4) 0 2px,transparent 2px 5px)}
.track i.hatch.so{--hc:var(--so);background-image:repeating-linear-gradient(45deg,var(--so) 0 2px,transparent 2px 5px)}
.track i.hatch{background-color:transparent}
.ps,.pw{font-size:.9rem}
.pw{color:var(--ink2)}

/* models */
.mrow{display:grid;grid-template-columns:minmax(120px,190px) 1fr minmax(0,16em);gap:8px 14px;align-items:center;padding:7px 0}
.mn{font-size:.86rem;direction:ltr;text-align:right}
.mv b{font-size:.95rem;font-weight:600}.mv small{display:block;color:var(--muted);font-size:.76rem;line-height:1.4}

/* tables */
table{border-collapse:collapse;width:100%;font-size:.86rem}
th,td{padding:6px 8px;text-align:start;border-bottom:1px solid var(--grid);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:.78rem}
td.n{font-variant-numeric:tabular-nums}
details{margin:10px 0 0}
summary{cursor:pointer;color:var(--ink2);font-size:.84rem}
details>.inner{margin-top:8px;overflow-x:auto}
div.inner{overflow-x:auto;max-width:100%}
a{color:inherit}

/* sessions */
.shead,.srow{display:grid;grid-template-columns:minmax(0,3fr) minmax(0,1.1fr) minmax(0,2.2fr) minmax(0,.9fr) minmax(0,.9fr) 5.5em;gap:4px 14px;align-items:center}
.shead{font-size:.78rem;color:var(--muted);border-bottom:1px solid var(--grid);padding:0 0 6px}
.srow{padding:9px 0;border-bottom:1px solid var(--grid);font-size:.88rem}
.srow:last-of-type{border-bottom:0}
.sk{display:flex;align-items:flex-start;gap:0}
.sk .rk{min-width:1.8em;color:var(--muted);font-size:.8rem;padding-top:1px}
.sk .dot{margin-top:7px}
.sk .sx{display:flex;flex-direction:column;align-items:flex-start;min-width:0}
.sk .st{font-weight:600;display:block}.sk .sp{color:var(--muted);font-size:.78rem;display:block;line-height:1.5}
.sv b{display:block;line-height:1.35}.sv span{font-size:.76rem;color:var(--muted)}
.sd,.sr,.sa{color:var(--ink2);font-size:.84rem}
.sid{font-family:Consolas,monospace;font-size:.78rem;color:var(--muted);text-align:left}

ul.method{margin:0;padding-inline-start:1.2em}
ul.method li{margin:0 0 6px;font-size:.9rem;color:var(--ink2)}
ul.method b{color:var(--ink);font-weight:600}
.tech{background:transparent;border-style:dashed;padding:12px 18px}
.tech h2{font-size:.9rem;color:var(--muted);font-weight:600}
.tech,.tech *{font-size:.78rem}
.tech dl{margin:8px 0 0;color:var(--muted)}
.tech dt{float:right;clear:right;width:8.5em;font-weight:600}
.tech dd{margin:0 0 6px;padding-inline-start:9em;line-height:1.7;overflow-wrap:anywhere}
.tech details{margin:0}.tech summary{color:var(--muted)}

/* stacked bars (models by project, projects by model, token types) */
:root{--m1:#e87ba4;--m2:#008300;--m3:#4a3aa7;--mo:#a8a79c;--t1:#86b6ef;--t2:#3987e5;--t3:#104281}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){--m1:#d55181;--m2:#008300;--m3:#9085e9;--mo:#6f6e69;--t1:#86b6ef;--t2:#3987e5;--t3:#184f95}}
:root[data-theme="dark"]{--m1:#d55181;--m2:#008300;--m3:#9085e9;--mo:#6f6e69;--t1:#86b6ef;--t2:#3987e5;--t3:#184f95}
.m1{background:var(--m1)}.m2{background:var(--m2)}.m3{background:var(--m3)}.mo{background:var(--mo)}
.t1{background:var(--t1)}.t2{background:var(--t2)}.t3{background:var(--t3)}
.old{background-image:repeating-linear-gradient(45deg,var(--surface) 0 2px,transparent 2px 6px)}
.hb{height:14px;width:100%}
.hbt{display:flex;gap:2px;height:100%}
.hbt i{display:block;height:100%;min-width:3px}
.hbt i:first-child{border-radius:0 4px 4px 0}.hbt i:last-child{border-radius:4px 0 0 4px}.hbt i:only-child{border-radius:4px}
.legend.sw{margin:0 0 8px}
.badge{display:inline-block;font-size:.7rem;line-height:1.5;padding:0 6px;margin-inline-start:6px;border-radius:4px;background:var(--warn-bg);color:var(--ink2);border:1px solid var(--border)}
.callout{border-radius:12px;padding:14px 18px;margin:0 0 16px;border:1px solid var(--border);border-inline-start:6px solid var(--s4);background:var(--warn-bg)}
.callout.hidden-note{border-inline-start-color:var(--so);background:var(--neutral-bg)}
.callout h2{font-size:1.05rem;margin:0 0 6px}.callout ul{margin:0;padding-inline-start:1.2em;color:var(--ink2);font-size:.9rem}
.callout .vl{font-size:.78rem;font-weight:700;color:var(--ink2);margin:0}
h3{font-size:.95rem;margin:14px 0 4px;color:var(--ink2)}
table.tt{margin:0 0 12px}
.note.reset{border-inline-start:3px solid var(--s4);padding-inline-start:10px}
/* day x hour heatmap: one blue hue, light to dark (dark mode: dark to light) */
:root{--h0:#ecebe5;--h1:#c4daf5;--h2:#86b6ef;--h3:#3987e5;--h4:#1f63b8;--h5:#104281}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){--h0:#262624;--h1:#173a63;--h2:#1f5596;--h3:#2f74c9;--h4:#5b9ae6;--h5:#a9cdf5}}
:root[data-theme="dark"]{--h0:#262624;--h1:#173a63;--h2:#1f5596;--h3:#2f74c9;--h4:#5b9ae6;--h5:#a9cdf5}
svg .hm.h0{fill:var(--h0)}svg .hm.h1{fill:var(--h1)}svg .hm.h2{fill:var(--h2)}svg .hm.h3{fill:var(--h3)}svg .hm.h4{fill:var(--h4)}svg .hm.h5{fill:var(--h5)}
.legend.hlg{gap:6px 4px;align-items:center}.legend.hlg i{width:16px;height:12px;border:0;border-radius:2px;margin:0}
.legend.hlg i.h0{background:var(--h0)}.legend.hlg i.h1{background:var(--h1)}.legend.hlg i.h2{background:var(--h2)}.legend.hlg i.h3{background:var(--h3)}.legend.hlg i.h4{background:var(--h4)}.legend.hlg i.h5{background:var(--h5)}
.legend.hlg .gap{margin-inline-start:14px}
table.heat td,table.heat th{padding:3px 5px;font-size:.72rem;text-align:center;white-space:nowrap}
#tip{position:fixed;z-index:9;pointer-events:none;background:var(--ink);color:var(--surface);border-radius:6px;padding:6px 9px;font-size:.78rem;line-height:1.55;max-width:280px;display:none;white-space:pre-line}

@media (max-width:760px){
  .phead,.shead{display:none}
  .prow{grid-template-columns:1fr 1fr;gap:8px 14px;padding:14px 0}
  .prow .pn{grid-column:1/2}.prow .pp{grid-column:2/3;text-align:end}
  .prow .pb{grid-column:1/-1}
  .prow [data-label]::before,.srow [data-label]::before{content:attr(data-label);display:block;font-size:.72rem;color:var(--muted);line-height:1.4}
  .prow .pb[data-label]{flex-wrap:wrap}.prow .pb[data-label]::before{flex-basis:100%}
  .prow .ps,.prow .pw{grid-column:auto}
  .srow{grid-template-columns:1fr 1fr;padding:12px 0}
  .srow .sk{grid-column:1/-1}
  .srow .sd{grid-column:1/-1}
  .srow .sid{grid-column:1/-1;text-align:right;direction:ltr}
  .srow .sv{grid-column:auto}
  .mrow{grid-template-columns:1fr auto;gap:2px 10px}
  .mrow .mn{grid-column:1/2;text-align:right}.mrow .mb{grid-column:1/-1;grid-row:2}.mrow .mv{grid-column:2/3;grid-row:1;text-align:end}
  .tech dt{float:none;width:auto}.tech dd{padding-inline-start:0}
  section{padding:14px 14px 12px}
  .verdict{padding:14px}.verdict .vi{width:24px;height:24px}
}
@media (max-width:640px){.tiles{grid-template-columns:1fr 1fr}.verdict h2{font-size:1.02rem}.verdict p{font-size:.88rem}}
@media (max-width:460px){
  .tiles{grid-template-columns:1fr 1fr;gap:8px}
  .tile .tv{font-size:1.2rem}
  h1{font-size:1.25rem}
}
@media print{body{background:#fff}section{break-inside:avoid}}
</style>
@@EFFCSS@@
</head>
<body>
<div class="wrap">
<header>
<p class="brand">@@SITEICON@@<span>@@SITE@@</span></p>
<h1>@@TITLE@@</h1>
<p class="sub">@@HEADSUB@@</p>
@@XLINKS@@
</header>
@@WBAR@@

@@VLINE@@
@@HIDDEN@@

<section id="forecast">
@@FCHEAD@@
<div class="chartbox" id="c-fc" role="img" aria-label="نمودار مصرف انباشتهٔ هفته و پیش‌بینی تا بازنشانی"></div>
<div class="legend" id="lg-fc"><span><i></i>مصرف انباشته (ثبت‌های همین رایانه)</span><span id="lg-dash"><i class="dash crit"></i>پیش‌بینی با آهنگ ۲۴ ساعت گذشته</span><span><i class="crit"></i>سقف ۱۰۰٪</span><span id="lg-band"><b class="band"></b>پس از رسیدن به سقف تا بازنشانی</span><span id="lg-pre"><i class="dash pre"></i>پیش از بازنشانی رایگان؛ دیگر حساب نمی‌شود</span><span id="lg-real"><i class="ghost"></i>مصرف و پیش‌بینی واقعی (کم‌رنگ)</span><span id="lg-tl"><i class="ttl"></i>گذشت زمان (مصرف یکنواخت تا سقف)</span><span id="lg-pa"><b class="gpa"></b>مصرف جلوتر از زمان</span><span id="lg-pb"><b class="gpb"></b>مصرف عقب‌تر از زمان</span></div>
@@PACENOTE@@
@@TILES@@
<p class="note">@@CALIB@@</p>
@@RESETNOTE@@
</section>
@@OLDBOX@@

@@VALIDSEC@@

@@PSHARE@@

@@MODELSEC@@

@@PROJMODELSEC@@

@@TOKENSEC@@

@@IF_days@@<section id="days">
@@DAYHEAD@@
<p class="lede">@@DAYLEDE@@</p>
<div class="chartbox" id="c-days" role="img" aria-label="مصرف هر روز از پنجره، به درصد ظرفیت هفته و به تفکیک پروژه"></div>
<div class="legend" id="lg-proj"></div>
<details><summary>جدول روزها</summary><div class="inner"><table><thead><tr><th>روز</th><th>@@COLU@@</th><th>انباشته</th><th>@@VAL@@</th><th>پرمصرف‌ترین پروژه</th></tr></thead><tbody>@@DAYROWS@@</tbody></table></div></details>
</section>@@/IF@@

@@IF_hours@@<section id="hours">
@@HOURHEAD@@
<p class="lede">@@HOURLEDE@@ @@PEAKTXT@@</p>
<p class="lede">@@HEATLEDE@@</p>
<div class="chartbox" id="c-heat" role="img" aria-label="نقشهٔ حرارتی مصرف به تفکیک روز و ساعت، با ردیف جمع در بالا"></div>
<div class="legend hlg"><span>بی‌مصرف</span><i class="h0"></i><span class="gap">کم</span><i class="h1"></i><i class="h2"></i><i class="h3"></i><i class="h4"></i><i class="h5"></i><span>زیاد</span></div>
<details><summary>جدول ساعت‌ها</summary><div class="inner"><table><thead><tr><th>ساعت</th><th>@@COLU@@</th><th>@@VAL@@</th></tr></thead><tbody>@@HOURROWS@@</tbody></table></div></details>
<details><summary>جدول روز و ساعت (@@COLU@@)</summary><div class="inner"><table class="heat"><thead><tr><th>روز</th><th>۰۰</th><th>۰۱</th><th>۰۲</th><th>۰۳</th><th>۰۴</th><th>۰۵</th><th>۰۶</th><th>۰۷</th><th>۰۸</th><th>۰۹</th><th>۱۰</th><th>۱۱</th><th>۱۲</th><th>۱۳</th><th>۱۴</th><th>۱۵</th><th>۱۶</th><th>۱۷</th><th>۱۸</th><th>۱۹</th><th>۲۰</th><th>۲۱</th><th>۲۲</th><th>۲۳</th><th>جمع</th></tr></thead><tbody>@@HEATROWS@@</tbody></table></div></details>
</section>@@/IF@@

@@WEEKSEC@@

@@IF_sessions@@<section id="sessions">
<h2>پرمصرف‌ترین نشست‌ها</h2>
<p class="lede">@@SESSNOTE@@</p>
<div class="shead"><span>@@SESSHEAD@@</span><span>@@COLU@@</span><span>بازهٔ فعالیت</span><span>پاسخ‌ها</span><span>زیرعامل</span><span>شناسه</span></div>
@@SESS@@
</section>@@/IF@@

@@COSTSEC@@

<section id="method">
<h2>این عددها چگونه ساخته می‌شوند</h2>
<ul class="method">@@METHOD@@</ul>
</section>

@@IF_files@@<section id="files">
<h2>فایل‌های تولیدشده</h2>
<p class="lede">همهٔ فایل‌ها کنار همین گزارش، در پوشهٔ همین هفته هستند.</p>
<table><thead><tr><th>فایل</th><th>محتوا</th></tr></thead><tbody>@@FILES@@</tbody></table>
</section>@@/IF@@

<section class="tech" id="tech">
<h2>جزئیات فنی</h2>
@@TECH@@
</section>
</div>
<div id="tip"></div>

<script type="application/json" id="data">@@DATA@@</script>
<script>
(function(){
"use strict";
var D=JSON.parse(document.getElementById("data").textContent);
var FAD="۰۱۲۳۴۵۶۷۸۹";
function fa(n,d){d=d||0;var s=Number(n).toFixed(d);var neg=s[0]==="-";if(neg)s=s.slice(1);var p=s.split(".");
 p[0]=p[0].replace(/\B(?=(\d{3})+(?!\d))/g,"٬");s=p.join("٫").replace(/\d/g,function(c){return FAD[+c]});return (neg?"−":"")+s}
var HAS=D.rate!==null&&D.rate!==undefined;
function CMPON(){var c=document.documentElement.getAttribute("data-cmp")||"0";return (D.cmp||[]).filter(function(x){return c.indexOf(String(x.k))>=0})}
function val(p){return HAS?p/D.rate:p} // usd -> chart unit
function unit(v,d){return HAS?fa(v,d===undefined?1:d)+"٪":fa(v,0)+" دلار"}
function lab(v){return HAS?fa(v,1):fa(v,0)}
function nice(m){var raw=m/4;if(!(raw>0))return 1;var p=Math.pow(10,Math.floor(Math.log(raw)/Math.LN10)),c=[1,2,5,10],i;for(i=0;i<4;i++){if(c[i]*p>=raw*0.999)return c[i]*p}return 10*p}
function ticks(ymax,step){var a=[],n=Math.round(ymax/step),i;for(i=0;i<=n;i++)a.push(Math.round(i*step*1e6)/1e6);return a}
function tf(v,step){return fa(v,step<1?1:0)}
var NS="http://www.w3.org/2000/svg";
function el(t,a,txt){var e=document.createElementNS(NS,t);var rtl=t==="text"&&txt!==undefined&&/[؀-ۿ]/.test(txt);
 for(var k in a){var v=a[k];if(rtl&&k==="text-anchor")v=v==="end"?"start":(v==="start"?"end":v);e.setAttribute(k,v)}
 if(rtl){e.style.direction="rtl";if(!a["text-anchor"])e.setAttribute("text-anchor","end")}if(txt!==undefined)e.textContent=txt;return e}
var tip=document.getElementById("tip");
function showTip(e,t){tip.textContent=t;tip.style.display="block";var x=e.clientX,y=e.clientY;var w=tip.offsetWidth;
 var left=Math.min(Math.max(8,x-w/2),window.innerWidth-w-8);tip.style.left=left+"px";tip.style.top=Math.max(8,y-tip.offsetHeight-14)+"px"}
function hideTip(){tip.style.display="none"}
function tipOf(n){var c=document.documentElement.getAttribute("data-cmp");return (c&&c!=="0"&&n.getAttribute("data-tip-"+c))||n.getAttribute("data-tip")}
function bind(n,t){function f(e){e.stopPropagation();showTip(e,t===null?tipOf(n):t)}n.addEventListener("pointermove",f);n.addEventListener("pointerdown",f);n.addEventListener("pointerleave",hideTip)}
document.querySelectorAll("[data-tip]").forEach(function(n){bind(n,null)});
document.addEventListener("scroll",hideTip,{passive:true});

function mount(id,h,build){var box=document.getElementById(id);var w=box.clientWidth||320;var svg=el("svg",{viewBox:"0 0 "+w+" "+h,width:w,height:h,"direction":"ltr"});
 box.innerHTML="";box.appendChild(svg);build(svg,w,h)}

/* ---------- forecast chart ---------- */
function drawForecast(){
 var fcOn=D.state!=="past";
 if(D.state==="none"||!HAS){document.getElementById("c-fc").style.display="none";document.getElementById("lg-fc").style.display="none";return}
 document.getElementById("lg-band").style.display=(D.hit&&fcOn)?"":"none";document.getElementById("lg-dash").style.display=fcOn?"":"none";
 document.getElementById("lg-pre").style.display=D.resetAt?"":"none";document.getElementById("lg-real").style.display=D.lineReal?"":"none";
 ["lg-tl","lg-pa","lg-pb"].forEach(function(i){document.getElementById(i).style.display=D.fine?"":"none"});
 var w=document.getElementById("c-fc").clientWidth||320,narrow=w<520,h=narrow?500:580;
 mount("c-fc",h,function(svg,w,h){
  if(D.state==="none"){return}
  var ml=narrow?34:40,mr=narrow?10:16,mt=14,mb=narrow?28:30;
  var lastv=D.line[D.line.length-1][1];var top=fcOn?Math.max(D.atReset,D.nowEst,lastv):lastv;
  if(D.lineReal){top=Math.max(top,D.lineReal[D.lineReal.length-1][1],fcOn&&D.atResetReal!=null?D.atResetReal:0,fcOn&&D.nowReal!=null?D.nowReal:0)}
  var CM=CMPON().filter(function(c){return c.limit});CM.forEach(function(c){top=Math.max(top,c.limit[c.limit.length-1][1])});
  var ymax=Math.max(110,Math.ceil((top+4)/10)*10);
  var X=function(t){return ml+(t-D.start)/(D.end-D.start)*(w-ml-mr)},Y=function(v){return mt+(1-v/ymax)*(h-mt-mb)};
  [0,25,50,75].forEach(function(v){svg.appendChild(el("line",{x1:ml,x2:w-mr,y1:Y(v),y2:Y(v),class:v?"grid":"axis"}));
    svg.appendChild(el("text",{x:ml-6,y:Y(v)+4,"text-anchor":"end"},fa(v)))});
  svg.appendChild(el("text",{x:ml-6,y:Y(100)+4,"text-anchor":"end",class:"t-ink"},fa(100)));
  D.ticks.forEach(function(t,i){var x=X(t.ms);svg.appendChild(el("line",{x1:x,x2:x,y1:h-mb,y2:h-mb+4,class:"axis"}));
    if(narrow&&i%2===1)return;if(true){svg.appendChild(el("text",{x:x,y:h-mb+17,"text-anchor":i===0?"start":(i===D.ticks.length-1?"end":"middle")},t.label))}});
  if(D.hit){svg.appendChild(el("rect",{x:X(D.hit),y:mt,width:X(D.end)-X(D.hit),height:h-mt-mb,class:"band"}))}
  svg.appendChild(el("line",{x1:ml,x2:w-mr,y1:Y(100),y2:Y(100),class:"lim"}));
  svg.appendChild(el("text",{x:ml+6,y:Y(100)-6,class:"t-ink"},"سقف ۱۰۰٪"));
  var RA=D.resetAt,pre=[],post=[];(D.fine||D.line).forEach(function(p){(RA&&p[0]<RA?pre:post).push(p)});
  var B=RA||D.start,TL=function(t){return Math.max(0,Math.min(100,(t-B)/(D.end-B)*100))},upto=Math.min(D.now,D.end);
  (function(){var pts=post.filter(function(p){return p[0]>=B}),poly=[],side=null,i;
   function close(){if(poly.length<2||!side)return;var d="M"+poly.map(function(q){return X(q[0]).toFixed(1)+" "+Y(q[1]).toFixed(1)}).join("L")+"L"+
     poly.slice().reverse().map(function(q){return X(q[0]).toFixed(1)+" "+Y(q[2]).toFixed(1)}).join("L")+"Z";svg.appendChild(el("path",{d:d,class:side}))}
   for(i=0;i<pts.length;i++){var t=pts[i][0],u=pts[i][1],w=TL(t),s=u>w+1e-9?"gpa":(u<w-1e-9?"gpb":side);
    if(poly.length&&side&&s!==side){var q=poly[poly.length-1],d0=q[1]-q[2],d1=u-w,f=d0!==d1?d0/(d0-d1):0,ct=q[0]+(t-q[0])*f,cu=q[1]+(u-q[1])*f;
     poly.push([ct,cu,cu]);close();poly=[[ct,cu,cu]]}
    poly.push([t,u,w]);side=s}close()})();
  if(RA)svg.appendChild(el("line",{x1:X(D.start),y1:Y(0),x2:X(RA),y2:Y((RA-D.start)/(D.end-D.start)*100),class:"ttl pre"}));
  svg.appendChild(el("line",{x1:X(B),y1:Y(0),x2:X(upto),y2:Y(TL(upto)),class:"ttl"}));
  if(upto<D.end)svg.appendChild(el("line",{x1:X(upto),y1:Y(TL(upto)),x2:X(D.end),y2:Y(100),class:"ttl f"}));
  function pth(a){var d="";a.forEach(function(p,i){d+=(i?"L":"M")+X(p[0]).toFixed(1)+" "+Y(p[1]).toFixed(1)});return d}
  if(RA){var rx=X(RA);svg.appendChild(el("rect",{x:X(D.start),y:mt,width:Math.max(rx-X(D.start),0),height:h-mt-mb,class:"preband"}));
   if(pre.length>1)svg.appendChild(el("path",{d:pth(pre),class:"line pre"}));
   svg.appendChild(el("line",{x1:rx,x2:rx,y1:mt,y2:h-mb,class:"rsl"}));
   svg.appendChild(el("text",{x:rx+5,y:mt+12,"text-anchor":"start",class:"t-ink"},"بازنشانی "+D.resetLabel))}
  if(D.lineReal){svg.appendChild(el("path",{d:pth(D.lineReal),class:"line ghost"}));
   if(fcOn&&D.nowReal!=null&&D.atResetReal!=null){var lr=D.lineReal[D.lineReal.length-1];
    svg.appendChild(el("path",{d:"M"+X(lr[0]).toFixed(1)+" "+Y(lr[1]).toFixed(1)+"L"+X(D.now).toFixed(1)+" "+Y(D.nowReal).toFixed(1)+"L"+X(D.end).toFixed(1)+" "+Y(D.atResetReal).toFixed(1),class:"fc ghost"}))}}
  /* the windows before, on this one's start (2026-10-24) */
  var ely=[];CM.forEach(function(c){svg.appendChild(el("path",{d:pth(c.limit),class:"line e"+c.k}));var lp=c.limit[c.limit.length-1],y=Y(lp[1])-6;
   ely.forEach(function(q){if(Math.abs(q-y)<13)y=q-13});ely.push(y);svg.appendChild(el("text",{x:X(lp[0])-4,y:y,"text-anchor":"end",class:"t-e"},c.label+" "+fa(lp[1],1)+"٪"))});
  if(post.length>1)svg.appendChild(el("path",{d:pth(post),class:"line"}));
  var last=(D.fine||D.line)[(D.fine||D.line).length-1];
  if(fcOn)svg.appendChild(el("path",{d:"M"+X(last[0]).toFixed(1)+" "+Y(last[1]).toFixed(1)+"L"+X(D.now).toFixed(1)+" "+Y(D.nowEst).toFixed(1)+"L"+X(D.end).toFixed(1)+" "+Y(D.atReset).toFixed(1),class:D.hit?"fc over":"fc"}));
  D.line.forEach(function(p,i){if(i===0||(RA&&p[0]===RA))return;var isPre=RA&&p[0]<RA;var c=el("circle",{cx:X(p[0]),cy:Y(p[1]),r:3.5,class:isPre?"mkp":"mk"});svg.appendChild(c);
    var hit=el("circle",{cx:X(p[0]),cy:Y(p[1]),r:14,class:"hit"});svg.appendChild(hit);bind(hit,(isPre?"پیش از بازنشانی، دیگر حساب نمی‌شود\nمصرف انباشته: ":"مصرف انباشته: ")+fa(p[1],1)+"٪")});
  if(!fcOn)return;
  var nx=X(D.now),ny=Y(D.nowEst);
  svg.appendChild(el("circle",{cx:nx,cy:ny,r:5,class:"mk"}));
  svg.appendChild(el("text",{x:nx-8,y:ny+24,"text-anchor":"end",class:"t-ink"},"اکنون "+fa(D.nowEst,1)+"٪"));
  if(D.hit){var hx=X(D.hit);svg.appendChild(el("circle",{cx:hx,cy:Y(100),r:5,class:"mkc"}));
    svg.appendChild(el("text",{x:hx-8,y:Y(100)-8,"text-anchor":"end",class:"t-ink"},narrow?D.hitLabel:D.hitLabel+" — ۱۰۰٪"))}
  svg.appendChild(el("circle",{cx:X(D.end),cy:Y(D.atReset),r:4.5,class:D.atReset>100?"mkc":"mk"}));
  if(!narrow)svg.appendChild(el("text",{x:w-mr,y:Y(D.atReset)+34,"text-anchor":"end"},"پایان "+fa(D.atReset,1)+"٪"));
 });
}

/* ---------- days chart ---------- */
function drawDays(){
 var w=document.getElementById("c-days").clientWidth||320,narrow=w<520,h=narrow?230:270;
 var Z=document.documentElement.getAttribute("data-lcz")==="now",DD=Z?D.days.filter(function(d){return !d.future}):D.days;
 mount("c-days",h,function(svg,w,h){
  var ml=narrow?30:40,mr=8,mt=22,mb=narrow?44:44;var n=DD.length;
  var CM=CMPON(),vals=DD.map(function(d){return d.future?0:d.v});
  CM.forEach(function(c){DD.forEach(function(d,i){if(c.days[i]!=null)vals.push(c.days[i])})});var ymax=Math.max.apply(null,vals.concat([0.0001]));
  function prevTxt(i){return CM.map(function(c){return c.days[i]!=null?"\n"+c.label+": "+unit(c.days[i]):""}).join("")}
  var step=nice(ymax);ymax=Math.ceil(ymax/step-1e-9)*step;
  var Y=function(v){return mt+(1-v/ymax)*(h-mt-mb)},bw=(w-ml-mr)/n,bar=Math.min(52,bw*.62);
  ticks(ymax,step).forEach(function(v){svg.appendChild(el("line",{x1:ml,x2:w-mr,y1:Y(v),y2:Y(v),class:v?"grid":"axis"}));svg.appendChild(el("text",{x:ml-6,y:Y(v)+4,"text-anchor":"end"},tf(v,step)))});
  if(!HAS)svg.appendChild(el("text",{x:ml-6,y:mt-10,"text-anchor":"end"},"دلار"));
  DD.forEach(function(d,i){var cx=ml+bw*(i+.5),x0=cx-bar/2;
   var mk=CM.map(function(c){var pv=c.days[i];return pv==null?null:el("line",{x1:x0-3,x2:x0+bar+3,y1:Y(pv),y2:Y(pv),class:"dmk e"+c.k})});
   if(d.future){var fr=el("rect",{x:x0,y:Y(ymax*.12),width:bar,height:Y(0)-Y(ymax*.12),rx:3,class:"future"});svg.appendChild(fr);if(CM.length)bind(fr,d.label+"\nهنوز نرسیده"+prevTxt(i));
     mk.forEach(function(m){if(m)svg.appendChild(m)});
     svg.appendChild(el("text",{x:cx,y:h-mb+16,"text-anchor":"middle"},d.label));svg.appendChild(el("text",{x:cx,y:h-mb+31,"text-anchor":"middle"},"هنوز نرسیده"));return}
   var acc=0,tot=d.v;
   d.by.forEach(function(v,k){if(!v)return;var vv=v;var y1=Y(acc),y2=Y(acc+vv);acc+=vv;
     var r=el("rect",{x:x0,y:y2,width:bar,height:Math.max(y1-y2,1),class:"seg f"+(D.proj[k].c==="so"?"o":D.proj[k].c.slice(1))+(d.pre?" dpre":"")+(d.partial?" dpart":"")});svg.appendChild(r);
     bind(r,D.proj[k].name+" · "+d.label+"\n"+unit(vv)+(d.pre?"\nپیش از بازنشانی رایگان":"")+prevTxt(i))});
   mk.forEach(function(m){if(m)svg.appendChild(m)});
   svg.appendChild(el("text",{x:cx,y:Y(acc)-6,"text-anchor":"middle",class:"t-ink"},lab(tot)));
   svg.appendChild(el("text",{x:cx,y:h-mb+16,"text-anchor":"middle"},d.label));
   if(d.partial)svg.appendChild(el("text",{x:cx,y:h-mb+31,"text-anchor":"middle"},"تا اکنون"));
   else if(d.pre&&!narrow)svg.appendChild(el("text",{x:cx,y:h-mb+31,"text-anchor":"middle"},"پیش از بازنشانی"));
  });
 });
 var lg=document.getElementById("lg-proj");if(!lg.children.length){var oth=0;D.proj.forEach(function(p){if(p.c==="so"){oth++;return}var s=document.createElement("span");s.innerHTML='<span class="dot '+p.c+'"></span>';var b=document.createElement("bdi");b.className="lat";b.textContent=p.name;s.appendChild(b);lg.appendChild(s)});if(oth){var so=document.createElement("span");so.innerHTML='<span class="dot so"></span>';so.appendChild(document.createTextNode("سایر ("+fa(oth)+" پروژه)"));lg.appendChild(so)}}
}

/* ---------- day x hour heatmap ---------- */
function drawHeat(){
 if(!D.heat||!D.heat.length)return;
 var HR=document.documentElement.getAttribute("data-lcz")==="now"?D.heat.filter(function(r){return r.v.some(function(v){return v!==null})}):D.heat;
 var w=document.getElementById("c-heat").clientWidth||320,narrow=w<560,n=HR.length,ch=narrow?18:22,mt=20,mb=4,gap=8,h=mt+(n+1)*ch+gap+mb;
 mount("c-heat",h,function(svg,w,h){
  var ml=narrow?50:118,mr=4,cw=(w-ml-mr)/24,m=D.heatMax||1,hs=D.hours||[],tm=Math.max.apply(null,hs.concat([0]))||1;
  var lvl=function(v,m){return v>0?Math.max(1,Math.min(5,Math.ceil(Math.sqrt(v/m)*5))):0};
  for(var i=0;i<24;i++){if(narrow?i%3:i%2)continue;svg.appendChild(el("text",{x:ml+cw*(i+.5),y:mt-7,"text-anchor":"middle"},fa(i)))}
  /* the total of every hour on top, on its own scale (2026-10-13, row 20 of the site plan: the hours' column chart said the same) */
  svg.appendChild(el("text",{x:ml-6,y:mt+ch/2+4,"text-anchor":"end",class:"t-ink"},"جمع"));
  hs.forEach(function(v,i){var c=el("rect",{x:ml+cw*i+1,y:mt+1,width:Math.max(cw-2,1),height:ch-2,rx:2,class:"hm h"+lvl(v,tm)});svg.appendChild(c);
   bind(c,"جمع، ساعت "+fa(i)+" تا "+fa(i+1)+"\n"+(v>0?unit(v,v<1?2:1)+(HAS&&D.hoursUsd?"\n"+fa(D.hoursUsd[i],0)+(D.real?" دلار":" دلار ارزش API"):""):"بی‌مصرف"))});
  HR.forEach(function(r,j){var y=mt+ch+gap+j*ch;
   svg.appendChild(el("text",{x:ml-6,y:y+ch/2+4,"text-anchor":"end"},narrow?r.short:r.label));
   r.v.forEach(function(v,i){if(v===null)return;var lv=lvl(v,m);
    var c=el("rect",{x:ml+cw*i+1,y:y+1,width:Math.max(cw-2,1),height:ch-2,rx:2,class:"hm h"+lv});svg.appendChild(c);
    bind(c,r.label+"، ساعت "+fa(i)+" تا "+fa(i+1)+"\n"+(v>0?unit(v,v<1?2:1)+(HAS?"\n"+fa(r.usd[i],0)+(D.real?" دلار":" دلار ارزش API"):""):"بی‌مصرف"))});
  });
 });
}
function all(){drawForecast();if(document.getElementById("c-days"))drawDays();if(document.getElementById("c-heat"))drawHeat()}
all();var t0=0;window.addEventListener("resize",function(){clearTimeout(t0);t0=setTimeout(all,80)});
if(window.ResizeObserver){}
})();
</script>
@@COPYJS@@
</body>
</html>
'''
