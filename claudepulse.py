"""Weekly Claude Code usage report: update the ledger, build the report for a window, send alerts.

  python claudepulse.py [--weeks-ago N | --months-ago N | --from 1405-07-01 --to 1405-07-14] [--no-alerts] [--quiet] [--test-toast]

A normal run also rewrites the monthly report of the current billing month (reports/monthly/).
"""
import argparse
import os
import sys
import time
import traceback
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pulse import usage_engine as eng  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--weeks-ago", type=int, default=0, help="render an earlier window from the ledger")
    ap.add_argument("--months-ago", type=int, default=None, help="render only the monthly report of an earlier billing month (0 = current)")
    ap.add_argument("--from", dest="from_j", help="with --to: a report of whole Jalali days, e.g. --from 1405-07-01 --to 1405-07-14 (written to reports/custom/)")
    ap.add_argument("--to", dest="to_j")
    ap.add_argument("--no-alerts", action="store_true")
    ap.add_argument("--test-toast", action="store_true", help="send one test toast and exit")
    ap.add_argument("--quiet", action="store_true", help="no console output")
    ap.add_argument("--now", help=argparse.SUPPRESS)
    ap.add_argument("--reports-dir", help=argparse.SUPPRESS)
    ap.add_argument("--ledger", help=argparse.SUPPRESS)
    ap.add_argument("--renews", metavar="DATE", help="the next renewal date on Claude's billing page (YYYY-MM-DD), when the billing month does not start on the subscription date; an empty DATE removes it")
    a = ap.parse_args(argv)
    for st in (sys.stdout, sys.stderr):
        try:
            st.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    eng._quiet[0] = a.quiet
    if a.test_toast:
        ok = eng.toast("ClaudePulse", "اعلان آزمایشی: هشدارها کار می‌کنند.")
        eng.out("test toast: " + ("sent" if ok else "FAILED"), force=True)
        return 0 if ok else 1
    if a.renews is not None:
        conn = eng.open_ledger(a.ledger or eng.LEDGER)
        try:
            eng.out(f"renewal {a.renews or 'removed'} for account " + eng.save_account_setting(conn, None, "renews", a.renews), force=True)
        finally:
            conn.close()
    t0 = time.time()
    now = datetime.strptime(a.now, "%Y-%m-%d %H:%M") if a.now else None
    if bool(a.from_j) != bool(a.to_j):
        ap.error("--from and --to go together")
    try:
        if a.from_j:
            data, folder = eng.run_custom(a.from_j, a.to_j, now, a.reports_dir, a.ledger or eng.LEDGER)
        else:
            data, folder = eng.run(a.weeks_ago, now, not a.no_alerts, a.reports_dir, a.ledger or eng.LEDGER, a.months_ago)
    except BaseException:
        tb = traceback.format_exc()
        eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} FAILED after {time.time() - t0:.1f}s\n{tb}")
        eng.out(tb, force=True)
        return 1
    dt = time.time() - t0
    if data.get("kind") in ("monthly", "period"):
        p, s = data["period"], data["subscription"]
        eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} ok {dt:.1f}s {p.get('type')}={p['start']}..{p['end']} weeks={data['equivalent_full_weeks']}")
        lines = [f"Period ({p.get('type')}): {p['start']} -> {p['end']}" + (f"  (anchor: {p['anchor']})" if p.get("anchor") else ""),
                 f"Used: {data['totals']['pct_points']} pts = {data['equivalent_full_weeks']} full weeks of {s['capacity_pct'] / 100:.2f}",
                 f"Subscription: ${s['period_cost_usd']}  API value ${s['api_value_usd']}  (x{s['value_multiple']})"]
        for wk in data["weeks"]:
            lines.append(f"  week {wk['start']}: ${wk['cost_usd']}  {wk['pct_points']} pts  ({wk['calibration']})")
        for pr in data["projects"]:
            lines.append(f"  {pr['name']}: ${pr['cost_usd']}  {pr['est_pct_points']} pts  real ${pr.get('real_cost_usd')}")
        lines.append(f"Output: {folder}")
        eng.out("\n".join(lines))
        return 0
    w, o, e, t = data["window"], data["official"], data["estimate"], data["technical"]
    eng.log_line(f"{datetime.now():%Y-%m-%d %H:%M:%S} ok {dt:.1f}s window={w['start']}..{w['end']} new_responses={t['responses_added']} "
                 f"updated={t['responses_updated']} official={o['percent']} estimate={e['now_pct']} "
                 f"alerts={[x['kind'] for x in data['alerts']]}" + (f" fetch={eng.FETCH_STATUS[0]}" if eng.FETCH_STATUS[0] not in (None, 'skip') else "")
                 + (f" cloud={eng.CLOUD_STATUS[0]} +{t.get('cloud_added', 0)}" if eng.CLOUD_STATUS[0] else "")
                 + (f" unreadable={t['files_unreadable']}" if t.get("files_unreadable") else ""))
    lines = [
        f"Window: {w['start']} -> {w['end']}  ({w['source']}, {w['hours_left']} h left)",
        f"Official: {o['percent']}%  (fetched {o['fetched_at']})   Estimate now: {e['now_pct']}%",
        f"Forecast: burn {e['burn_pct_per_day_last_24h']} pts/day, at reset {e['at_reset_pct']}%, hits 100% at {e['hits_100_at']}",
        f"Total: ${data['totals']['cost_usd']}  responses {data['totals']['responses']}  calibration ${data['calibration']['usd_per_pct']}/pt",
    ]
    if w["source"] == "fallback":
        lines.insert(1, "Note: Claude Code's cache had no weekly window, so it is guessed from fallback_reset in report-settings.json; "
                        "open Claude Code or run /usage once and the next run uses the real one.")
    for p in data["projects"]:
        lines.append(f"  {p['name']}: ${p['cost_usd']}  {p['est_pct_points']} pts")
    if data["unknown_models"]:
        lines.append(f"Unknown models (cost 0): {data['unknown_models']}")
    for x in data["alerts"]:
        lines.append(f"Alert {x['kind']}: delivered={x['delivered']}")
    lines.append(f"Output: {folder}")
    if data.get("monthly_folder"):
        lines.append(f"Monthly: {data['monthly_folder']}")
    lines.append(f"Run: {dt:.1f}s  files {t['files_scanned']} scanned/{t['files_read']} read, {t['new_lines']} new lines, "
                 f"+{t['responses_added']} / ~{t['responses_updated']} responses"
                 + (f", {t['files_unreadable']} log files could not be read" if t.get("files_unreadable") else ""))
    eng.out("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
