"""Local report viewer: the same report pages, for any period, chosen at the top of the page.

  pythonw report_server.py            (started at logon by the scheduled task; see install-scheduled-task.ps1)
  python report_server.py --open      (start it by hand and open the browser)

Listens on 127.0.0.1 only (port `viewer_port` in report-settings.json, default 8765), so nothing outside this computer can
reach it. Paths: / (the report, in topic tabs chosen by the #tab-… fragment), /download (the same page as a standalone file,
without the picker), /status (what the cache holds, as JSON); /efficiency, the separate efficiency page until the topic tabs,
now redirects to /. Query string: type = claude_week (default) | billing | day | shamsi_week | shamsi_month | custom; offset =
periods back (0 = current); from / to = Jalali dates for custom; view = full | system; m = new (the «what if» view); a = an
account; p = one or more projects, their ids joined by "." (the picker «پروژه», 2026-10-10: every figure of the page is
then those projects' while the limit stays the account's). /font/vazirmatn.woff2 is the page font.

Built periods are kept in memory (CACHE). A past period stays until prices.json or report-settings.json changes; a current
one is rebuilt when new log lines reach it or the official number changes, and at least every few minutes so its clock
stays right. A background thread reads new log lines every minute while the viewer is being used (every ten minutes
otherwise) and rebuilds the current and previous period of every type, so a page usually comes from memory.
"""
import argparse
import ctypes
import hashlib
import html
import json
import math
import os
import pickle
import re
import sys
import threading
import time
import traceback
import urllib.parse
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pulse import jalali, report_render  # noqa: E402
from pulse import usage_engine as eng  # noqa: E402

LOCK = threading.RLock()  # the cache and the ledger refresh; builds run outside it (2026-10-07), so a page never waits for another one's build
LEDGER = [eng.LEDGER]
TYPES = [("claude_week", "پنجرهٔ هفتگی اشتراک"), ("billing", "پنجرهٔ ماهیانهٔ اشتراک"), ("day", "روزانه"), ("shamsi_week", "هفتهٔ شمسی"),
         ("shamsi_month", "ماه شمسی"), ("custom", "بازهٔ زمانی دلخواه")]

CACHE = {}           # key -> {"data", "end", "current", "anchor", "built", "used", "dirty"}
CACHE_MAX = 40       # entries; a month's data dict is a few MB
STATE = {"refreshed": 0.0, "stamp": None, "live_ms": None, "used": 0.0, "marks": 0,  # marks: bumped whenever entries are marked dirty
         "req": 0.0, "last_key": None}  # req: when a page request last began or ended; last_key: the period it showed
NO_BG = [True]        # no background thread (--no-prewarm): nothing would rebuild a stale page, so it is rebuilt before it is served
ACTIVE_FOR = 30 * 60  # the viewer counts as in use for this long after a request
WARM_FOR = 24 * 3600  # a period viewed in the last day is kept built like the prewarmed ones (a system's own page, an older month)
MAX_AGE = 5 * 60      # a current period older than this is rebuilt in the background ...
MAX_AGE_SYNC = 10 * 60  # ... and older than this before it is served
STALE_MAX = 30 * 60   # a dirty or aged entry built less than this long ago is served at once and rebuilt behind the page
ACTIVE_GAP = 0        # a stale entry viewed in the last ACTIVE_FOR is rebuilt in the background at most this often ...
IDLE_GAP = 0          # ... and one not viewed since at most this often (both 0 here; the central server's in its setup, 2026-10-22)
WARM_GAP = 10 * 60    # a period kept built only because it was viewed in the last WARM_FOR, not the one viewed last, at most this often
QUIET = 3.0           # the background thread starts no build within this many seconds of a request (2026-10-24, see background)
ONE = threading.RLock()  # one build at a time (2026-10-22): each holds weeks of records, and two at once stacked their memory
WAITING = [0]         # requests waiting for ONE: the background thread lets them go first
WAKE = threading.Event()  # tells the background thread to rebuild now (a stale page was just served)
MEM_WARN = 0.8        # a line in the run log when the container's memory passes this share of its limit (mem_status)
try:  # glibc keeps the memory a build freed; malloc_trim hands it back (on Linux only, where the central server runs)
    TRIM = ctypes.CDLL("libc.so.6").malloc_trim if sys.platform.startswith("linux") else None
except (OSError, AttributeError):
    TRIM = None
FONT_URL = "/font/vazirmatn.woff2"  # served pages load the font from here; a saved page embeds it

