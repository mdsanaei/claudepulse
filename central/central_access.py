"""Signing in to the central report (2026-10-08, after the owner found the links with keys hard to keep apart).

People sign in with a user name and a password at /login; the browser then keeps a session cookie for 90 days. The owner
manages everything on /access, «دسترسی‌ها»: the viewers (each with a password the page makes and shows once, and what they
may see: every system or one), the systems that send (each one's key inside a ready command), his own password, and the old
links with keys (/?k=), which keep working until he revokes them there.

  DIR/users.json     {"users": {name: {role: owner|viewer, scope: SYSTEM|null, own: SYSTEM|null, hash, created, seen}}}
                     (own, 2026-10-09: for a viewer of every system, the one system whose projects they name on /projects)
  DIR/sessions.json  {sha256(token): {u, exp, c}}

Passwords are stored as PBKDF2-SHA256 hashes, never as such. Five wrong passwords from one address, or twenty for one name,
within ten minutes close the door for ten minutes. A system's key starts with «sys_» since this change, so its kind shows at a
glance; put in the password box, it gets a sentence saying what it is.

central_server.py (beside it) does the HTTP; this module keeps the users, the sessions and the two pages.
"""
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone

from pulse import report_render as rr

USERS = [None]   # DIR/users.json, set by central_server.setup()
SESS = [None]    # DIR/sessions.json
COOKIE = "radar_s"
DAYS = 90
ITER = 240_000
LOCK = threading.Lock()
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
SYS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
ALPHA = "abcdefghjkmnpqrstuvwxyz23456789"   # no 0/o, 1/l/i: a password is often read off a screen and typed
# the repository a new system clones in the ready command on /access; a server run from a fork sets CLAUDEPULSE_REPO (compose.yml)
REPO = os.environ.get("CLAUDEPULSE_REPO") or "https://github.com/mdsanaei/claudepulse.git"
FAILS = {}       # ("ip", address) or ("u", name) -> times of wrong passwords
FLASH = {}       # id -> (expires, kind, html): the one-time message after a POST to /access
_SEEN = {}       # name -> when its «seen» was last written


# ---------------------------------------------------------------- files
def _read(path, empty):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return empty


def _write(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def users():
    return dict(_read(USERS[0], {}).get("users") or {})


def save_users(u):
    _write(USERS[0], {"users": u})


def _now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- passwords
def hash_pw(pw, salt=None):
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), ITER).hex()
    return f"pbkdf2_sha256${ITER}${salt}${dk}"


def check_pw(pw, stored):
    try:
        _, it, salt, dk = stored.split("$")
        got = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), int(it)).hex()
    except (ValueError, AttributeError):
        return False
    return hmac.compare_digest(got, dk)


_DUMMY = [None]


def new_password():
    return "-".join("".join(secrets.choice(ALPHA) for _ in range(4)) for _ in range(3))


def set_user(name, role, scope=None, pw=None, own=None):
    """Make a user or give it a new password (and end its sessions); returns the password. `own`: see users.json above; a new
    password keeps the one the user had."""
    pw = pw or new_password()
    with LOCK:
        u = users()
        old = u.get(name) or {}
        own = (own or old.get("own")) if role == "viewer" and not scope else None
        u[name] = {"role": role, "scope": scope if role == "viewer" else None, "own": own, "hash": hash_pw(pw),
                   "created": old.get("created") or _now(), "seen": old.get("seen")}
        save_users(u)
    end_user(name)
    return pw


def delete_user(name):
    with LOCK:
        u = users()
        u.pop(name, None)
        save_users(u)
    end_user(name)


# ---------------------------------------------------------------- sessions
_SC = {"mt": None, "d": {}}


def _sessions():
    try:
        mt = os.stat(SESS[0]).st_mtime_ns
    except FileNotFoundError:
        return {}
    if mt != _SC["mt"]:
        _SC.update(mt=mt, d=_read(SESS[0], {}))
    return _SC["d"]


