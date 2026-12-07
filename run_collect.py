#!/usr/bin/env python3
"""Daily collector runner. Idempotent: skips sources already successful today (ET) unless --force.
Append-only: every run writes new raw files + a new parquet part; never edits history."""
from __future__ import annotations
import argparse, csv, datetime as dt, fcntl, os, sys, time, traceback, uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from venv_bootstrap import ensure_venv
ensure_venv(ROOT, [sys.executable, *sys.argv]) if __name__ == "__main__" else None

import core
from collectors.registry import SOURCES

ET = ZoneInfo("America/New_York")

def done_today() -> set[str]:
    p = core.RUNS / "runs.csv"
    if not p.exists(): return set()
    today = dt.datetime.now(ET).date()
    out = set()
    for r in csv.DictReader(open(p)):
        try:
            t = dt.datetime.fromisoformat(r["collected_at_utc"]).astimezone(ET).date()
        except Exception:
            continue
        if t == today and r["status"] == "ok":
            out.add(r["source"])
    return out

def run_one(name, fn, run_id):
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    ctx = core.Ctx(name, run_id, now); t0 = time.time(); err = ""; status = "ok"; obs = None
    try:
        res = fn(ctx)
        sane = [r for r in ctx.rows if r["sanity_ok"]]
        if name != "ecb_fx" and not sane:
            status = "broken"; err = f"0 sane rows (raw rows={len(ctx.rows)}, dropped={ctx.dropped})"
        obs = core.write_obs(ctx.rows, name, now)   # keep even insane rows (flagged) for debugging/history
    except Exception as e:
        status = "error"; err = f"{type(e).__name__}: {e}"[:400]
        if ctx.rows:
            obs = core.write_obs(ctx.rows, name, now)
    rec = dict(run_id=run_id, collected_at_utc=now.isoformat(), source=name, status=status, rows=len(ctx.rows),
               rows_sane=sum(1 for r in ctx.rows if r["sanity_ok"]), dropped=ctx.dropped, elapsed_s=round(time.time() - t0, 1),
               obs_file=obs or "", raw_files=len(ctx.raw_refs), error=err)
    core.log_run(rec)
    return rec

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="re-run sources even if already ok today")
    ap.add_argument("--only", nargs="*", help="subset of source names")
    a = ap.parse_args()
    core.DATA.mkdir(parents=True, exist_ok=True)
    lock = open(core.DATA / ".collect.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("another collection is running; exit"); return 0
    skip = set() if a.force else done_today()
    todo = [(n, f, k) for n, f, k in SOURCES if (not a.only or n in a.only) and n not in skip]
    if not todo:
        print("all sources already ok today; nothing to do"); return 0
    run_id = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:6]
    results = []
    fx = [t for t in todo if t[0] == "ecb_fx"]
    if fx: results.append(run_one(*fx[0][:2], run_id))
    par = [t for t in todo if t[2] != "headless" and t[0] != "ecb_fx"]
    hl = [t for t in todo if t[2] == "headless"]
    with ThreadPoolExecutor(8) as ex:
        futs = {ex.submit(run_one, n, f, run_id): n for n, f, k in par}
        for fu in as_completed(futs): results.append(fu.result())
    for n, f, k in hl:  # playwright sync API: sequential in main thread
        results.append(run_one(n, f, run_id))
    try:
        import browser; browser.close()
    except Exception:
        pass
    for r in sorted(results, key=lambda r: r["source"]):
        print(f"{r['status']:7} {r['source']:22} rows={r['rows']:5} sane={r['rows_sane']:5} {r['elapsed_s']:6}s {r['error'][:90]}")
    bad = [r for r in results if r["status"] != "ok"]
    print(f"run {run_id}: ok={len(results)-len(bad)} bad={len(bad)}")
    return 0

if __name__ == "__main__":
    sys.exit(main())