# The bar above a page (2026-10-13, rows 26 to 28 of the site plan): a site line with the site's name on the right and the
# pages of the site on the left, then two light rows in the tab bar's blue, «بازه» (which period) and «نما» (how much of it:
# system, account, projects, the «what if» view), the second folded behind «فیلترها» on a phone. Until then it was one dark
# blue bar of three rows, with the site's pages on the third.
NAV_CSS = """<style>
:root{--nav-bg:#e3ebf6;--nav-ink:#1d4f91;--nav-strong:#1d4f91;--nav-ctl:#ffffff;--nav-line:rgba(29,79,145,.24);--nav-hover:#d2dff0;--nav-mut:#55627a}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])){--nav-bg:#152338;--nav-ink:#cfe0f7;--nav-strong:#8db7f0;--nav-ctl:#1d2d45;
 --nav-line:rgba(169,198,238,.22);--nav-hover:#1d3150;--nav-mut:#9aa8bd}}
:root[data-theme="dark"]{--nav-bg:#152338;--nav-ink:#cfe0f7;--nav-strong:#8db7f0;--nav-ctl:#1d2d45;--nav-line:rgba(169,198,238,.22);--nav-hover:#1d3150;--nav-mut:#9aa8bd}
.site{display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding:0 2px 12px;margin:0 0 14px;border-bottom:1px solid var(--nav-line);font-size:.95rem}
.site .sp{flex:1}
.site a.brand{display:inline-flex;gap:8px;align-items:center;color:var(--nav-strong);text-decoration:none;font-weight:800;font-size:1.1rem;white-space:nowrap}
.site a.brand .ico{width:24px;height:24px}
.site a.sl{color:var(--nav-strong);text-decoration:none;border:1px solid var(--nav-line);border-radius:9px;padding:5px 12px;white-space:nowrap;font-weight:600;font-size:.9rem;line-height:1.5}
.site a.sl:hover{background:var(--nav-hover)}
.site a.sl[aria-current]{background:var(--nav-bg)}
.site .who{color:var(--nav-mut);font-size:.88rem;white-space:nowrap}
nav.pick{display:flex;flex-wrap:wrap;gap:10px;align-items:center;background:var(--nav-bg);color:var(--nav-ink);border:1px solid var(--nav-line);border-radius:14px;
 padding:10px 14px;margin:0 0 18px;font-size:.96rem}
nav.pick .pr{display:flex;flex-wrap:wrap;gap:8px;align-items:center;flex-basis:100%;min-width:0}
nav.pick .pr2{border-top:1px solid var(--nav-line);padding-top:10px}
nav.pick form{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:0}
nav.pick .lab{font-weight:700;white-space:nowrap;min-width:2.6em;color:var(--nav-strong)}
nav.pick select,nav.pick input,nav.pick button,nav.pick a{font:inherit;font-size:.93rem;border-radius:9px;padding:6px 12px;line-height:1.4}
nav.pick select{color:#0b0b0b;background:#ffffff;border:1px solid var(--nav-line);font-weight:700;padding-inline-end:26px;cursor:pointer}
nav.pick input{width:7.5em;direction:ltr;text-align:center;color:#0b0b0b;background:#ffffff;border:1px solid var(--nav-line)}
nav.pick label{white-space:nowrap}
nav.pick button{cursor:pointer;color:#ffffff;background:#1d4f91;border:0;font-weight:700}
nav.pick a{color:var(--nav-ink);text-decoration:none;border:1px solid var(--nav-line);background:var(--nav-ctl);white-space:nowrap;font-weight:600}
nav.pick a:hover{background:var(--nav-hover)}
nav.pick a.off{opacity:.38;pointer-events:none}
nav.pick a.tog{background:transparent}
nav.pick a.scn.on{background:#f2b33d;color:#2b1d00;border-color:#f2b33d}
nav.pick .sp{flex:1}
nav.pick button.fbtn{display:none;background:var(--nav-ctl);color:var(--nav-ink);border:1px solid var(--nav-line)}
nav.pick button.fbtn.on{background:#f2b33d;color:#2b1d00;border-color:#f2b33d}
nav.pick details.ppick{position:relative}
nav.pick details.ppick>summary{list-style:none;cursor:pointer;display:inline-flex;gap:8px;align-items:center}
nav.pick details.ppick>summary::-webkit-details-marker{display:none}
nav.pick details.ppick>summary b{display:inline-block;background:#fff;color:#0b0b0b;border:1px solid var(--nav-line);border-radius:9px;padding:6px 12px;line-height:1.4;font-size:.93rem;
 max-width:15em;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
nav.pick details.ppick>summary b::after{content:" ▾";font-weight:400}
nav.pick details.ppick.on>summary b{background:#f2b33d;color:#2b1d00;border-color:#f2b33d}
nav.pick details.ppick[open]>summary b{box-shadow:0 0 0 3px rgba(42,120,214,.35)}
nav.pick form.ppop{position:absolute;top:calc(100% + 8px);inset-inline-start:0;z-index:40;display:block;width:min(360px,86vw);background:#fff;
 color:#0b0b0b;color-scheme:light;border-radius:12px;box-shadow:0 10px 30px rgba(0,0,0,.3);padding:10px;font-size:.95rem}
nav.pick .ppl{max-height:min(55vh,420px);overflow:auto;display:flex;flex-direction:column;gap:2px;margin:6px 0}
nav.pick label.ppi{display:flex;gap:10px;align-items:center;padding:6px 8px;border-radius:8px;cursor:pointer;white-space:normal;line-height:1.5}
nav.pick label.ppi:hover{background:#eef3fb}
nav.pick label.ppi[hidden]{display:none}
nav.pick label.ppi input{flex:none;width:18px;height:18px;margin:0;padding:0;accent-color:#1d4f91}
nav.pick label.ppi small{margin-inline-start:auto;color:#5a6577;font-size:.8rem;white-space:nowrap}
nav.pick input.ppf{width:100%;box-sizing:border-box;direction:rtl;text-align:start;border:1px solid #c9d6ea;padding:6px 10px}
nav.pick .ppa{display:flex;flex-wrap:wrap;gap:8px;align-items:center;border-top:1px solid #e3e8f0;padding-top:8px}
nav.pick .ppa button{background:#1d4f91;color:#fff}
nav.pick .ppa a{color:#1d4f91;background:#eef3fb;border-color:#c9d6ea}
nav.pick .ppa span{color:#5a6577;font-size:.82rem}
nav.pick .err{flex-basis:100%;background:#fbeaea;color:#8f1f1f;border-radius:8px;padding:6px 10px;font-size:.88rem}
.dlmsg{position:relative;background:var(--surface,#fff);color:var(--ink,#000);border:1px solid var(--border,#ccc);border-inline-start:4px solid var(--nav-strong);border-radius:10px;
 padding:12px 16px;padding-inline-end:46px;margin:-6px 0 18px;line-height:1.9;font-size:.93rem}
.dlmsg[hidden]{display:none}
.dlmsg p{margin:0 0 6px}.dlmsg ul{margin:0;padding-inline-start:20px}
.dlmsg bdi{direction:ltr;unicode-bidi:isolate;font-family:Consolas,monospace;font-size:.86rem;overflow-wrap:anywhere}
.dlmsg button.x{position:absolute;top:8px;inset-inline-end:8px;width:30px;height:30px;border:0;border-radius:8px;background:transparent;
 color:inherit;font-size:1.25rem;line-height:1;cursor:pointer}
.dlmsg button.x:hover{background:rgba(127,127,127,.18)}
@media (max-width:560px){nav.pick{padding:8px 10px;gap:8px;position:relative}nav.pick .lab{display:none}nav.pick select{flex:1}
 nav.pick button.fbtn{display:inline-block}nav.pick .fold{display:none}nav.pick.fopen .fold{display:flex}
 nav.pick details.ppick{position:static}nav.pick form.ppop{left:10px;right:10px;width:auto}
 .site{gap:6px}.site .who{display:none}.site a.sl{padding:4px 9px;font-size:.85rem}}
@media print{.site,nav.pick{display:none}}
</style>"""

FOLD_JS = """<script>
document.querySelectorAll("nav.pick button.fbtn").forEach(function(b){b.addEventListener("click",function(){
 var o=b.closest("nav").classList.toggle("fopen");b.setAttribute("aria-expanded",o?"true":"false")})});
</script>"""


def site_bar(links=""):
    """The site line: the site's name (a link to the report) and, on the left, `links` (the pages of the site)."""
    return (f'<div class="site"><a class="brand" href="/">{report_render.SITE_ICON}<span>{report_render.SITE_NAME}</span></a>'
            f'<span class="sp"></span>{links}</div>')


DL_JS = """<script>
(function(){
  var a=document.getElementById('dl'),m=document.getElementById('dlmsg');
  if(!a||!m)return;
  a.addEventListener('click',function(){m.hidden=false;});
  function keep(){var h=/^#tab-[a-z]+$/.test(location.hash)?location.hash:"";
   document.querySelectorAll("nav.pick a[href^='/?'],nav.pick a[href='/'],a.scn-go").forEach(function(x){x.setAttribute("href",x.getAttribute("href").split("#")[0]+h)});
   document.querySelectorAll("nav.pick form").forEach(function(f){f.action=f.getAttribute("action").split("#")[0]+h});}
  keep();window.addEventListener("hashchange",keep);
  m.querySelector('button.x').addEventListener('click',function(){m.hidden=true;});
})();
</script>"""


