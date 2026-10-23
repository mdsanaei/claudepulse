"""Efficiency analysis of one report period (approved on 2026-10-06, private/designs/report-additions-design.md): agents, context size,
compactions, cache rebuilds after pauses, effort and thinking, skills, tools and errors, active time, and the problems shown
at the top of the report, each with an English prompt that an agent can act on.

`analyze()` takes the records the engine already built for the period (one dict per API response, with `ts`, `proj`,
`sess`, `sub`, `model`, `speed`, `v`, `cost`, `tc`, `src`, `eff`, `th`, `skill`) and reads the detail tables of the ledger
(agent_runs, tool_calls, session_events, project_paths). Numbers only; the Persian text is written by report_render.
"""
import collections
import os
import re
import statistics
from datetime import datetime, timezone

FMT = "%Y-%m-%d %H:%M:%S"
CTX_BUCKETS = [(0, 50_000), (50_000, 150_000), (150_000, 300_000), (300_000, 600_000), (600_000, None)]
EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
DEFAULTS = {
    "cheap_agent_model": "claude-sonnet-5-5",   # what an agent doing routine work is repriced on
    "long_context_tokens": 300_000,
    "long_context_share": 0.40,                  # of a project's main-session use, above long_context_tokens
    "min_project_share": 0.03,                   # a project below this share of the period gets no problem rows
    "cache_rebuild_share": 0.05,
    "cache_rebuild_min_usd": 10,
    "inherited_share": 0.10,
    "inherited_min_usd": 20,
    "tool_error_rate": 0.08,
    "tool_error_min_calls": 100,
    "ignore": [],                                # project names, or "project/kind" (kind: old_model, inherited_agents, long_context, cache_rebuilds, tool_errors)
}
REBUILD_GAP_MIN = 5          # the default prompt cache lives 5 minutes
ACTIVE_GAP_MIN = 5           # pauses longer than this are not active work
AGENT_ACTIVE_GAP_MIN = 15
HOME = os.path.expanduser("~")


def settings_of(settings):
    d = dict(DEFAULTS)
    d.update((settings or {}).get("efficiency") or {})
    return d


def utc(t):
    return t.astimezone().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().replace(tzinfo=None)


def ctx_of(r):
    v = r["v"]
    return v[0] + v[2] + v[3] + v[4]


def med(xs):
    return statistics.median(xs) if xs else None


def pctl(xs, q):
    s = sorted(xs)
    return s[min(len(s) - 1, int(len(s) * q))] if s else None


def r2(x):
    return round(x, 2) if x is not None else None


def expensive(model):
    m = (model or "").lower()
    return "opus" in m or "fable" in m or "mythos" in m


def active_minutes(times, gap):
    t = sorted(times)
    return sum(g for g in ((b - a).total_seconds() / 60 for a, b in zip(t, t[1:])) if g <= gap)