def _hk(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def start(name):
    token = secrets.token_urlsafe(32)
    now = time.time()
    with LOCK:
        s = {k: v for k, v in _sessions().items() if v.get("exp", 0) > now}
        s[_hk(token)] = {"u": name, "exp": now + DAYS * 86400, "c": now}
        _write(SESS[0], s)
    return token


def end(token):
    if not token:
        return
    with LOCK:
        s = dict(_sessions())
        if s.pop(_hk(token), None) is not None:
            _write(SESS[0], s)


def end_user(name):
    with LOCK:
        s = _sessions()
        keep = {k: v for k, v in s.items() if v.get("u") != name}
        if len(keep) != len(s):
            _write(SESS[0], keep)


def who(token):
    """The signed-in user (its record with `name`), or None."""
    if not token:
        return None
    e = _sessions().get(_hk(token))
    if not e or e.get("exp", 0) < time.time():
        return None
    u = users().get(e["u"])
    if not u:
        return None
    if time.time() - _SEEN.get(e["u"], 0) > 300:  # when each viewer was last here, written at most every 5 minutes
        _SEEN[e["u"]] = time.time()
        with LOCK:
            uu = users()
            if e["u"] in uu:
                uu[e["u"]]["seen"] = _now()
                save_users(uu)
    return dict(u, name=e["u"])


# ---------------------------------------------------------------- wrong passwords
def _recent(k):
    t = time.time()
    FAILS[k] = [x for x in FAILS.get(k, []) if t - x < 600]
    return FAILS[k]


def blocked(ip, name):
    return len(_recent(("ip", ip))) >= 5 or len(_recent(("u", name))) >= 20


def failed(ip, name):
    for k in (("ip", ip), ("u", name)):
        _recent(k).append(time.time())


def login(name, pw, ip):
    """(token, None) or (None, the reason in Persian)."""
    name = (name or "").strip().lower()
    if blocked(ip, name):
        return None, "چند بار پشت سر هم گذرواژهٔ نادرست وارد شد. ده دقیقهٔ دیگر دوباره امتحان کنید."
    u = users().get(name)
    if not _DUMMY[0]:
        _DUMMY[0] = hash_pw("-")
    ok = check_pw(pw or "", u["hash"] if u else _DUMMY[0])  # the same work for a name that does not exist
    if not (u and ok):
        failed(ip, name)
        return None, "نام کاربری یا گذرواژه درست نیست."
    FAILS.pop(("ip", ip), None)
    return start(name), None


# ---------------------------------------------------------------- one-time messages
def flash(kind, body):
    t = time.time()
    for k in [k for k, v in FLASH.items() if v[0] < t]:
        FLASH.pop(k, None)
    fid = secrets.token_urlsafe(9)
    FLASH[fid] = (t + 600, kind, body)
    return fid


def take_flash(fid):
    v = FLASH.pop(fid or "", None)
    return v[1:] if v and v[0] > time.time() else None


# ---------------------------------------------------------------- commands for a system
def commands(base, key, fresh):
    """(linux, windows): a whole install for a system that never sent anything, else only the new key, in the tool's folder."""
    if fresh:
        lin = (f"cd ~ && {{ [ -d claudepulse ] || git clone {REPO}; }} && cd claudepulse && git pull -q && "
               f"python3 central_sync.py --setup {base} {key} && sh central/install-linux-sync.sh")
        win = (f"cd $HOME; if (-not (Test-Path claudepulse)) {{ git clone {REPO} }}; cd claudepulse; git pull -q; "
               f"python central_sync.py --setup {base} {key}; powershell -NoProfile -ExecutionPolicy Bypass -File .\\install-scheduled-task.ps1")
    else:
        lin = f"python3 central_sync.py --setup {base} {key}"
        win = f"python central_sync.py --setup {base} {key}"
    return lin, win


def _cmd_html(base, key, fresh):
    esc = rr.esc
    lin, win = commands(base, key, fresh)
    if fresh:
        lead = ('<p class="hint">دستور را روی همان سیستم، با کاربری که Claude Code را با آن اجرا می‌کند، بزنید (اگر آن کاربر root است، با root). '
                'ابزار را از GitHub برمی‌دارد، سیستم را وصل می‌کند و ارسال خودکار هر ۵ دقیقه را روشن می‌کند. '
                'روی ویندوز، git و python باید نصب باشند؛ دستور در PowerShell زده می‌شود.</p>')
    else:
        lead = ('<p class="hint">این سیستم ابزار را دارد. فقط پس از «کلید تازه» لازم است: دستور را در پوشهٔ ابزار روی همان سیستم بزنید. '
                'ارسال خودکار سر جایش می‌ماند و از نوبت بعدی با کلید تازه می‌فرستد.</p>')
    return (f'{lead}<div class="cmd"><span class="cl">لینوکس</span><code dir="ltr">{esc(lin)}</code><button type="button" class="cp">کپی</button></div>'
            f'<div class="cmd"><span class="cl">ویندوز</span><code dir="ltr">{esc(win)}</code><button type="button" class="cp">کپی</button></div>')


# ---------------------------------------------------------------- pages
ACCESS_CSS = """<style>
.fp-msg{border-radius:10px;padding:10px 16px;margin:0 0 16px}
.fp-msg.ok{background:var(--ok-bg);color:var(--ok)}.fp-msg.err{background:var(--crit-bg);color:var(--crit);font-weight:600}
.fp-msg p{margin:4px 0}
.pw{font-family:Consolas,monospace;font-size:1.25rem;font-weight:800;direction:ltr;unicode-bidi:isolate;letter-spacing:.04em;background:var(--surface);color:var(--ink);padding:2px 12px;border-radius:7px;border:1px solid var(--border)}
input[type=text],input[type=password],select{font:inherit;font-size:.92rem;padding:5px 9px;border:1px solid var(--border);border-radius:7px;background:var(--surface);color:var(--ink);max-width:100%}
input.lt{direction:ltr;width:12em}
form.inl{display:inline-flex;gap:8px;align-items:center;flex-wrap:wrap;margin:0}
form.add{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:14px 0 0;padding-top:12px;border-top:1px dashed var(--border)}
form.add label,form.pwf label{display:inline-flex;gap:6px;align-items:center}
form.pwf{display:flex;gap:10px 16px;align-items:center;flex-wrap:wrap;margin:10px 0 0}
button.b{font:inherit;font-size:.88rem;font-weight:700;padding:5px 14px;border-radius:8px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer}
button.b.pri{background:#1d4f91;border-color:#1d4f91;color:#fff}
button.b.del{color:var(--crit)}
td .acts{display:flex;gap:8px;flex-wrap:wrap}
.hint{color:var(--muted);font-size:.84rem}
details.cmds summary{cursor:pointer;color:#1d4f91;font-weight:700;font-size:.9rem}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) details.cmds summary{color:#8db7f0}}
:root[data-theme="dark"] details.cmds summary{color:#8db7f0}
.cmd{display:flex;gap:8px;align-items:flex-start;margin:8px 0;min-width:0}
.cmd .cl{flex:none;font-size:.82rem;color:var(--muted);width:4.2em;padding-top:4px}
.cmd code{flex:1 1 auto;min-width:0;white-space:pre-wrap;word-break:break-all;display:block;padding:6px 10px;font-size:.8rem;line-height:1.6}
.cmd code.cred{direction:rtl;text-align:start;font-size:.95rem;font-family:Vazirmatn,Tahoma,sans-serif}
.cmd .cp{flex:none;font:inherit;font-size:.8rem;padding:4px 10px;border-radius:7px;border:1px solid var(--border);background:var(--surface);color:var(--ink);cursor:pointer}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .wrap a:not(.tog):not([class]){color:#8db7f0}}
:root[data-theme="dark"] .wrap a:not(.tog):not([class]){color:#8db7f0}
@media (max-width:760px){td.act,tr:last-child td.act{display:block}td.act::before{content:none}
 .cmd{flex-wrap:wrap}.cmd code{flex-basis:100%;order:2}.cmd .cl{width:auto;flex:1 1 auto}}
.login{max-width:420px;margin:40px auto 0}
.login h1.lb{display:flex;gap:10px;align-items:center;color:#1d4f91;margin-bottom:10px}.login h1.lb .ico{width:32px;height:32px;flex:none}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .login h1.lb{color:#8db7f0}}
:root[data-theme="dark"] .login h1.lb{color:#8db7f0}
.login .what{line-height:1.9;margin:0 0 6px}
.login form{display:flex;flex-direction:column;gap:12px}
.login label{display:flex;flex-direction:column;gap:4px;font-weight:600}
.login input{font-size:1rem;padding:8px 12px;direction:ltr}
.login button{font:inherit;font-weight:700;padding:9px;border-radius:9px;border:0;background:#1d4f91;color:#fff;cursor:pointer;font-size:1rem}
</style>"""

COPY_JS = """<script>
document.addEventListener("click",function(e){var b=e.target.closest&&e.target.closest("button.cp");if(!b)return;
 var t=(b.previousElementSibling||{}).textContent||"";
 function done(){var o=b.textContent;b.textContent="کپی شد";setTimeout(function(){b.textContent=o},1500)}
 if(navigator.clipboard&&window.isSecureContext){navigator.clipboard.writeText(t).then(done)}
 else{var r=document.createRange();r.selectNodeContents(b.previousElementSibling);var s=getSelection();s.removeAllRanges();s.addRange(r);try{document.execCommand("copy");done()}catch(x){}}});
document.addEventListener("submit",function(e){var m=e.target.getAttribute("data-confirm");if(m&&!confirm(m))e.preventDefault()});
</script>"""


def _head(title, css):
    return ("<!doctype html><html lang=fa dir=rtl><head><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            f"<meta name=robots content=noindex><title>{rr.esc(title)} | {rr.SITE_NAME}</title>{rr.font_css('/font/vazirmatn.woff2')}{css}{ACCESS_CSS}</head><body><div class=wrap>")


def login_page(css, msg=None, nxt="/", name="", note=None):
    esc = rr.esc
    m = f'<div class="fp-msg err">{esc(msg)}</div>' if msg else ""
    n = f'<div class="fp-msg ok"><p>{esc(note)}</p></div>' if note else ""
    # the site's name and mark, and one line on what is behind the door (2026-10-13, rows 30 and 36 of the site plan)
    return (_head("ورود", css) +
            f'<div class="login"><h1 class="lb">{rr.SITE_ICON}<span>{rr.SITE_NAME}</span></h1>'
            '<p class="what">گزارش مصرف یک حساب Claude در همهٔ سیستم‌های متصل به آن: سهم هر سیستم و پروژه از سقف هفتگی، روند هفته‌ها و پیش‌بینی رسیدن به سقف.</p>'
            f'<p class="sub">برای دیدن گزارش وارد شوید.</p>{n}{m}'
            f'<section><form method="post" action="/login"><input type="hidden" name="next" value="{esc(nxt)}">'
            f'<label>نام کاربری<input type="text" name="u" value="{esc(name)}" autocomplete="username" autocapitalize="none" spellcheck="false" required autofocus></label>'
            '<label>گذرواژه<input type="password" name="p" autocomplete="current-password" required></label>'
            '<button type="submit">ورود</button></form></section>'
            '<p class="hint">نام کاربری و گذرواژه را صاحب گزارش می‌دهد. مرورگر شما را ۹۰ روز به خاطر می‌سپارد.</p></div></div></body></html>')


def access_page(css, nav, me, via, systems, old_keys, base, ago, msg=None, who="owner", scope=None):
    """/access: the owner's own sign-in, the viewers, the systems, and the old links.
    systems: [{name, key, last (UTC datetime or None)}]; ago(minutes) -> Persian.
    who (2026-10-08): "owner" sees all of it; "scoped", a viewer of the system `scope`, sees the same page cut to that system
    (its viewers, its own row with «دستور اتصال» and «کلید تازه»; `systems` holds only it); "viewer", who sees every system,
    only their own sign-in. Adding a system, «باطل کردن کلید» and the old links stay the owner's."""
    esc, fa = rr.esc, rr.fa
    now = datetime.now(timezone.utc)

    def when(s):
        if not s:
            return '<span class="hint">هنوز وارد نشده</span>'
        t = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return esc(ago((now - t).total_seconds() / 60))

    flash_html = ""
    if msg:
        kind, body = msg
        flash_html = f'<div class="fp-msg {"ok" if kind == "ok" else "err"}">{body}</div>'

    # sign-in of the owner
    if via == "session":
        mine = (f'<p>با نام کاربری <bdi class="lat"><b>{esc(me["name"])}</b></bdi> وارد شده‌اید. '
                '<a href="/logout">خروج از این مرورگر</a></p>'
                '<form class="pwf" method="post" action="/access"><input type="hidden" name="do" value="pw">'
                '<label>گذرواژهٔ کنونی <input type="password" name="cur" autocomplete="current-password" required></label>'
                '<label>گذرواژهٔ تازه <input type="password" name="new" autocomplete="new-password" minlength="8" required></label>'
                '<label>تکرار آن <input type="password" name="new2" autocomplete="new-password" minlength="8" required></label>'
                '<button class="b pri" type="submit">عوض کردن گذرواژه</button></form>'
                '<p class="hint">گذرواژهٔ تازه دست‌کم ۸ نویسه باشد. مرورگرهای دیگری که با آن وارد شده‌اند، وارد می‌مانند.</p>')
    else:
        mine = ('<p>با پیوند قدیمی کلیددار وارد شده‌اید، نه با گذرواژه. برای ورود با گذرواژه، از '
                '<a href="/logout">این‌جا خارج شوید</a> و با نام کاربری خودتان وارد شوید.</p>')
    sec_me = f'<section><h2>ورود شما</h2>{mine}</section>'

    # viewers
    sysnames = [s["name"] for s in systems]
    vrows = ""
    for name, u in sorted(users().items()):
        if u.get("role") != "viewer" or (who == "scoped" and (u.get("scope") != scope or name == me["name"])):
            continue
        sees = "همهٔ سیستم‌ها" if not u.get("scope") else f'فقط سیستم <bdi class="lat">{esc(u["scope"])}</bdi>'
        if who == "owner":  # the owner changes what a viewer sees in place (2026-10-08); the viewer stays signed in
            cur = u.get("scope") or ""
            so = "".join(f'<option value="{esc(v)}"{" selected" if v == cur else ""}>{t}</option>'
                         for v, t in [("", "همهٔ سیستم‌ها")] + [(s, f"فقط {esc(s)}") for s in sysnames + ([cur] if cur and cur not in sysnames else [])])
            # a viewer of every system may still name one system's projects (2026-10-09); a viewer of one system names that one's
            own = u.get("own") or ""
            oo = "".join(f'<option value="{esc(v)}"{" selected" if v == own else ""}>{t}</option>'
                         for v, t in [("", "هیچ سیستمی")] + [(s, esc(s)) for s in sysnames + ([own] if own and own not in sysnames else [])])
            sees = (f'<form class="inl scf" method="post" action="/access"><input type="hidden" name="do" value="vscope">'
                    f'<input type="hidden" name="name" value="{esc(name)}"><select name="scope" aria-label="چه ببیند">{so}</select>'
                    + (f'<label class="own">نام‌گذاری پروژه‌های <select name="own" aria-label="پروژه‌های کدام سیستم را نام دهد">{oo}</select></label>'
                       if not cur else "")
                    + f'<button class="b" type="submit">ذخیره</button></form>')
        vrows += (f'<tr><td data-label="نام کاربری"><span class="v"><bdi class="lat"><b>{esc(name)}</b></bdi></span></td>'
                  f'<td data-label="چه می‌بیند"><span class="v">{sees}</span></td>'
                  f'<td data-label="آخرین بازدید"><span class="v">{when(u.get("seen"))}</span></td>'
                  f'<td class="act" data-label=""><div class="acts">'
                  f'<form class="inl" method="post" action="/access" data-confirm="گذرواژهٔ تازه برای {esc(name)} ساخته شود؟ گذرواژهٔ کنونی‌اش دیگر کار نمی‌کند.">'
                  f'<input type="hidden" name="do" value="vreset"><input type="hidden" name="name" value="{esc(name)}"><button class="b" type="submit">گذرواژهٔ تازه</button></form>'
                  f'<form class="inl" method="post" action="/access" data-confirm="دسترسی {esc(name)} برداشته شود؟">'
                  f'<input type="hidden" name="do" value="vdel"><input type="hidden" name="name" value="{esc(name)}"><button class="b del" type="submit">برداشتن</button></form>'
                  '</div></td></tr>')
    vtable = (f'<table><thead><tr><th>نام کاربری</th><th>چه می‌بیند</th><th>آخرین بازدید</th><th></th></tr></thead><tbody>{vrows}</tbody></table>'
              if vrows else '<p class="hint">هنوز بیننده‌ای نساخته‌اید.</p>')
    opts = '<option value="">همهٔ سیستم‌ها</option>' + "".join(f'<option value="{esc(s)}">فقط {esc(s)}</option>' for s in sysnames)
    oopts = '<option value="">هیچ سیستمی</option>' + "".join(f'<option value="{esc(s)}">{esc(s)}</option>' for s in sysnames)
    what = (f'<label>چه ببیند <select name="scope">{opts}</select></label>'
            f'<label>نام‌گذاری پروژه‌های <select name="own">{oopts}</select></label>' if who == "owner" else
            f'<input type="hidden" name="scope" value="{esc(scope or "")}"><span>فقط سیستم <bdi class="lat">{esc(scope or "")}</bdi></span>')
    intro_v = ('<p class="hint">هر بیننده با نام کاربری و گذرواژهٔ خودش وارد می‌شود. بیننده‌ای که فقط یک سیستم را می‌بیند، '
             'روزها، مدل‌ها، نشست‌ها و ابزارهای همان سیستم را می‌بیند و فهرست سیستم‌ها، صفحهٔ وضعیت سیستم‌ها و نام سیستم‌های دیگر را نمی‌بیند؛ '
             'سقف هفتگی و پیش‌بینی را مثل همه برای کل حساب می‌بیند. در همین صفحه گذرواژه‌اش را عوض می‌کند، بیننده‌های همان سیستم را می‌سازد و برمی‌دارد، '
             'و دستور اتصال و کلید تازهٔ همان سیستم را می‌گیرد؛ در صفحهٔ «نام‌گذاری پروژه‌ها» هم پروژه‌های همان سیستم را نام می‌دهد یا کنار می‌گذارد. '
             'بیننده‌ای که همهٔ سیستم‌ها را می‌بیند، پروژه‌های سیستمی را نام می‌دهد که در «نام‌گذاری پروژه‌های» برایش برگزیده‌اید، و اگر «هیچ سیستمی» باشد، هیچ پروژه‌ای را. '
             'زبانهٔ «پروژه‌ها»ی گزارش را همهٔ بیننده‌ها می‌بینند؛ شمردن دوبارهٔ پروژه‌های کنارگذاشته فقط کار شماست. '
             'برای عوض کردن دسترسی یک بیننده، در ستون «چه می‌بیند» گزینهٔ تازه را بردارید و «ذخیره» را بزنید؛ لازم نیست دوباره وارد شود.</p>')
    if who == "scoped":
        intro_v = (f'<p class="hint">بیننده‌های دیگر سیستم <bdi class="lat">{esc(scope)}</bdi>. هر کدام با نام کاربری و گذرواژهٔ خودش وارد می‌شود و، مثل شما، '
                   'فقط همین سیستم را می‌بیند؛ سقف هفتگی و پیش‌بینی را برای کل حساب.</p>')
    sec_v = ('<section><h2>بیننده‌ها</h2>' + intro_v +
             f'{vtable}<form class="add" method="post" action="/access"><input type="hidden" name="do" value="vadd">'
             '<label>نام کاربری <input class="lt" type="text" name="name" pattern="[a-z0-9][a-z0-9._-]{1,31}" required placeholder="مثلاً viewer1" '
             'autocapitalize="none" spellcheck="false"></label>'
             f'{what}<button class="b pri" type="submit">ساختن بیننده</button>'
             '<span class="hint">حروف کوچک لاتین، رقم، نقطه، خط تیره؛ گذرواژه را صفحه می‌سازد و یک بار نشان می‌دهد.</span></form></section>')

    # systems
    srows = ""
    for s in systems:
        if s["key"]:
            st = (f'آخرین ارسال {esc(ago((now - s["last"]).total_seconds() / 60))}' if s["last"] else
                  '<span class="hint">هنوز چیزی نفرستاده</span>')
            acts = (f'<form class="inl" method="post" action="/access" data-confirm="کلید تازه برای {esc(s["name"])} ساخته شود؟ '
                    f'تا دستور تازه روی خود سیستم زده نشود، ارسالش می‌ایستد.">'
                    f'<input type="hidden" name="do" value="srot"><input type="hidden" name="name" value="{esc(s["name"])}"><button class="b" type="submit">کلید تازه</button></form>')
            if who == "owner":
                acts += (f'<form class="inl" method="post" action="/access" data-confirm="کلید {esc(s["name"])} باطل شود؟ دیگر نمی‌تواند داده بفرستد؛ داده‌های گذشته‌اش می‌ماند.">'
                         f'<input type="hidden" name="do" value="sdel"><input type="hidden" name="name" value="{esc(s["name"])}"><button class="b del" type="submit">باطل کردن کلید</button></form>')
            cmd = f'<details class="cmds"><summary>دستور اتصال</summary>{_cmd_html(base, s["key"], not s["last"])}</details>'
        elif who != "owner":
            st = '<span class="hint">کلید ندارد و نمی‌تواند بفرستد؛ کلید تازه را صاحب حساب می‌سازد</span>'
            acts, cmd = "", ""
        else:
            st = '<span class="hint">کلید ندارد و نمی‌تواند بفرستد؛ داده‌های گذشته‌اش در گزارش می‌ماند</span>'
            acts = (f'<form class="inl" method="post" action="/access"><input type="hidden" name="do" value="sadd">'
                    f'<input type="hidden" name="name" value="{esc(s["name"])}"><button class="b" type="submit">ساختن کلید</button></form>')
            cmd = ""
        srows += (f'<tr><td data-label="سیستم"><span class="v"><bdi class="lat"><b>{esc(s["name"])}</b></bdi></span></td>'
                  f'<td data-label="وضعیت"><span class="v">{st}</span></td>'
                  f'<td class="act" data-label=""><div class="acts">{acts}</div>{cmd}</td></tr>')
    if who == "scoped":
        sec_s = ('<section><h2>سیستم شما</h2><p class="hint">این سیستم با کلید خودش داده می‌فرستد و کلید درون «دستور اتصال» است. اگر کلید جای دیگری افتاده است، '
                 '«کلید تازه» بسازید و دستور تازه را روی خود سیستم بزنید؛ تا آن وقت ارسالش می‌ایستد.</p>'
                 f'<table><thead><tr><th>سیستم</th><th>وضعیت</th><th></th></tr></thead><tbody>{srows}</tbody></table></section>')
    else:
        sec_s = ('<section><h2>سیستم‌ها</h2><p class="hint">هر سیستم با کلید خودش داده می‌فرستد و کلید درون «دستور اتصال» است؛ لازم نیست جای دیگری نگهش دارید. '
             'برای سیستم تازه، نامش را بنویسید و دستوری را که ساخته می‌شود برای گردانندهٔ آن بفرستید.</p>'
             f'<table><thead><tr><th>سیستم</th><th>وضعیت</th><th></th></tr></thead><tbody>{srows}</tbody></table>'
             '<form class="add" method="post" action="/access"><input type="hidden" name="do" value="sadd">'
             '<label>نام سیستم تازه <input class="lt" type="text" name="name" pattern="[A-Za-z0-9][A-Za-z0-9._-]{0,31}" required placeholder="مثلاً LAB" '
             'spellcheck="false"></label><button class="b pri" type="submit">افزودن سیستم</button>'
             '<span class="hint">حروف لاتین، رقم، نقطه، خط تیره؛ همین نام در گزارش می‌آید.</span></form></section>')

    if who == "viewer":
        sec_v = sec_s = ""
    # old links
    sec_o = ""
    if old_keys and who == "owner":
        if via == "session":
            act = (f'<form class="inl" method="post" action="/access" data-confirm="همهٔ پیوندهای قدیمی کلیددار باطل شوند؟ هر کس با آن‌ها وارد شده است، '
                   f'باید با نام کاربری و گذرواژه وارد شود."><input type="hidden" name="do" value="oldoff">'
                   f'<button class="b del" type="submit">باطل کردن پیوندهای قدیمی</button></form>')
        else:
            act = '<p class="hint">این دکمه پس از ورود با گذرواژه پیدا می‌شود، تا با باطل شدن پیوندها از گزارش بیرون نمانید.</p>'
        sec_o = (f'<section><h2>پیوندهای قدیمی</h2><p>{fa(old_keys)} پیوند کلیددار از پیش از گذرواژه‌ها هنوز کار می‌کند (پیوند صاحب حساب و پیوند اشتراک). '
                 'هر کس یکی از آن‌ها را داشته باشد، بی‌گذرواژه وارد می‌شود. وقتی خودتان و بیننده‌ها با گذرواژه وارد شدید، باطلشان کنید.</p>'
                 f'{act}</section>')

    ln = datetime.now()
    sub = ("چه کسی گزارش را می‌بیند و کدام سیستم داده می‌فرستد." if who == "owner" else
           f'گذرواژهٔ شما، بیننده‌های سیستم <bdi class="lat">{esc(scope)}</bdi> و کلید آن.' if who == "scoped" else "گذرواژهٔ شما.")
    return (_head("دسترسی‌ها", css) + nav +
            f'<h1>دسترسی‌ها</h1><p class="sub">{sub} {rr.jfull(ln)}، ساعت {rr.hm(ln)}</p>'
            f'{flash_html}{sec_me}{sec_v}{sec_s}{sec_o}</div>{COPY_JS}</body></html>')


# ---------------------------------------------------------------- the panel's actions
def apply(form, me, via, keys_load, keys_save, sysnames, base, who="owner", scope=None):
    """One action of /access. Returns (kind, html) for the one-time message. `who` and `scope` as in access_page: a viewer of
    every system may only change their password; a viewer of one system also make, reset and remove the other viewers of
    that system and make it a new key."""
    esc = rr.esc
    do = form.get("do")
    name = (form.get("name") or "").strip()
    if who != "owner":
        allowed = ("pw",) if who == "viewer" else ("pw", "vadd", "vreset", "vdel", "srot")
        if do not in allowed:
            return "err", "این کار با دسترسی شما ممکن نیست."
        if do == "vadd":
            form = {**form, "scope": scope}
        elif do in ("vreset", "vdel"):
            u = users().get(name)
            if not u or u.get("scope") != scope or name == me["name"]:
                return "err", "این بیننده پیدا نشد."
        elif do == "srot" and name != scope:
            return "err", "این کار با دسترسی شما ممکن نیست."
    if do == "pw":
        if via != "session":
            return "err", "برای عوض کردن گذرواژه باید با گذرواژه وارد شده باشید."
        u = users().get(me["name"])
        if not u or not check_pw(form.get("cur") or "", u["hash"]):
            return "err", "گذرواژهٔ کنونی درست نیست؛ گذرواژه عوض نشد."
        new = form.get("new") or ""
        if len(new) < 8:
            return "err", "گذرواژهٔ تازه باید دست‌کم ۸ نویسه باشد؛ گذرواژه عوض نشد."
        if new != (form.get("new2") or ""):
            return "err", "گذرواژهٔ تازه و تکرارش یکی نیستند؛ گذرواژه عوض نشد."
        with LOCK:
            uu = users()
            uu[me["name"]]["hash"] = hash_pw(new)
            save_users(uu)
        return "ok", "<p>گذرواژهٔ شما عوض شد.</p>"
    if do == "vadd":
        name = name.lower()
        scope = (form.get("scope") or "").strip() or None
        if not NAME_RE.match(name):
            return "err", "نام کاربری باید با حرف کوچک لاتین یا رقم شروع شود و ۲ تا ۳۲ نویسه از حروف کوچک لاتین، رقم، نقطه یا خط تیره باشد."
        if name in users():
            return "err", f"نام کاربری {esc(name)} پیش‌تر ساخته شده است."
        own = None if scope else (form.get("own") or "").strip() or None
        if (scope and scope not in sysnames) or (own and own not in sysnames):
            return "err", "این سیستم شناخته نیست."
        pw = set_user(name, "viewer", scope, own=own)
        what = ("همهٔ سیستم‌ها" if not scope else f"فقط سیستم {esc(scope)}") + (f"، و نام‌گذاری پروژه‌های {esc(own)}" if own else "")
        return "ok", (f'<p>بیننده ساخته شد ({what}). این را برایش بفرستید؛ گذرواژه فقط همین یک بار نشان داده می‌شود:</p>'
                      f'<div class="cmd"><code class="cred">نشانی: {esc(base)}\nنام کاربری: {esc(name)}\nگذرواژه: {esc(pw)}</code><button type="button" class="cp">کپی</button></div>')
    if do == "vreset":
        u = users().get(name)
        if not u or u.get("role") != "viewer":
            return "err", "این بیننده پیدا نشد."
        pw = set_user(name, "viewer", u.get("scope"))
        return "ok", (f'<p>گذرواژهٔ تازهٔ {esc(name)} ساخته شد و گذرواژهٔ پیشین دیگر کار نمی‌کند. این را برایش بفرستید؛ فقط همین یک بار نشان داده می‌شود:</p>'
                      f'<div class="cmd"><code class="cred">نشانی: {esc(base)}\nنام کاربری: {esc(name)}\nگذرواژه: {esc(pw)}</code><button type="button" class="cp">کپی</button></div>')
    if do == "vscope":
        u = users().get(name)
        if not u or u.get("role") != "viewer":
            return "err", "این بیننده پیدا نشد."
        new = (form.get("scope") or "").strip() or None
        # the second select is on the form only while the viewer sees every system; without it the choice stays as it was
        own = None if new else ((form.get("own") or "").strip() or None) if "own" in form else u.get("own")
        if (new and new not in sysnames) or (own and own not in sysnames):
            return "err", "این سیستم شناخته نیست."
        if new == u.get("scope") and own == u.get("own"):
            return "ok", f"<p>دسترسی {esc(name)} همان بود و تغییری نکرد.</p>"
        with LOCK:
            uu = users()
            uu[name]["scope"] = new
            uu[name]["own"] = own
            save_users(uu)
        what = "همهٔ سیستم‌ها" if not new else f'فقط سیستم <bdi class="lat">{esc(new)}</bdi>'
        names = (f'پروژه‌های <bdi class="lat">{esc(new)}</bdi>' if new else f'پروژه‌های <bdi class="lat">{esc(own)}</bdi>' if own
                 else "هیچ پروژه‌ای")
        return "ok", (f"<p>{esc(name)} از این پس {what} را می‌بیند و در صفحهٔ «نام‌گذاری پروژه‌ها» {names} را نام می‌دهد. "
                      "اگر وارد است، لازم نیست دوباره وارد شود؛ با بارگذاری دوبارهٔ صفحه، دسترسی تازه را دارد.</p>")
    if do == "vdel":
        u = users().get(name)
        if not u or u.get("role") != "viewer":
            return "err", "این بیننده پیدا نشد."
        delete_user(name)
        return "ok", f"<p>دسترسی {esc(name)} برداشته شد و اگر وارد بود، بیرون رفت.</p>"
    if do in ("sadd", "srot", "sdel"):
        if not SYS_RE.match(name):
            return "err", "نام سیستم باید ۱ تا ۳۲ نویسه از حروف لاتین، رقم، نقطه یا خط تیره باشد و با حرف یا رقم شروع شود."
        k = keys_load()
        old = [x for x, n in k["systems"].items() if n == name]
        if do == "sadd" and old:
            return "err", f"سیستم {esc(name)} پیش‌تر کلید دارد."
        if do in ("srot", "sdel") and not old:
            return "err", f"سیستم {esc(name)} کلیدی ندارد."
        for x in old:
            k["systems"].pop(x)
        if do == "sdel":
            keys_save(k)
            return "ok", f"<p>کلید {esc(name)} باطل شد. داده‌های گذشته‌اش در گزارش می‌ماند.</p>"
        key = "sys_" + secrets.token_urlsafe(24)
        k["systems"][key] = name
        keys_save(k)
        fresh = do == "sadd" and name not in sysnames
        head = (f"<p>سیستم {esc(name)} افزوده شد. این دستور را برای گردانندهٔ آن بفرستید:</p>" if do == "sadd" and fresh else
                f"<p>کلید تازهٔ {esc(name)} ساخته شد و کلید پیشین دیگر کار نمی‌کند. تا این دستور روی خود سیستم زده نشود، ارسالش می‌ایستد:</p>"
                if do == "srot" else f"<p>کلید {esc(name)} ساخته شد. این دستور را روی خود سیستم بزنید:</p>")
        return "ok", head + _cmd_html(base, key, fresh)
    if do == "oldoff":
        if via != "session":
            return "err", "برای باطل کردن پیوندهای قدیمی باید با گذرواژه وارد شده باشید."
        k = keys_load()
        n = len(k["owner"]) + len(k["share"])
        k["owner"], k["share"] = [], []
        keys_save(k)
        return "ok", f"<p>{rr.fa(n)} پیوند قدیمی باطل شد. از این پس ورود فقط با نام کاربری و گذرواژه است.</p>"
    return "err", "این کار شناخته نیست."