# While a new period is being fetched (2026-10-07; an uncached one can take several seconds, on the central server up to
# fifteen), the page says so: a moving bar along the top, a pill with the seconds counting, the report dimmed and the picker
# disabled. It starts on a change of the type, a submit of the dates and a click on any picker link except «ذخیرهٔ HTML»
# (which downloads, the page stays) and clicks that open a new tab; it is cleared when the browser shows the page again
# from its back-forward cache. A link to the page already shown («اکنون» on the current period) differs only by its
# #tab-… fragment, which the browser treats as a jump within the page and never loads, so the pill spun for ever
# (2026-10-11): such a click reloads the page instead.
LOAD_JS = """<style>
.ldbar{position:fixed;top:0;left:0;right:0;height:4px;z-index:50;overflow:hidden;display:none;background:rgba(29,79,145,.18)}
.ldbar i{position:absolute;top:0;bottom:0;width:35%;background:#2a78d6;animation:ldmove 1.1s ease-in-out infinite}
@keyframes ldmove{0%{left:-35%}100%{left:100%}}
.ldpill{position:fixed;top:14px;left:50%;transform:translateX(-50%);z-index:51;display:none;align-items:center;gap:10px;background:#1d4f91;color:#fff;
 border-radius:999px;padding:9px 18px;font-size:.95rem;font-weight:600;box-shadow:0 4px 18px rgba(0,0,0,.25);white-space:nowrap;border:2px solid rgba(255,255,255,.85)}
.ldpill b{display:inline-block;width:16px;height:16px;border-radius:50%;border:2.5px solid rgba(255,255,255,.35);border-top-color:#fff;animation:ldspin .8s linear infinite}
@keyframes ldspin{to{transform:rotate(360deg)}}
body.loading .ldbar{display:block}body.loading .ldpill{display:flex}
body.loading .wrap>*:not(nav.pick):not(.site){opacity:.35;pointer-events:none;transition:opacity .2s}
body.loading nav.pick{opacity:.7;pointer-events:none}
@media (prefers-reduced-motion:reduce){.ldbar i{animation:none;left:0;width:100%}.ldpill b{animation:none}}
</style>
<div class="ldbar" aria-hidden="true"><i></i></div><div class="ldpill" role="status" aria-live="polite"><b></b><span>در حال بارگذاری نتایج بازهٔ تازه…</span><span class="lds"></span></div>
<script>
(function(){
 var F="۰۱۲۳۴۵۶۷۸۹",timer=null;function fa(n){return String(n).replace(/[0-9]/g,function(d){return F[d]})}
 function start(){if(document.body.classList.contains("loading"))return;document.body.classList.add("loading");
  var t0=Date.now(),s=document.querySelector(".ldpill .lds");
  timer=setInterval(function(){var k=Math.floor((Date.now()-t0)/1000);s.textContent=k>=2?"("+fa(k)+" ثانیه)":""},500)}
 function stop(){document.body.classList.remove("loading");if(timer){clearInterval(timer);timer=null}}
 document.querySelectorAll("nav.pick select").forEach(function(x){x.addEventListener("change",start)});
 document.querySelectorAll("nav.pick form").forEach(function(f){f.addEventListener("submit",start)});
 document.querySelectorAll("nav.pick a,a.scn-go").forEach(function(a){a.addEventListener("click",function(e){
  if(a.id==="dl"||a.classList.contains("off")||a.hasAttribute("download")||e.defaultPrevented||e.button!==0||e.ctrlKey||e.metaKey||e.shiftKey||e.altKey)return;
  var h=a.getAttribute("href")||"";if(!h||h.charAt(0)==="#")return;start();
  if(a.href.split("#")[0]===location.href.split("#")[0]){e.preventDefault();location.reload()}})});
 // the browser gives the picker back the values it had when the reader left the page, so after «بازگشت» the select could say
 // «پنجرهٔ ماهیانهٔ اشتراک» over a weekly page (2026-10-11): put every field back to what the page was served with
 window.addEventListener("pageshow",function(e){if(e.persisted)stop();
  document.querySelectorAll("nav.pick select").forEach(function(x){for(var i=0;i<x.options.length;i++)x.options[i].selected=x.options[i].defaultSelected});
  document.querySelectorAll("nav.pick input").forEach(function(x){if(x.type==="checkbox"||x.type==="radio")x.checked=x.defaultChecked;else x.value=x.defaultValue})});
})();
</script>"""


# A page of a period that is still running reloads itself every few minutes, so new usage shows up without a click: only
# while the tab is visible, not within a minute of the reader scrolling, clicking or typing, and not with text selected or
# a field in focus. The tab (#tab-…) is in the address and survives; the scroll position is put back from sessionStorage.
AUTO_MIN = 3
AUTO_JS = """<script>
(function(){
 var EVERY=@@MS@@,QUIET=60000,K="pulse-scroll",at=Date.now(),last=0;
 ["scroll","click","keydown","touchstart"].forEach(function(t){window.addEventListener(t,function(){last=Date.now()},{passive:true})});
 setInterval(function(){
  if(document.hidden||Date.now()-at<EVERY||Date.now()-last<QUIET)return;
  var sel=window.getSelection&&String(window.getSelection());
  var f=document.activeElement;if(sel||(f&&/^(INPUT|SELECT|TEXTAREA)$/.test(f.tagName)))return;
  try{sessionStorage.setItem(K,JSON.stringify({u:location.href,y:window.scrollY}))}catch(e){}
  location.reload();
 },10000);
})();
</script>"""


# The scroll position a reload saved (AUTO_JS, FRESH_JS) is put back on every page, since the page a reload brings may be one
# without either script.
SCROLL_JS = """<script>
(function(){try{var K="pulse-scroll",v=JSON.parse(sessionStorage.getItem(K)||"null");sessionStorage.removeItem(K);
 if(v&&v.u===location.href)window.addEventListener("load",function(){window.scrollTo(0,v.y)});}catch(e){}})();
</script>"""


# A page served from the cache after new data arrived (the entry is dirty; the background thread rebuilds it, on the central
# server at most every ACTIVE_GAP) says so under the picker (2026-10-22, the owner's request): when it was made, about when
# the fresh one will be ready, and a button «همین حالا بساز» that builds it at once (/rebuild) and reloads. While it waits it
# asks /fresh every 20 seconds, and when the background thread has built a newer one it reloads to show it (until
# 2026-11-19 it turned green and offered a button for that).
FRESH_CSS = """<style>
.fresh{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;background:#fff6e0;color:#4a3500;border:1px solid #f2c96b;border-radius:12px;
 padding:8px 14px;margin:-8px 0 18px;font-size:.92rem;line-height:1.7}
.fresh .ft{flex:1;min-width:14em}.fresh .fs{font-weight:700}
.fresh button{font:inherit;font-size:.9rem;font-weight:700;cursor:pointer;border-radius:9px;padding:5px 14px;border:0;background:#1d4f91;color:#fff;white-space:nowrap}
.fresh button:disabled{opacity:.6;cursor:progress}
.fresh.ready{background:#e6f4ea;color:#0f3d1c;border-color:#8cc79c}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .fresh{background:#3a2c08;color:#f6e3b0;border-color:#7a5d17}
 :root:where(:not([data-theme="light"])) .fresh.ready{background:#123222;color:#c8ecd3;border-color:#2f6b43}}
:root[data-theme="dark"] .fresh{background:#3a2c08;color:#f6e3b0;border-color:#7a5d17}
:root[data-theme="dark"] .fresh.ready{background:#123222;color:#c8ecd3;border-color:#2f6b43}
@media print{.fresh{display:none}}
</style>"""
FRESH_JS = """<script>
(function(){
 var n=document.getElementById("fresh");if(!n)return;
 var F="۰۱۲۳۴۵۶۷۸۹",b=n.querySelector("button"),s=n.querySelector(".fs"),built=+n.getAttribute("data-built"),ready=false;
 function fa(x){return String(x).replace(/[0-9]/g,function(d){return F[d]})}
 function go(){try{sessionStorage.setItem("pulse-scroll",JSON.stringify({u:location.href,y:window.scrollY}))}catch(e){}location.reload()}
 b.addEventListener("click",function(){
  if(ready)return go();
  b.disabled=true;var t0=Date.now();s.textContent="نسخهٔ تازه در حال ساخته شدن است…";
  var tm=setInterval(function(){s.textContent="نسخهٔ تازه در حال ساخته شدن است… ("+fa(Math.floor((Date.now()-t0)/1000))+" ثانیه)"},1000);
  fetch(n.getAttribute("data-rebuild"),{credentials:"same-origin",cache:"no-store"}).then(function(r){if(!r.ok)throw r;return r.json()})
   .then(function(){clearInterval(tm);go()},function(){clearInterval(tm);b.disabled=false;s.textContent="ساختن نسخهٔ تازه نشد؛ دوباره امتحان کنید."})});
 setInterval(function(){
  if(document.hidden||b.disabled||ready)return;
  fetch(n.getAttribute("data-fresh"),{credentials:"same-origin",cache:"no-store"}).then(function(r){return r.json()}).then(function(j){
   if(j.built>built&&!j.dirty){ready=true;n.classList.add("ready");s.textContent="نسخهٔ تازه آماده است و صفحه تازه می‌شود…";b.hidden=true;soon()}},function(){})},20000);
 // a ready page reloads by itself (2026-11-19, the owner's request: no question), but not while text is selected or a field
 // has the focus, so a choice being made is not lost; the scroll position comes back through SCROLL_JS
 function soon(){
  var sel=window.getSelection&&String(window.getSelection()),f=document.activeElement;
  if(document.hidden||sel||(f&&/^(INPUT|SELECT|TEXTAREA)$/.test(f.tagName)))return setTimeout(soon,2000);
  go()}
})();
</script>"""