def analyze(conn, cur, names, titles, pricer, settings, a, b, wfun, old_models=None, span_label=None):
    """Everything for the efficiency page and the problems box, over the records `cur` of [a, b) (b = the end or now)."""
    S = settings_of(settings)
    S["_real"] = settings.get("_money") == "real"  # the records' dollars are the subscription's share (2026-10-11)
    total = sum(r["cost"] for r in cur)
    have_w = bool(cur) and all(wfun(r) is not None for r in cur)
    nm = lambda p: names.get(p, p)
    hide = set(settings.get("hide_projects") or ())  # projects the report leaves out (usage_engine.hidden_projects); `cur` has none
    only = settings.get("_sessions")  # with several accounts: the sessions of the account the page is for (None = every session)

    def pts(rs):
        return sum(r["cost"] * wfun(r) for r in rs) if have_w else None

    def sh(x):
        return round(x / total, 4) if total else 0

    for r in cur:
        r["_ctx"] = ctx_of(r)
    proj_cost = collections.defaultdict(float)
    for r in cur:
        proj_cost[r["proj"]] += r["cost"]
    first_detail = conn.execute("SELECT min(ts) FROM tool_calls").fetchone()[0]
    with_detail = sum(r["cost"] for r in cur if r.get("eff") is not None or r.get("th") is not None)
    out = {"from": a.strftime(FMT), "to": b.strftime(FMT), "cost_usd": round(total, 2), "pct_points": r2(pts(cur)),
           "detail_from": local(first_detail).strftime(FMT) if first_detail else None,
           "detail_cost_share": sh(with_detail), "thresholds": {k: v for k, v in S.items() if k != "ignore"}}

    # ---- context size
    buckets = []
    for lo, hi in CTX_BUCKETS:
        rs = [r for r in cur if r["_ctx"] >= lo and (hi is None or r["_ctx"] < hi)]
        mc = sum(r["cost"] for r in rs if not r["sub"])
        scst = sum(r["cost"] for r in rs if r["sub"])
        buckets.append({"from": lo, "to": hi, "responses": len(rs), "main_cost_usd": round(mc, 2), "sub_cost_usd": round(scst, 2),
                        "share": sh(mc + scst), "pct_points": r2(pts(rs))})
    main = [r for r in cur if not r["sub"]]
    sub = [r for r in cur if r["sub"]]
    L = S["long_context_tokens"]
    by_sess = collections.defaultdict(list)
    for r in main:
        by_sess[(r["proj"], r["sess"])].append(r)
    sess_rows = []
    for (p, s), rs in by_sess.items():
        m_ = med([r["_ctx"] for r in rs])
        sess_rows.append({"project": nm(p), "slug": p, "session_id": s, "title": titles.get(s), "median_context": int(m_),
                          "max_context": max(r["_ctx"] for r in rs), "responses": len(rs),
                          "cost_usd": round(sum(r["cost"] for r in rs), 2), "pct_points": r2(pts(rs))})
    high = sorted([x for x in sess_rows if x["median_context"] > L], key=lambda x: -x["cost_usd"])
    out["context"] = {
        "buckets": buckets, "long_threshold": L,
        "long_share": sh(sum(r["cost"] for r in cur if r["_ctx"] >= L)),
        "long_pct_points": r2(pts([r for r in cur if r["_ctx"] >= L])),
        "median_main": int(med([r["_ctx"] for r in main]) or 0), "median_sub": int(med([r["_ctx"] for r in sub]) or 0),
        "max": max([r["_ctx"] for r in cur] or [0]),
        "sessions": len(by_sess), "sessions_high": len(high), "sessions_high_rows": high[:10],
    }

    # ---- compactions
    comp = [(local(ts), p, s, sub_, x, y, z, t) for ts, p, s, sub_, x, y, z, t in conn.execute(
        "SELECT ts,project,session,is_subagent,a,b,c,text FROM session_events WHERE kind='compact' AND ts>=? AND ts<? ORDER BY ts",
        (utc(a), utc(b))) if p not in hide and (only is None or s in only)]
    cp = collections.Counter(nm(c[1]) for c in comp)
    out["compactions"] = {
        "count": len(comp), "manual": sum(1 for c in comp if c[7] == "manual"), "auto": sum(1 for c in comp if c[7] == "auto"),
        "median_pre": int(med([c[4] or 0 for c in comp]) or 0), "median_post": int(med([c[5] or 0 for c in comp]) or 0),
        "median_seconds": round((med([c[6] or 0 for c in comp]) or 0) / 1000), "max_pre": max([c[4] or 0 for c in comp] or [0]),
        "by_project": [{"project": k, "count": n} for k, n in cp.most_common(10)],
    }

    # ---- agent runs (one subagent log file = one run)
    meta = {}
    srcs = {r["src"] for r in sub if r.get("src")}
    for row in conn.execute("SELECT source,agent_type,description,requested_model,tool_use_id,shape,depth FROM agent_runs"):
        if row[0] in srcs:
            meta[row[0]] = row
    parent = {}
    tids = [m[4] for m in meta.values() if m[4]]
    for i in range(0, len(tids), 500):
        ch = tids[i:i + 500]
        parent.update(dict(conn.execute(
            "SELECT t.id, r.input+r.cache_write_5m+r.cache_write_1h+r.cache_read FROM tool_calls t JOIN responses r ON r.key=t.response_key "
            f"WHERE t.id IN ({','.join('?' * len(ch))})", ch)))
    by_src = collections.defaultdict(list)
    for r in cur:
        if r.get("src"):
            by_src[r["src"]].append(r)
    for rs in by_src.values():
        rs.sort(key=lambda r: r["ts"])
    cheap = S["cheap_agent_model"] if S["cheap_agent_model"] in pricer.models else None
    runs = []
    for src, rs in by_src.items():
        if not rs[0]["sub"]:
            continue
        m = meta.get(src)
        model = collections.Counter(r["model"] for r in rs).most_common(1)[0][0]
        c = sum(r["cost"] for r in rs)
        re_ = sum(pricer.cost(cheap, *r["v"], r["speed"])[0] * r.get("rf", 1.0) for r in rs) if cheap else None  # the page's dollars
        runs.append({
            "src": src, "project": nm(rs[0]["proj"]), "slug": rs[0]["proj"], "session_id": rs[0]["sess"], "title": titles.get(rs[0]["sess"]),
            "type": m[1] if m else None, "description": m[2] if m else None, "requested_model": m[3] if m else None,
            "meta": bool(m), "background": bool(m and m[5] == "background"), "model": model,
            "start": rs[0]["ts"].strftime(FMT), "end": rs[-1]["ts"].strftime(FMT),
            "span_min": round((rs[-1]["ts"] - rs[0]["ts"]).total_seconds() / 60, 1),
            "active_min": round(active_minutes([r["ts"] for r in rs], AGENT_ACTIVE_GAP_MIN), 1),
            "responses": len(rs), "cost_usd": round(c, 2), "pct_points": r2(pts(rs)),
            "ctx_start": rs[0]["_ctx"], "ctx_peak": max(r["_ctx"] for r in rs), "parent_ctx": parent.get(m[4]) if m and m[4] else None,
            "_cost": c, "_re": re_, "_w": (sum((r["cost"] - pricer.cost(cheap, *r["v"], r["speed"])[0] * r.get("rf", 1.0)) * wfun(r) for r in rs) if cheap and have_w else None),
        })
    runs.sort(key=lambda x: -x["_cost"])
    agg = collections.defaultdict(lambda: {"runs": 0, "cost": 0.0, "pts": 0.0, "spans": [], "peaks": [], "inherited": 0, "background": 0})
    for x in runs:
        g = agg[(x["type"], x["model"])]
        g["runs"] += 1
        g["cost"] += x["_cost"]
        g["pts"] += x["pct_points"] or 0
        g["spans"].append(x["span_min"])
        g["peaks"].append(x["ctx_peak"])
        g["inherited"] += x["meta"] and not x["requested_model"]
        g["background"] += x["background"]
    by_type = [{"type": t, "model": mdl, "runs": g["runs"], "cost_usd": round(g["cost"], 2), "share": sh(g["cost"]),
                "pct_points": round(g["pts"], 2) if have_w else None, "median_span_min": round(med(g["spans"]), 1),
                "max_span_min": round(max(g["spans"]), 1), "median_peak_ctx": int(med(g["peaks"])), "inherited": g["inherited"],
                "background": g["background"]}
               for (t, mdl), g in sorted(agg.items(), key=lambda kv: -kv[1]["cost"])]
    if len(by_type) > 12:
        rest = by_type[11:]
        by_type = by_type[:11] + [{"type": "_other", "model": None, "runs": sum(x["runs"] for x in rest),
                                   "cost_usd": round(sum(x["cost_usd"] for x in rest), 2), "share": round(sum(x["share"] for x in rest), 4),
                                   "pct_points": round(sum(x["pct_points"] for x in rest), 2) if have_w else None,
                                   "median_span_min": None, "max_span_min": round(max(x["max_span_min"] for x in rest), 1),
                                   "median_peak_ctx": None, "inherited": sum(x["inherited"] for x in rest),
                                   "background": sum(x["background"] for x in rest), "groups": len(rest)}]
    pub = lambda x: {k: v for k, v in x.items() if not k.startswith("_") and k != "src"}
    run_cost = sum(x["_cost"] for x in runs)
    pc = [x["parent_ctx"] for x in runs if x["parent_ctx"] is not None]
    inh = [x for x in runs if x["meta"] and not x["requested_model"] and expensive(x["model"])]
    out["agents"] = {
        "runs": len(runs), "cost_usd": round(run_cost, 2), "share": sh(run_cost), "pct_points": r2(pts(sub)),
        "with_meta": sum(1 for x in runs if x["meta"]), "background": sum(1 for x in runs if x["background"]),
        "median_span_min": r2(med([x["span_min"] for x in runs])), "p90_span_min": r2(pctl([x["span_min"] for x in runs], 0.9)),
        "max_span_min": r2(max([x["span_min"] for x in runs] or [0])),
        "median_ctx_start": int(med([x["ctx_start"] for x in runs]) or 0), "median_ctx_peak": int(med([x["ctx_peak"] for x in runs]) or 0),
        "median_parent_ctx": int(med(pc) or 0) if pc else None, "parent_ctx_known": len(pc),
        "inherited_expensive": {"runs": len(inh), "cost_usd": round(sum(x["_cost"] for x in inh), 2),
                                "saving_usd": round(sum(x["_cost"] - x["_re"] for x in inh), 2) if cheap else None,
                                "saving_pct_points": round(sum(x["_w"] for x in inh), 2) if cheap and have_w else None, "cheap_model": cheap},
        "by_type": by_type,
        "top_cost": [pub(x) for x in runs[:10]],
        "top_span": [pub(x) for x in sorted(runs, key=lambda x: -x["span_min"])[:10]],
    }

    # ---- costliest single responses
    rtype = {k: v[1] for k, v in meta.items()}
    out["top_responses"] = [{"at": r["ts"].strftime(FMT), "project": nm(r["proj"]), "session_id": r["sess"], "title": titles.get(r["sess"]),
                             "model": r["model"], "context": r["_ctx"], "output": r["v"][1], "sub": r["sub"],
                             "agent_type": rtype.get(r.get("src")) if r["sub"] else None, "fast": r["speed"] == "fast",
                             "cost_usd": round(r["cost"], 2), "pct_points": r2(pts([r]))}
                            for r in sorted(cur, key=lambda r: -r["cost"])[:10]]

    # ---- cache rebuilds: after a pause of more than 5 minutes, most of the context written to the cache again
    rb = []
    for rs in by_src.values():
        for p, q in zip(rs, rs[1:]):
            gap = (q["ts"] - p["ts"]).total_seconds() / 60
            w = q["v"][2] + q["v"][3]
            if gap > REBUILD_GAP_MIN and q["_ctx"] > 30_000 and w / q["_ctx"] > 0.5:
                rb.append((gap, q, q["tc"][2] + q["tc"][3]))
    rbp = collections.defaultdict(lambda: [0, 0.0, 0.0, 0, 0.0])
    for gap, q, c in rb:
        x = rbp[q["proj"]]
        x[0] += 1
        x[1] += c
        x[2] += c * wfun(q) if have_w else 0
        if q["sub"]:
            x[3] += 1
            x[4] += c
    rbc = sum(c for _, _, c in rb)
    out["cache_rebuilds"] = {
        "count": len(rb), "cost_usd": round(rbc, 2), "share": sh(rbc), "pct_points": round(sum(c * wfun(q) for _, q, c in rb), 2) if have_w else None,
        "main": {"count": sum(1 for _, q, _ in rb if not q["sub"]), "cost_usd": round(sum(c for _, q, c in rb if not q["sub"]), 2)},
        "sub": {"count": sum(1 for _, q, _ in rb if q["sub"]), "cost_usd": round(sum(c for _, q, c in rb if q["sub"]), 2)},
        "gap_5_60": {"count": sum(1 for g, _, _ in rb if g <= 60), "cost_usd": round(sum(c for g, _, c in rb if g <= 60), 2)},
        "gap_over_60": {"count": sum(1 for g, _, _ in rb if g > 60), "cost_usd": round(sum(c for g, _, c in rb if g > 60), 2)},
        "median_gap_min": r2(med([g for g, _, _ in rb])),
        "by_project": [{"project": nm(p), "slug": p, "count": x[0], "cost_usd": round(x[1], 2), "pct_points": round(x[2], 2) if have_w else None,
                        "project_share": round(x[1] / proj_cost[p], 4) if proj_cost[p] else 0, "sub_count": x[3], "sub_cost_usd": round(x[4], 2)}
                       for p, x in sorted(rbp.items(), key=lambda kv: -kv[1][1])],
    }

    # ---- effort and thinking
    ec = collections.defaultdict(lambda: [0, 0.0])
    for r in cur:
        e = ec[r.get("eff")]
        e[0] += 1
        e[1] += r["cost"]
    order = EFFORT_ORDER + sorted(k for k in ec if k and k not in EFFORT_ORDER) + [None]
    th = sum(r.get("th") or 0 for r in cur)
    outp = sum(r["v"][1] for r in cur)
    th_cost = 0.0
    for r in cur:
        pm = pricer.models.get(r["model"])
        if pm and r.get("th"):
            th_cost += r["th"] * pm["output"] * (pricer.fast if r["speed"] == "fast" else 1.0) * r.get("rf", 1.0) / 1e6
    pe = collections.defaultdict(lambda: collections.defaultdict(float))
    for r in cur:
        pe[r["proj"]][r.get("eff")] += r["cost"]
    out["effort"] = {
        "levels": [{"effort": k, "responses": ec[k][0], "cost_usd": round(ec[k][1], 2), "share": sh(ec[k][1])} for k in order if k in ec],
        "by_project": [{"project": nm(p), "shares": {str(k): round(v / proj_cost[p], 4) for k, v in d.items() if proj_cost[p]}}
                       for p, d in sorted(pe.items(), key=lambda kv: -proj_cost[kv[0]])[:10]],
        "thinking_tokens": th, "output_tokens": outp, "thinking_share_of_output": round(th / outp, 4) if outp else 0,
        "thinking_cost_usd": round(th_cost, 2), "thinking_share_of_cost": sh(th_cost),
    }

    # ---- skills
    skc = collections.defaultdict(lambda: [0, 0.0, []])
    for r in cur:
        x = skc[r.get("skill")]
        x[0] += 1
        x[1] += r["cost"]
        x[2].append(r)
    sk = sorted(skc.items(), key=lambda kv: -kv[1][1])
    out["skills"] = {"none_share": sh(skc[None][1]) if None in skc else 0,
                     "rows": [{"skill": k, "responses": x[0], "cost_usd": round(x[1], 2), "share": sh(x[1]), "pct_points": r2(pts(x[2]))}
                              for k, x in sk if k][:15], "count": sum(1 for k in skc if k)}

    # ---- tools, errors and lines changed
    tn = collections.defaultdict(lambda: [0, 0])
    tp = collections.defaultdict(lambda: [0, 0, 0, 0])
    tool_rows = [x[:5] for x in conn.execute("SELECT project,name,is_error,lines_add,lines_rm,session FROM tool_calls WHERE ts>=? AND ts<?",
                                             (utc(a), utc(b))) if x[0] not in hide and (only is None or x[5] in only)]
    for p, n, e, la, lr in tool_rows:
        tn[n or "?"][0] += 1
        tn[n or "?"][1] += e or 0
        x = tp[p]
        x[0] += 1
        x[1] += e or 0
        x[2] += la or 0
        x[3] += lr or 0
    calls = len(tool_rows)
    errs = sum(x[1] for x in tn.values())
    api = [x for x in conn.execute("SELECT project,session,b,text FROM session_events WHERE kind='api_error' AND ts>=? AND ts<?", (utc(a), utc(b)))
           if x[0] not in hide and (only is None or x[1] in only)]
    am = collections.Counter((t or "?")[:90] for _, _, _, t in api)
    out["tools"] = {
        "calls": calls, "errors": errs, "error_rate": round(errs / calls, 4) if calls else 0,
        "by_name": [{"name": k, "calls": x[0], "errors": x[1]} for k, x in sorted(tn.items(), key=lambda kv: -kv[1][0])][:15],
        "by_project": [{"project": nm(p), "slug": p, "calls": x[0], "errors": x[1], "error_rate": round(x[1] / x[0], 4) if x[0] else 0}
                       for p, x in sorted(tp.items(), key=lambda kv: -kv[1][0])],
        "api_errors": {"count": len(api), "network": sum(1 for x in api if x[2]), "sessions": len({(x[0], x[1]) for x in api}),
                       "messages": [{"text": k, "count": n} for k, n in am.most_common(5)]},
    }
    la_ = sum(x[2] for x in tp.values())
    lr_ = sum(x[3] for x in tp.values())
    # a Write that removed nothing is (almost always) a new file: its lines are counted, but shown apart from edits
    lnew = sum(la or 0 for _, n, _, la, lr in tool_rows if n == "Write" and not lr)

    # ---- active time and output
    hrs = active_minutes([r["ts"] for r in cur], ACTIVE_GAP_MIN) / 60
    pr_ts = collections.defaultdict(list)
    for r in cur:
        pr_ts[r["proj"]].append(r)
    by_p = []
    for p, rs in sorted(pr_ts.items(), key=lambda kv: -proj_cost[kv[0]]):
        h = active_minutes([r["ts"] for r in rs], ACTIVE_GAP_MIN) / 60
        x = tp.get(p, [0, 0, 0, 0])
        pp = pts(rs)
        by_p.append({"project": nm(p), "slug": p, "active_hours": round(h, 2), "cost_usd": round(proj_cost[p], 2), "pct_points": r2(pp),
                     "usd_per_hour": round(proj_cost[p] / h, 2) if h else None, "pct_per_hour": round(pp / h, 3) if h and pp is not None else None,
                     "lines_added": x[2], "lines_removed": x[3]})
    tp_ = pts(cur)
    out["activity"] = {"active_hours": round(hrs, 2), "usd_per_hour": round(total / hrs, 2) if hrs else None,
                       "pct_per_hour": round(tp_ / hrs, 3) if hrs and tp_ is not None else None,
                       "lines_added": la_, "lines_removed": lr_, "lines_in_new_files": lnew, "by_project": by_p}

    # ---- problems, each with an English prompt for an agent
    out["problems"] = problems(conn, out, runs, cur, names, proj_cost, total, S, old_models or [], span_label or f"{a:%Y-%m-%d %H:%M} to {b:%Y-%m-%d %H:%M}",
                               have_w, wfun, tool_rows=tp, rb=rbp, by_sess=sess_rows)
    for r in cur:
        r.pop("_ctx", None)
    return out, runs