def fresh_html(key, view, now):
    """The note above the report when the cached page is older than the data (FRESH_JS), or ''."""
    with LOCK:
        e = CACHE.get(key)
        if NO_BG[0] or e is None or not e["dirty"]:
            return ""
        built, took = e["built"], e.get("took", 10)
    # the background thread takes it once ACTIVE_GAP has passed since the last build, on its next round (every minute while
    # the viewer is in use, half a minute on average), and the build itself takes about as long as the last one
    wait = max(0.0, built + ACTIVE_GAP - time.time()) + 30 + took
    mins = math.ceil(wait / 60)
    eta = "تا حدود یک دقیقهٔ دیگر" if mins <= 1 else f"حدود {report_render.fa(mins)} دقیقهٔ دیگر"
    cur = same_period(key, view)
    return (f'{FRESH_CSS}<div class="fresh" id="fresh" role="status" data-built="{built:.3f}" data-rebuild="{html.escape(q(cur, "/rebuild"))}" '
            f'data-fresh="{html.escape(q(cur, "/fresh"))}"><span class="ft">این صفحه ساعت {report_render.hm(datetime.fromtimestamp(built))} ساخته شده '
            f'و پس از آن دادهٔ تازه رسیده است. <span class="fs">نسخهٔ تازهٔ تحلیل {eta} آماده می‌شود.</span></span>'
            '<button type="button">همین حالا بساز</button></div>')


def is_running(key, now):
    """Whether the period of a cache key has not ended yet (only such a page reloads itself)."""
    t, off, fj, tj, _ = key
    if t == "custom":
        return bool(tj) and tj >= jalali.fmt_jdate(now)
    return not off


def q(params, path="/", **kw):
    d = {k: v for k, v in params.items() if v not in (None, "")}
    d.update({k: v for k, v in kw.items()})
    d = {k: v for k, v in d.items() if v not in (None, "")}
    return path + "?" + urllib.parse.urlencode(d)


ACCOUNTS = {"t": 0.0, "v": None}  # eng.accounts_overview, kept a minute
ACCOUNTS_TTL = 60


def accounts():
    """Every account in the ledger with its name and plan, and the default one. When the default changes (another account
    became the most used of the last 7 days), the cached pages built for «no account chosen» meant the old one: drop them."""
    with LOCK:
        if ACCOUNTS["v"] is not None and time.time() - ACCOUNTS["t"] < ACCOUNTS_TTL:
            return ACCOUNTS["v"]
    conn = eng.open_ledger(LEDGER[0])
    try:
        v = eng.accounts_overview(conn, eng.load_settings())
    finally:
        conn.close()
    with LOCK:
        old = ACCOUNTS["v"]
        if old is not None and old["default"] != v["default"]:
            for k in [k for k in CACHE if var_account(k[4]) is None]:
                CACHE.pop(k, None)
        ACCOUNTS.update(t=time.time(), v=v)
    return v


def chosen_account(params):
    """The account `?a=` names, or None for the default one (also when it names the default: one cache entry, not two)."""
    a = params.get("a")
    if not a:
        return None
    v = accounts()
    return a if a in v["ids"] and a != v["default"] else None


def set_account(s, a):
    """Settings for a build of account `a` (None = the default), with the default the picker uses, so both agree on it."""
    v = accounts()
    if len(v["ids"]) > 1:
        s["default_account"] = v["default"]
        s["account"] = a or v["default"]


def qparams(query):
    """A query string as a dict of its last values, except `p` (the projects picker's checkboxes), whose values are joined by "."."""
    return {k: ".".join(v) if k == "p" else v[-1] for k, v in urllib.parse.parse_qs(query).items()}


def pid(key):
    """A project's id in the address (`?p=`): short, and free of the characters a name may hold."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:10]


PROJS = {"t": 0.0, "v": None}  # project_list, kept a minute


def project_list():
    """Every project of the ledger for the picker «پروژه», newest use first: {id, key (the ledger's slug), name, sub, last}."""
    if PROJS["v"] is None or time.time() - PROJS["t"] > 60:
        conn = eng.open_ledger(LEDGER[0])
        try:
            names = eng.project_names(conn)
            rows = conn.execute("SELECT project, MAX(ts) FROM responses GROUP BY project").fetchall()
        finally:
            conn.close()
        PROJS["v"] = [{"id": pid(p), "key": p, "name": names.get(p, eng.short(p)), "sub": None, "last": t or ""}
                      for p, t in sorted(rows, key=lambda x: x[1] or "", reverse=True)]
        PROJS["t"] = time.time()
    return PROJS["v"]


def chosen_projects(params):
    """The projects `?p=` names that exist, as a sorted tuple of ids (one cache entry for one choice in any order), or None."""
    p = params.get("p")
    if not p:
        return None
    ids = {x["id"] for x in pick_items(None)}
    got = tuple(sorted({x for x in p.split(".") if x in ids}))
    return got or None


def lparts(var):
    """This viewer's variant as (m, a, p): None, "new" (the «what if» view, as before accounts), (m, account) as before the
    projects picker, or (m, account, projects)."""
    if isinstance(var, tuple):
        return tuple(var) + (None,) * (3 - len(var))
    return var, None, None


def variant(params):
    """A second dimension of the cache key besides the period: "new" for the «what if» view (`?m=new`, 2026-10-07: every
    response repriced on the newest model of its family already out when it was sent), else None; with an account other
    than the default chosen (`?a=`, the same day) or projects chosen (`?p=`, 2026-10-10), (m, account, projects). The
    central server's variant also says whether the projects a system marked as unrelated are left out, and which system
    (central/central_server.py)."""
    m = "new" if params.get("m") == "new" else None
    a = chosen_account(params)
    p = chosen_projects(params)
    return (m, a, p) if a or p else m


def var_account(var):
    """The account a variant names (None = the default)."""
    return lparts(var)[1]


def no_projects(var):
    """The same variant without its projects: the current window's line on a period page is the account's whatever is chosen."""
    m, a, _ = lparts(var)
    return (m, a, None) if a else m


def var_projects(var):
    """The project ids a variant is limited to (None = every project)."""
    return lparts(var)[2]


def settings_for(var):
    """The settings a build of this variant uses. Chosen projects: only their records are shown (`keep_row`), and the page
    names them (`only_projects`)."""
    m, a, p = lparts(var)
    s = eng.load_settings()
    if m == "new":
        s["scenario"] = "new"
    set_account(s, a)
    if p:
        sel = [x for x in project_list() if x["id"] in p]
        keys = {x["key"] for x in sel}
        s["keep_row"] = lambda r: r["proj"] in keys
        s["only_projects"] = [x["name"] for x in sel]
    return s


def var_params(var):
    """The query parameters that name a variant, for the picker's links and form (the central server's carry more)."""
    m, a, p = lparts(var)
    return {"m": m, "a": a, "p": ".".join(p) if p else None}


def pick_items(key):
    """The projects the picker offers for a page (the central server offers those of the systems the page may show)."""
    return project_list()


PICK_JS = """<script>
(function(){var d=document.querySelector("details.ppick");if(!d)return;
 document.addEventListener("click",function(e){if(d.open&&!d.contains(e.target))d.open=false});
 document.addEventListener("keydown",function(e){if(e.key==="Escape"&&d.open){d.open=false;d.querySelector("summary").focus()}});
 var f=d.querySelector("input.ppf");if(f)f.addEventListener("input",function(){var t=f.value.trim().toLowerCase();
  d.querySelectorAll("label.ppi").forEach(function(l){l.hidden=t&&l.textContent.toLowerCase().indexOf(t)<0})});
 d.addEventListener("toggle",function(){if(!d.open)return;var o=d.querySelector("form.ppop");o.style.left=o.style.right="";
  if(window.innerWidth>560){var r=d.getBoundingClientRect();  /* open towards the side with room */
   if(r.right-o.offsetWidth<8){o.style.left="0";o.style.right="auto"}else{o.style.right="0";o.style.left="auto"}}
  if(f&&window.matchMedia("(hover:hover)").matches)f.focus({preventScroll:true})});
})();
</script>"""


def project_pick(key, view):
    """The picker «پروژه» (2026-10-10): a list of checkboxes under a button, sent as one form, so the page can be limited to
    one or several projects. The form carries the period and the rest of the variant hidden, so they survive; its text is
    kept from the central server's wording swap (پروژه → سیستم)."""
    items = pick_items(key)
    if len(items) < 2:
        return ""
    chosen = set(var_projects(key[4]) or ())
    cur = same_period(key, view)
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(str(v))}">' for k, v in cur.items() if v not in (None, "") and k != "p")
    names = [x["name"] for x in items if x["id"] in chosen]
    label = "همه" if not chosen else names[0] if len(names) == 1 else f"{report_render.fa(len(chosen))} پروژه"
    boxes = "".join(f'<label class="ppi"><input type="checkbox" name="p" value="{x["id"]}"{" checked" if x["id"] in chosen else ""}>'
                    f'<span>{html.escape(x["name"])}</span>{"<small>" + html.escape(x["sub"]) + "</small>" if x.get("sub") else ""}</label>'
                    for x in sorted(items, key=lambda x: x["id"] not in chosen))
    find = '<input class="ppf" type="search" placeholder="جست‌وجوی نام پروژه" aria-label="جست‌وجوی نام پروژه">' if len(items) > 8 else ""
    clear = (f'<a href="{html.escape(q(dict(cur, p=None), "/"))}">همهٔ پروژه‌ها</a>' if chosen
             else '<span>بی‌تیک یعنی همهٔ پروژه‌ها</span>')
    tip = "گزارش فقط برای پروژه‌هایی که تیک بزنید؛ سقف هفتگی و پیش‌بینی همچنان مال کل حساب است"
    return (f'<!--keep--><details class="ppick{" on" if chosen else ""}"><summary title="{tip}"><span class="lab">پروژه</span><b>{html.escape(label)}</b></summary>'
            f'<form class="ppop" method="get" action="/">{hidden}{find}<div class="ppl">{boxes}</div>'
            f'<div class="ppa"><button type="submit">نمایش</button>{clear}</div></form></details>{PICK_JS}<!--/keep-->')


def account_pick(key, view):
    """The «حساب» select of the picker, when the ledger knows more than one account: each option is a whole link, so the
    period, the view and the tab survive (the form carries `a` hidden, so a type change keeps the account)."""
    v = accounts()
    if len(v["ids"]) < 2:
        return ""
    cur = same_period(key, view)
    sel = var_account(key[4]) or v["default"]
    o = "".join(f'<option value="{html.escape(q(dict(cur, a=None if x["id"] == v["default"] else x["id"]), "/"))}"'
                f'{" selected" if x["id"] == sel else ""}>{html.escape(x["name"] + (f" ({x['plan']})" if x["plan"] else ""))}</option>'
                for x in v["accounts"])
    keep = "(/^#tab-[a-z]+$/.test(location.hash)?location.hash:'')"
    return (f'<label class="acctpick" style="display:inline-flex;gap:8px;align-items:center" title="هر حساب سقف هفتگی، عدد رسمی و پیش‌بینی خودش را دارد">'
            f'<span class="lab">حساب</span><select aria-label="حساب" onchange="location.href=this.value+{keep}">{o}</select></label>')


def scenario_href(key, view):
    """The same page with the «what if» view switched over (on when it is off, off when it is on)."""
    cur = same_period(key, view)
    return q({**cur, "m": None if cur.get("m") == "new" else "new"}, "/")


def first_day(var, now):
    """The first day of the account's records as a Jalali date, at most 399 days back (a custom range is at most 400 days)."""
    v = accounts()
    a = var_account(var) or v["default"]
    first = next((x["first"] for x in v["accounts"] if x["id"] == a and x["first"]), None)
    return jalali.fmt_jdate(max(eng.local(first) if first else now, now - timedelta(days=399)))


def resolved(params, now):
    """The period the request names, with custom dates filled in: (type, offset, from, to, variant)."""
    t = params.get("type") or "claude_week"
    if t == "all":  # «از ابتدا تا امروز» (2026-10-22): the account's whole history so far, as a custom range
        var = variant(params)
        return "custom", 0, first_day(var, now), jalali.fmt_jdate(now), var
    if t not in eng.VIEW_TYPES:
        t = "claude_week"
    try:
        off = max(0, int(params.get("offset") or 0))
    except ValueError:
        off = 0
    var = variant(params)
    if t == "custom":
        return t, 0, params.get("from") or jalali.fmt_jdate(now - timedelta(days=6)), params.get("to") or jalali.fmt_jdate(now), var
    return t, off, None, None, var


def same_period(key, view):
    """The query string of a period, as the nav links and tabs use it."""
    t, off, fj, tj, var = key
    return {"type": t, "offset": off or None, "from": fj, "to": tj, "view": "system" if view == "system" else None, **var_params(var)}


def downloads_dir():
    """The user's Downloads folder as Windows knows it (it can be moved), or ~/Downloads."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
            v, _ = winreg.QueryValueEx(k, "{374DE290-123F-4565-9164-39C4925E467B}")
            return os.path.expandvars(v)
    except Exception:
        return os.path.join(os.path.expanduser("~"), "Downloads")


def file_name(data, key, view):
    w = data.get("window") or data.get("period") or {}
    stamp = lambda s: (s or "")[:16].replace(" ", "_").replace(":", "")
    name = f"claudepulse-{key[0]}-{stamp(w.get('start'))}_to_{stamp(w.get('end'))}"
    scen = (data.get("scenario") or {}).get("mode") == "new"  # a saved «what if» page must not pass for the real one
    pp = var_params(key[4]).get("p")
    return (name + ("-system" if view == "system" else "") + ("-scenario" if scen else "")
            + (f"-{len(pp.split('.'))}-projects" if pp else "") + ".html")


def active_filters(key, view):
    """How many of the «نما» row's choices are on, for the phone's «فیلترها (n)» (the central server leaves out a forced system)."""
    return sum(1 for v in var_params(key[4]).values() if v) + (view == "system")


def nav_html(params, key, now, fname, error=None):
    t, off, fj, tj, var = key
    view = params.get("view") or "full"
    path = "/"
    base = {"type": t, "view": view if view == "system" else None, **var_params(var)}
    today = jalali.fmt_jdate(now)
    whole = t == "custom" and tj == today and fj == first_day(var, now)  # the range «از ابتدا تا امروز» gave
    opts = "".join(f'<option value="{k}"{" selected" if k == t and not whole else ""}>{lab}</option>' for k, lab in TYPES)
    opts += f'<option value="all"{" selected" if whole else ""}>از ابتدا تا امروز</option>'
    if t == "custom":
        dates = (f'<label>از <input name="from" value="{html.escape(fj)}" placeholder="1405-07-01" inputmode="numeric"></label>'
                 f'<label>تا <input name="to" value="{html.escape(tj)}" placeholder="1405-07-14" inputmode="numeric"></label>'
                 '<button type="submit">نمایش</button>')
        try:
            a, b, _ = eng.custom_bounds(fj, tj)
            n = (b - a).days
            prev_l = q(base, path, **{"from": jalali.fmt_jdate(a - timedelta(days=n)), "to": jalali.fmt_jdate(a - timedelta(days=1))})
            nxt_ok = b <= now.replace(hour=0, minute=0, second=0, microsecond=0)
            next_l = q(base, path, **{"from": jalali.fmt_jdate(b), "to": jalali.fmt_jdate(b + timedelta(days=n - 1))})
            now_l = q(base, path, **{"from": jalali.fmt_jdate(now - timedelta(days=n - 1)), "to": today})
        except ValueError:
            prev_l = next_l = now_l = q(base, path)
            nxt_ok = False
    else:
        dates = ""
        prev_l = q(base, path, offset=off + 1)
        next_l = q(base, path, offset=off - 1 if off > 1 else None)
        now_l = q(base, path)
        nxt_ok = off > 0
    cur = same_period(key, view)
    toggle = q({**cur, "view": None if view == "system" else "system"}, path)
    hidden = ('<input type="hidden" name="view" value="system">' if view == "system" else "") + "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(v)}">' for k, v in var_params(var).items() if v)
    err = f'<span class="err">{html.escape(error)}</span>' if error else ""
    dl = q(cur, "/download")
    on = cur.get("m") == "new"
    tip = ("روشن: همهٔ عددهای صفحه فرضی است، گویی هر پاسخ با تازه‌ترین مدل همان خانواده که در آن لحظه آمده بود داده شده بود. با کلیک به گزارش واقعی برمی‌گردد."
           if on else "با کلیک، همهٔ عددهای صفحه به حالت «اگر» می‌روند: گویی هر پاسخ با تازه‌ترین مدل همان خانواده که در آن لحظه آمده بود داده شده بود.")
    scn = (f'<a class="tog scn{" on" if on else ""}" id="scnt" href="{html.escape(scenario_href(key, view))}" title="{html.escape(tip)}">'
           f'{"☑" if on else "☐"} اگر مدل تازه به کار رفته بود</a>')
    save = (f'<a class="sl save" id="dl" href="{html.escape(dl)}" download="{html.escape(fname)}" '
            f'title="همین گزارش با همهٔ زبانه‌ها، بی‌این نوار، در یک فایل HTML مستقل">ذخیرهٔ HTML</a>')
    nf = active_filters(key, view)
    fbtn = (f'<button type="button" class="fbtn{" on" if nf else ""}" aria-controls="pview" aria-expanded="false">'
            f'فیلترها{" (" + report_render.fa(nf) + ")" if nf else ""}</button>')
    # the site line, then «بازه» and «نما» (2026-10-13); the central server puts its pages at <!--site-->, its system select
    # at <!--sys--> and its left-out projects switch at <!--r2-->
    return (f'{NAV_CSS}{site_bar(save + "<!--site-->")}<nav class="pick" aria-label="بازه و نمای گزارش"><div class="pr">'
            f'<form method="get" action="{path}" autocomplete="off"><span class="lab">بازه</span><select name="type" onchange="this.form.submit()" aria-label="نوع بازه">{opts}</select>{dates}{hidden}</form>'
            f'<a href="{html.escape(prev_l)}">→ قبلی</a><a class="{"" if nxt_ok else "off"}" href="{html.escape(next_l)}">بعدی ←</a>'
            f'<a href="{html.escape(now_l)}">اکنون</a><span class="sp"></span>{fbtn}</div>'
            f'<div class="pr pr2 fold" id="pview"><span class="lab">نما</span><!--sys-->{account_pick(key, view)}{project_pick(key, view)}{scn}'
            f'<a class="tog sv" href="{html.escape(toggle)}">{"گزارش کامل" if view == "system" else "خلاصهٔ سیستم (بی‌نام پروژه‌ها)"}</a><!--r2--></div>{err}</nav>'
            + FOLD_JS + dl_message(fname))


def dl_message(fname):
    """Q3: where the saved file goes and where the hourly reports are written; hidden until «ذخیرهٔ HTML» is clicked."""
    reports = os.path.join(eng.ROOT, "reports")
    e = html.escape
    return (f'<div class="dlmsg" id="dlmsg" role="status" hidden><button type="button" class="x" aria-label="بستن پیام" title="بستن">×</button>'
            '<p>این گزارش، با همهٔ زبانه‌ها و بی‌نوار بالا، در یک فایل HTML مستقل ذخیره می‌شود که بی‌این سرور هم باز می‌شود. جای فایل‌ها:</p><ul>'
            f'<li>فایل <bdi>{e(fname)}</bdi> در پوشهٔ دانلود مرورگر، که در این ویندوز <bdi>{e(downloads_dir())}</bdi> است '
            'مگر آنکه مرورگر جای دیگری بپرسد.</li>'
            f'<li>گزارش خودکار هر ساعت برای پنجرهٔ هفتگی اشتراک در <bdi>{e(os.path.join(reports, "weekly"))}</bdi>.</li>'
            f'<li>گزارش خودکار پنجرهٔ ماهیانهٔ اشتراک در <bdi>{e(os.path.join(reports, "monthly"))}</bdi>.</li></ul>'
            '<p>هر بازه در پوشه‌ای جدا به نام آغاز و پایانش است.</p></div>')


# ---------------------------------------------------------------- the cache
def settings_stamp():
    st = []
    for p in (eng.PRICES_FILE, eng.SETTINGS_FILE, eng.ACCOUNT_SETTINGS_FILE):
        try:
            st.append(os.path.getmtime(p))
        except OSError:
            st.append(None)
    return tuple(st)


def parse_t(s):
    return datetime.strptime(s, eng.FMT) if s else None


def refresh(force=False):
    """Read new log lines and the official number; mark the cached periods they reach. Caller holds LOCK."""
    stamp = settings_stamp()
    if stamp != STATE["stamp"]:
        CACHE.clear()  # a price or setting changed: every period is weighted differently now
        STATE["stamp"] = stamp
        STATE["marks"] += 1
    if not force and time.time() - STATE["refreshed"] < 60:
        return
    live = eng.read_live_snapshot()
    conn = eng.open_ledger(LEDGER[0])
    try:
        stats = eng.refresh_ledger(conn, live)
    finally:
        conn.close()
    STATE["refreshed"] = time.time()
    ms = (live or {}).get("fetched_ms")
    if ms != STATE["live_ms"] or stats.get("min_new_ts"):
        STATE["marks"] += 1  # a build running now may have read the ledger before this: it is stored as dirty
    if ms != STATE["live_ms"]:
        if STATE["live_ms"] is not None:
            for k, e in CACHE.items():  # a new official number recalibrates the Claude windows and every current period
                if k[0] == "claude_week" or e["current"]:
                    e["dirty"] = True
        STATE["live_ms"] = ms
    first = stats.get("min_new_ts")
    if first:
        t = eng.local(first)
        for e in CACHE.values():
            if e["end"] and e["end"] > t:
                e["dirty"] = True


def compute(key, now):
    """Build one period from the ledger. No lock is held: the cache keeps serving while it runs."""
    t, off, fj, tj, var = key
    t0 = time.time()
    settings = settings_for(var)
    pricer = eng.Pricer(eng.load_prices())
    live = eng.read_live_snapshot()
    conn = eng.mirror_conn(eng.open_ledger(LEDGER[0]), LEDGER[0])
    try:
        data = eng.view_data(conn, t, now, live, settings, pricer, offset=off, from_j=fj, to_j=tj)
    finally:
        conn.close()
    w = data.get("window") or data.get("period") or {}
    end = parse_t(w.get("end"))
    anchor = None
    if t != "custom":
        anchor = end if off == 0 else get((t, 0, None, None, var), now, touch=False)["end"]
    return {"data": data, "end": end, "current": bool(end and end > now), "anchor": anchor, "built": time.time(),
            "used": time.time(), "dirty": False, "took": time.time() - t0}


def build(key, now):
    """Build one period into the cache. Builds run one at a time (ONE, 2026-10-22: until then two requests and the
    background thread could build at once, each holding weeks of records); a caller that waited while another built the
    same period takes that build instead of repeating it."""
    asked = time.time()
    with LOCK:
        WAITING[0] += 1
    try:
        ONE.acquire()
    finally:
        with LOCK:
            WAITING[0] -= 1
    try:
        with LOCK:
            e = CACHE.get(key)
            if e is not None and not e["dirty"] and e["built"] >= asked:
                return e
            marks = STATE["marks"]
        e = compute(key, now)
        with LOCK:
            e["dirty"] = STATE["marks"] != marks  # new data arrived while it was built: show it, but build it again
            old = CACHE.get(key)
            if old is not None:
                e["used"] = max(e["used"], old["used"])
            CACHE[key] = e
            if len(CACHE) > CACHE_MAX:
                for k in sorted(CACHE, key=lambda k: CACHE[k]["used"])[:len(CACHE) - CACHE_MAX]:
                    CACHE.pop(k, None)
        if TRIM:
            TRIM(0)
        return e
    finally:
        ONE.release()


def mem_status():
    """The container's memory from its cgroup (2026-10-22: the central server filled its limit and swapped for three days
    without a sign, private/memory-incident-2026-10-21.md): bytes used, the limit, swap used and the times the kernel
    had to reclaim at the limit or kill a process. None outside a container with a limit (the local viewer on Windows)."""
    def read(name):
        try:
            with open(os.path.join("/sys/fs/cgroup", name)) as f:
                return f.read()
        except OSError:
            return None
    cur, top = read("memory.current"), read("memory.max")
    if cur is None or top is None or not top.strip().isdigit():
        return None
    ev = dict(line.split() for line in (read("memory.events") or "").splitlines() if len(line.split()) == 2)
    swap = read("memory.swap.current")
    return {"current": int(cur), "max": int(top), "swap": int(swap) if swap and swap.strip().isdigit() else None,
            "events_max": int(ev.get("max", 0)), "oom_kill": int(ev.get("oom_kill", 0))}


def mem_check():
    """One line in the run log when the memory passes MEM_WARN of the limit or swap is in use, and one when it is back."""
    m = mem_status()
    if m is None:
        return
    high = m["current"] >= MEM_WARN * m["max"] or bool(m["swap"])
    if high != STATE.get("mem_high", False):
        STATE["mem_high"] = high
        mb = lambda b: f"{(b or 0) / 2**20:,.0f} MB"
        eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} memory {'HIGH' if high else 'back to normal'}: {mb(m['current'])} of "
                     f"{mb(m['max'])}, swap {mb(m['swap'])}, reclaims at the limit {m['events_max']:,}, killed {m['oom_kill']}")


def usable(e, now, max_age):
    if e is None or e["dirty"]:
        return False
    if e["anchor"] and now >= e["anchor"]:
        return False  # the current period of this type has ended, so "offset N" means another period now
    return not (e["current"] and time.time() - e["built"] > max_age)


def servable(e, now):
    """A dirty or aged entry that may still be shown while a fresh one is built: its period still means the same span, a
    running period has not ended since, and it is less than STALE_MAX old. Its page says when it was made, and the page of
    a running period reloads itself a few minutes later."""
    if e is None or (e["anchor"] and now >= e["anchor"]):
        return False
    return time.time() - e["built"] < STALE_MAX and not (e["current"] and e["end"] and now >= e["end"])


def get(key, now, touch=True):
    """The cached entry for a period. A fresh one is returned as it is; a stale but servable one is returned at once and the
    background thread is woken to rebuild it (2026-10-07: new data from a push or a log line used to make the next visitor
    wait for a whole build, up to fifteen seconds on the central server); anything else is built first."""
    with LOCK:
        e = CACHE.get(key)
        fresh = usable(e, now, MAX_AGE_SYNC)
        if fresh or (servable(e, now) and not NO_BG[0]):
            if touch:
                e["used"] = time.time()
            if not fresh:
                WAKE.set()
            return e
    e = build(key, now)
    if touch:
        e["used"] = time.time()
    return e


def current_window_line(now, var=None):
    try:
        e = get(("claude_week", 0, None, None, var), now, touch=False)
        d = e["data"]
        est, w = d["estimate"], d["window"]
        return {"end": w["end"], "now_pct": est["now_pct"], "at_reset_pct": est["at_reset_pct"], "hits_100_at": est["hits_100_at"],
                "approx": (d.get("official") or {}).get("percent") is None}
    except Exception:
        return None


def page_data(params, now):
    """(data for the renderer, its key, an error message or None)."""
    key = resolved(params, now)
    error = None
    with LOCK:
        STATE["used"] = STATE["req"] = time.time()
        refresh()
    try:
        try:
            e = get(key, now)
        except ValueError:
            error = "تاریخ‌ها درست نیستند، پس گزارش پنجرهٔ جاری آمده است. تاریخ را به شکل 1405-07-14 بنویسید؛ بازه حداکثر ۴۰۰ روز است."
            key = ("claude_week", 0, None, None, key[4])
            e = get(key, now)
    finally:
        STATE["req"] = time.time()
    STATE["last_key"] = key
    data = dict(e["data"])  # the renderer reads it; the few keys set below must not reach the cache
    if data.get("kind") == "period":
        data["current_window"] = current_window_line(now, no_projects(key[4]))
    return data, key, error


def chip(out, label):
    """A chip in front of the line under the heading («فقط پروژهٔ …»), so a saved or printed page says it too."""
    return out.replace('<p class="sub">', f'<p class="sub"><span class="chip">{label}</span> ', 1)


def render(params, download=False):
    now = datetime.now()
    data, key, error = page_data(params, now)
    view = params.get("view") or "full"
    data["served"] = True
    if view == "system":
        data = eng.system_view(data)
        data["served"] = True
    fname = file_name(data, key, view)
    if not download and data.get("current_window"):
        data["current_window"] = dict(data["current_window"], href="/")
    out = report_render.render_html(data, None if download else FONT_URL)
    op = data.get("only_projects")
    if op:  # the line under the heading says it too, so a saved or printed page cannot be taken for every project
        nm = [f"«{n}»" for n in op if n]
        lab = (("فقط پروژهٔ " if len(op) == 1 else "فقط پروژه‌های ") + report_render.and_list(nm) if nm and len(nm) <= 3
               else "فقط یک پروژهٔ انتخابی" if len(op) == 1 else f"فقط {report_render.fa(len(op))} پروژهٔ انتخابی")
        out = chip(out, f"<!--keep-->{html.escape(lab)}<!--/keep-->")
    # the «what if» switch beside the gap sentence and in the banner: a link here, nothing in a saved file
    out = (re.sub(r'<a class="scn-go"[^>]*>.*?</a>', "", out, flags=re.S) if download
           else out.replace('href="#scn"', f'href="{html.escape(scenario_href(key, view))}"'))
    if not download:  # the site line carries the site's name, so the header's own line goes
        out = re.sub(r'<p class="brand">.*?</p>\s*', "", out, count=1, flags=re.S)
        note = fresh_html(key, view, now)
        out = out.replace('<div class="wrap">', '<div class="wrap">' + nav_html(params, key, now, fname, error) + note, 1)
        auto = AUTO_JS.replace("@@MS@@", str(AUTO_MIN * 60000)) if is_running(key, now) else ""
        out = out.replace("</body>", DL_JS + LOAD_JS + SCROLL_JS + (FRESH_JS if note else "") + auto + "</body>", 1)
    return out, fname


# ---------------------------------------------------------------- background refresh and prewarm
def prewarm_keys(now):
    keys = [(t, off, None, None, None) for t in ("claude_week", "billing", "day", "shamsi_week", "shamsi_month") for off in (0, 1)]
    keys.append(resolved({"type": "custom"}, now))
    return keys


def background():
    while True:
        started = time.time()
        active = started - STATE["used"] < ACTIVE_FOR
        try:
            now = datetime.now()
            prewarm = set(prewarm_keys(now))
            with LOCK:
                refresh(force=True)
                keys = list(prewarm) + [k for k, e in CACHE.items() if started - e["used"] < WARM_FOR]
            built = False
            with LOCK:  # the period viewed last first
                order = sorted(set(keys), key=lambda k: CACHE[k]["used"] if k in CACHE else 0, reverse=True)
            for k in order:
                # a visitor waiting for a build goes first, and so does one browsing (2026-10-24: a click that came while
                # this thread was rebuilding the periods viewed earlier waited for that build first, up to 30 s in all)
                while WAITING[0] or time.time() - STATE["req"] < QUIET:
                    time.sleep(0.05)
                with LOCK:
                    e = CACHE.get(k)
                    stale = not usable(e, now, MAX_AGE if active else MAX_AGE_SYNC)
                    if stale and servable(e, now):  # it is still shown at once: rebuild it only when it is old enough
                        gap = ACTIVE_GAP if started - e["used"] < ACTIVE_FOR else IDLE_GAP
                        if k not in prewarm and k != STATE["last_key"]:
                            gap = max(gap, WARM_GAP)  # every period viewed today, rebuilt every minute, kept this thread busy
                        stale = time.time() - e["built"] >= gap
                if stale:
                    build(k, now)
                    built = True
            if built:
                save_cache()
            mem_check()
        except Exception:
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} viewer background FAILED\n{traceback.format_exc()}")
        WAKE.wait(max(5.0, (60 if active else 600) - (time.time() - started)))
        WAKE.clear()


def cache_file():
    return os.path.join(os.path.dirname(os.path.abspath(LEDGER[0])), "viewer-cache.pickle")


def save_cache():
    """The cached periods on disk (2026-10-07), so a restart (a new version, a reboot) does not start from an
    empty cache. Only this process writes and reads the file, beside the ledger."""
    with LOCK:
        keep = {k: dict(e) for k, e in CACHE.items()}
        stamp = STATE["stamp"]
    tmp = cache_file() + ".tmp"
    try:
        with open(tmp, "wb") as f:
            pickle.dump({"version": 1, "stamp": stamp, "entries": keep}, f, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, cache_file())
    except OSError:
        pass


def load_cache():
    """The periods saved by the last run, all marked dirty: they are shown at once (servable) and rebuilt in the background."""
    try:
        with open(cache_file(), "rb") as f:
            saved = pickle.load(f)
    except Exception:
        return 0
    if saved.get("version") != 1 or saved.get("stamp") != settings_stamp():
        return 0
    with LOCK:
        STATE["stamp"] = saved["stamp"]
        for k, e in saved["entries"].items():
            CACHE[k] = dict(e, dirty=True)
    return len(saved["entries"])


def send_font(handler):
    """The page font, cached by the browser for a year (the file only changes with a new version of the project)."""
    try:
        with open(report_render.FONT_FILE, "rb") as f:
            body = f.read()
    except OSError:
        handler.send_response(404)
        handler.end_headers()
        return
    handler.send_response(200)
    handler.send_header("Content-Type", "font/woff2")
    handler.send_header("Cache-Control", "public, max-age=31536000, immutable")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        params = qparams(u.query)
        if u.path == FONT_URL:
            return send_font(self)
        if u.path == "/status":  # what is in memory, for checking the cache
            with LOCK:
                st = {"refreshed": time.ctime(STATE["refreshed"]), "used": time.ctime(STATE["used"]), "live_ms": STATE["live_ms"],
                  "memory": mem_status(),
                      "entries": [{"key": list(k), "end": str(e["end"]), "current": e["current"], "dirty": e["dirty"],
                                   "built": time.ctime(e["built"]), "used": time.ctime(e["used"])} for k, e in CACHE.items()]}
            body = json.dumps(st, ensure_ascii=False, indent=1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if u.path in ("/rebuild", "/fresh"):  # FRESH_JS: build this page's period now / when it was built last
            try:
                key = resolved(params, datetime.now())
                if u.path == "/rebuild":
                    with LOCK:
                        STATE["used"] = time.time()
                        refresh()
                    e = build(key, datetime.now())
                else:
                    with LOCK:
                        e = CACHE.get(key)
                code, out = 200, {"built": e["built"] if e else 0, "dirty": bool(e and e["dirty"])}
            except ValueError:
                code, out = 400, {"error": "bad dates"}
            except Exception:
                eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} viewer FAILED {self.path}\n{traceback.format_exc()}")
                code, out = 500, {"error": "failed"}
            body = json.dumps(out).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        download = u.path == "/download"
        if u.path == "/efficiency":  # the separate efficiency page before the topic tabs: its sections are in the tabs now
            self.send_response(302)
            self.send_header("Location", "/" + ("?" + u.query if u.query else "") + "#tab-sessions")
            self.end_headers()
            return
        if not download and u.path not in ("/", "/index.html"):
            self.send_response(204 if u.path == "/favicon.ico" else 404)
            self.end_headers()
            return
        headers = {}
        try:
            out, fname = render(params, download)
            body = out.encode("utf-8")
            code = 200
            if download:
                headers["Content-Disposition"] = f"attachment; filename=\"{fname}\""
        except Exception:
            tb = traceback.format_exc()
            eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} viewer FAILED {self.path}\n{tb}")
            body = ("<!doctype html><meta charset=utf-8><title>خطا</title><pre dir=ltr>" + html.escape(tb) + "</pre>").encode("utf-8")
            code = 500
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):  # pythonw has no stderr
        pass


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--open", action="store_true", help="open the browser once the server is up")
    ap.add_argument("--port", type=int)
    ap.add_argument("--ledger", help=argparse.SUPPRESS)
    ap.add_argument("--no-prewarm", action="store_true", help=argparse.SUPPRESS)
    a = ap.parse_args(argv)
    if a.ledger:
        LEDGER[0] = a.ledger
    port = a.port or int(eng.load_settings().get("viewer_port") or 8765)
    url = f"http://127.0.0.1:{port}/"
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        # already running (or the port is taken): just open what is there
        if a.open:
            webbrowser.open(url)
        return 0
    eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} viewer listening on {url}")
    eng.use_mirror()  # the ledger kept in memory between builds (2026-10-24); not on the central server, whose memory is small
    if not a.no_prewarm:
        load_cache()
        NO_BG[0] = False
        threading.Thread(target=background, name="prewarm", daemon=True).start()
    if a.open:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