# ---------------------------------------------------------------- problems
def ignored(S, project, kind):
    old = re.sub(r"[^\x00-\x7f]", "-", project)  # the name before Persian folder names were put back (usage_engine.dashed)
    for x in S.get("ignore") or []:
        if str(x) in (project, f"{project}/{kind}", old, f"{old}/{kind}"):
            return True
    return False


def money(pct, usd, real=False):
    """`real`: the dollars are the subscription's share (usage_engine.to_real, 2026-10-11), else API-equivalent value."""
    unit = "of the subscription" if real else "API-equivalent"
    return (f"about {pct:.1f} percentage points of the weekly limit (${usd:,.0f} {unit})" if pct is not None
            else f"about ${usd:,.0f} {unit}")


TAIL = ("Do not change settings outside this project; if one is needed, tell me what and why. "
        "Finish with a list of every file you changed.")


def problems(conn, E, runs, cur, names, proj_cost, total, S, old_models, span, have_w, wfun, tool_rows, rb, by_sess):
    paths = dict(conn.execute("SELECT project,cwd FROM project_paths"))
    out = []
    big = {p for p, c in proj_cost.items() if total and c / total >= S["min_project_share"]}

    def where(slug):
        return paths.get(slug) or slug

    def logs(slug):
        return os.path.join(HOME, ".claude", "projects", slug)

    def add(kind, slug, size, **kw):
        name = names.get(slug, slug)
        if ignored(S, name, kind):
            return
        out.append({"kind": kind, "project": name, "slug": slug, "path": where(slug), "logs": logs(slug), "size_usd": round(size, 2), **kw})

    slug_of = {names.get(s, s): s for s in proj_cost}

    # old model (same rule as the old-model callout it replaces)
    for o in old_models:
        if o.get("ignored"):
            continue
        p = o.get("saving_pct_points")
        if not ((p is not None and p >= 1) or (p is None and (o.get("saving_share_of_total") or 0) >= 0.01)):
            continue
        slug = slug_of.get(o["project"], o["project"])
        rs = [x for x in runs if x["slug"] == slug and x["model"] == o["model"]]
        inh = sum(1 for x in rs if x["meta"] and not x["requested_model"])
        asked = collections.Counter(x["requested_model"] for x in rs if x["requested_model"])
        clause = ""
        if inh or asked:
            parts = []
            if inh:
                parts.append(f"{inh} subagents that set no model and inherited it from the main session")
            for m_, n in asked.most_common():
                parts.append(f"{n} that asked for \"{m_}\" and still got {o['model']}")
            clause = ", including those of " + ", and ".join(parts)
        prompt = (f"In the project at {where(slug)}, Claude Code usage logs for {span} show that {o['responses']:,} responses ran on {o['model']}{clause}. "
                  f"Its successor, {o['successor']}, would have done the same work for {money(p, o['saving_usd'], S.get('_real'))} less.\n\n"
                  "Find every place that selects a model for this project: .claude/settings.json and .claude/settings.local.json (\"model\"), "
                  "agent definitions in .claude/agents/*.md (\"model:\" in the front matter), skills and scripts that pass a model, and any instructions in CLAUDE.md. "
                  f"Switch them to {o['successor']}, and give agents that do routine work (search, review, simple edits) an explicit model so they stop inheriting "
                  f"the main session's. If something in the project requires {o['model']}, leave it and explain why. " + TAIL)
        add("old_model", slug, o["saving_usd"], model=o["model"], successor=o["successor"], responses=o["responses"],
            saving_usd=o["saving_usd"], saving_pct_points=p, saving_share=o.get("saving_share_of_total"), inherited_runs=inh,
            asked_runs=sum(asked.values()), prompt=prompt)

    # agents that set no model and inherited an expensive one
    cheap = E["agents"]["inherited_expensive"]["cheap_model"]
    per = collections.defaultdict(list)
    for x in runs:
        if x["meta"] and not x["requested_model"] and expensive(x["model"]):
            per[x["slug"]].append(x)
    for slug, xs in per.items():
        c = sum(x["_cost"] for x in xs)
        if slug not in big or c < S["inherited_min_usd"] or c / proj_cost[slug] < S["inherited_share"]:
            continue
        sav = sum(x["_cost"] - x["_re"] for x in xs) if cheap else None
        savp = sum(x["_w"] for x in xs) if cheap and have_w else None
        cp = sum(x["pct_points"] or 0 for x in xs) if have_w else None
        types = collections.Counter(x["type"] or "unknown" for x in xs)
        models = sorted({x["model"] for x in xs})
        tlist = ", ".join(f"{t} ({n} runs)" for t, n in types.most_common(6))
        prompt = (f"In the project at {where(slug)}, Claude Code usage logs for {span} show {len(xs)} subagent runs that set no model and inherited "
                  f"the main session's {' / '.join(models)}. They used {money(cp, c, S.get('_real'))}, {c / proj_cost[slug]:.0%} of the project's use. "
                  + (f"Run on {cheap}, the same work would have used {money(savp, sav, S.get('_real'))} less, if the token counts stayed the same. " if cheap else "")
                  + f"The agent types involved were: {tlist}.\n\n"
                  "Find where this project starts subagents: agent definitions in .claude/agents/*.md, skills and slash commands under .claude/, and instructions "
                  "in CLAUDE.md that tell the main session to delegate. For each agent type above, decide whether its work needs the main session's model. "
                  "Give routine work (search, reading files, summaries, simple edits, reviews against a checklist) an explicit model (\"model: sonnet\" in the "
                  "agent's front matter, or the model parameter where the agent is started), and leave a one-line comment where you keep the stronger model on purpose. "
                  + TAIL.replace("every file you changed.", "every file you changed and the model each agent now uses."))
        add("inherited_agents", slug, c, runs=len(xs), models=models, cost_usd=round(c, 2), pct_points=r2(cp),
            project_share=round(c / proj_cost[slug], 4), saving_usd=r2(sav), saving_pct_points=r2(savp), cheap_model=cheap,
            types=[{"type": t, "runs": n} for t, n in types.most_common(6)], prompt=prompt)

    # long context in the main sessions
    L = S["long_context_tokens"]
    mains = collections.defaultdict(list)
    for r in cur:
        if not r["sub"]:
            mains[r["proj"]].append(r)
    for slug, rs in mains.items():
        mc = sum(r["cost"] for r in rs)
        lc = [r for r in rs if ctx_of(r) >= L]
        lcost = sum(r["cost"] for r in lc)
        if slug not in big or not mc or lcost / mc < S["long_context_share"]:
            continue
        ss = sorted([s for s in by_sess if s["slug"] == slug and s["median_context"] > L], key=lambda s: -s["cost_usd"])[:5]
        md = int(med([ctx_of(r) for r in rs]))
        mx = max(ctx_of(r) for r in rs)
        lp = sum(r["cost"] * wfun(r) for r in lc) if have_w else None
        slist = "; ".join(f"\"{s['title'] or s['session_id']}\" (median context {s['median_context']:,} tokens, {s['responses']} responses)" for s in ss) or "none in particular"
        prompt = (f"In the project at {where(slug)}, Claude Code usage logs for {span} show that {lcost / mc:.0%} of the main sessions' use "
                  f"({money(lp, lcost, S.get('_real'))}) came from responses whose context was above {L:,} tokens. The median context of a main-session response was "
                  f"{md:,} tokens and the largest {mx:,}. Every response re-reads the whole context, so a long session makes each turn more expensive. "
                  f"The sessions that spent the most time above {L:,} tokens were: {slist}.\n\n"
                  "Review how work in this project is organised and propose concrete changes that keep the main session's context smaller: starting a fresh "
                  "session (/clear) between unrelated tasks, compacting (/compact) at natural break points, moving long reference material out of CLAUDE.md into "
                  "files that are read only when needed, and delegating large reads and searches to subagents that return a short summary. Apply the changes "
                  "that live in this project (CLAUDE.md, .claude/ settings, skills, agent definitions) and list the habits I should change myself. " + TAIL)
        add("long_context", slug, lcost, long_share=round(lcost / mc, 4), cost_usd=round(lcost, 2), pct_points=r2(lp), median_context=md,
            max_context=mx, sessions=[{"title": s["title"], "session_id": s["session_id"], "median_context": s["median_context"]} for s in ss],
            prompt=prompt)

    # cache rebuilds after pauses
    for slug, x in rb.items():
        n, c, cpts, sn, sc = x
        if slug not in big or c < S["cache_rebuild_min_usd"] or not proj_cost[slug] or c / proj_cost[slug] < S["cache_rebuild_share"]:
            continue
        prompt = (f"In the project at {where(slug)}, Claude Code usage logs for {span} show {n} prompt-cache rebuilds: after a pause of more than "
                  f"{REBUILD_GAP_MIN} minutes between two model calls of the same session or subagent, most of the context had to be written to the cache "
                  f"again. Those writes used {money(cpts if have_w else None, c, S.get('_real'))}, {c / proj_cost[slug]:.0%} of the project's use; {sn} of them "
                  f"(${sc:,.0f}) were in subagents. The session logs are in {logs(slug)}.\n\n"
                  "Find what makes sessions and subagents in this project sit idle for more than five minutes between model calls: usually a long shell "
                  "command, test suite, build or server run in the foreground, or an agent that waits for another one. Propose and apply changes that live in "
                  "this project: run long commands in the background and check on them, split slow test suites, give long waits a timeout, and avoid keeping a "
                  "large context alive across a long wait (finish the step, then start a fresh subagent). " + TAIL)
        add("cache_rebuilds", slug, c, count=n, cost_usd=round(c, 2), pct_points=round(cpts, 2) if have_w else None,
            project_share=round(c / proj_cost[slug], 4), sub_count=sn, sub_cost_usd=round(sc, 2), prompt=prompt)

    # tool errors
    for slug, x in tool_rows.items():
        calls, errs = x[0], x[1]
        if slug not in big or calls < S["tool_error_min_calls"] or errs / calls < S["tool_error_rate"]:
            continue
        top = conn.execute("SELECT name, count(*) n FROM tool_calls WHERE project=? AND is_error=1 AND ts>=? AND ts<? GROUP BY name ORDER BY n DESC LIMIT 5",
                           (slug, utc(datetime.strptime(E["from"], FMT)), utc(datetime.strptime(E["to"], FMT)))).fetchall()
        tl = ", ".join(f"{n_ or '?'} ({k} errors)" for n_, k in top)
        prompt = (f"In the project at {where(slug)}, Claude Code usage logs for {span} show {calls:,} tool calls, of which {errs:,} ({errs / calls:.1%}) "
                  f"returned an error. The tools with the most errors were: {tl}. Each failed call costs a full model turn over the whole context.\n\n"
                  f"The session logs are in {logs(slug)}; the failed calls are the tool_result blocks with \"is_error\": true, and the tool_use block with the "
                  "same id shows what was attempted. Read a sample of them, group them by cause (wrong paths, commands that do not exist on this system, "
                  "permission denials, edits whose old text did not match, timeouts, and so on) and fix the causes that live in this project: instructions in "
                  "CLAUDE.md, scripts, skills, and permission settings in .claude/settings.json. "
                  + TAIL.replace("Finish with a list of every file you changed.", "Finish with the causes you found, about how many calls each explains, and every file you changed."))
        add("tool_errors", slug, errs / calls * proj_cost.get(slug, 0), calls=calls, errors=errs, error_rate=round(errs / calls, 4),
            tools=[{"name": n_, "errors": k} for n_, k in top], prompt=prompt)

    rank = {"old_model": 0, "inherited_agents": 1, "long_context": 2, "cache_rebuilds": 3, "tool_errors": 4}
    out.sort(key=lambda p: (-p["size_usd"], rank[p["kind"]]))
    return out


def problems_public(probs):
    """Problems without project names, paths or prompts (system view): merged per kind."""
    acc = collections.OrderedDict()
    for p in probs:
        a = acc.setdefault(p["kind"], {"kind": p["kind"], "projects": 0, "size_usd": 0.0})
        a["projects"] += 1
        a["size_usd"] = round(a["size_usd"] + p["size_usd"], 2)
        for k in ("saving_usd", "saving_pct_points", "cost_usd", "pct_points", "count", "runs", "errors", "calls"):
            if p.get(k) is not None:
                a[k] = round((a.get(k) or 0) + p[k], 2)
        if p["kind"] == "old_model":
            a.setdefault("models", [])
            if p["model"] not in a["models"]:
                a["models"].append(p["model"])
    return list(acc.values())


CSV_HEADER = ["project", "session_id", "session_title", "agent_type", "description", "requested_model", "model", "background", "start", "end",
              "span_minutes", "active_minutes", "responses", "api_value_usd", "pct_points", "context_start", "context_peak", "parent_context"]


def csv_rows(runs):
    return [[x["project"], x["session_id"], x["title"] or "", x["type"] or "", x["description"] or "", x["requested_model"] or "", x["model"],
             "yes" if x["background"] else "no", x["start"], x["end"], x["span_min"], x["active_min"], x["responses"], f'{x["_cost"]:.4f}',
             x["pct_points"] if x["pct_points"] is not None else "", x["ctx_start"], x["ctx_peak"], x["parent_ctx"] if x["parent_ctx"] is not None else ""]
            for x in sorted(runs, key=lambda x: x["start"])]
