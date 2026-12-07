#!/usr/bin/env python3
"""Freshness + repair queue (no LLM). Prints a compact status and writes data/runs/repair/<ts>.json (append-only).
Exit code 0 = all fresh/ok, 1 = something broken or stale."""
import csv, json, sys, datetime as dt
from pathlib import Path
from zoneinfo import ZoneInfo
ROOT = Path(__file__).resolve().parent; sys.path.insert(0, str(ROOT))
import core
from collectors.registry import SOURCES, PENDING
ET = ZoneInfo("America/New_York"); now = dt.datetime.now(ET)
runs = list(csv.DictReader(open(core.RUNS / "runs.csv"))) if (core.RUNS / "runs.csv").exists() else []
last, lastok = {}, {}
for r in runs:
    t = dt.datetime.fromisoformat(r["collected_at_utc"]).astimezone(ET); r["t"] = t
    if r["source"] not in last or t >= last[r["source"]]["t"]: last[r["source"]] = r
    if r["status"] == "ok" and (r["source"] not in lastok or t > lastok[r["source"]]): lastok[r["source"]] = t
queue = []
for name, _, kind in SOURCES:
    L = last.get(name); lo = lastok.get(name)
    age_h = (now - lo).total_seconds() / 3600 if lo else None
    state = "never_run" if not L else ("ok" if L["status"] == "ok" else L["status"])
    stale = age_h is None or age_h > 72
    if state != "ok" or stale:
        rawdir = core.RAW / name
        samples = sorted(rawdir.rglob("*.gz"))[-2:] if rawdir.exists() else []
        queue.append(dict(source=name, kind=kind, state=state, last_ok=lo.isoformat() if lo else None, age_hours=round(age_h, 1) if age_h else None,
                          error=(L or {}).get("error"), rows=(L or {}).get("rows"), latest_raw=[str(s) for s in samples],
                          collector_file="collectors/html.py (CONFIGS/custom)" if kind in ("html", "headless") else ("collectors/html.py" if kind == "index_html" else "collectors/api.py")))
newest = max(lastok.values()) if lastok else None
print(f"status {now:%Y-%m-%d %H:%M} ET | sources={len(SOURCES)} ok_fresh={len(SOURCES)-len(queue)} needs_attention={len(queue)} | newest_ok={newest:%Y-%m-%d %H:%M} ET" if newest else "status: no runs yet")
for q in queue: print(f"  REPAIR {q['source']:20} state={q['state']:8} last_ok={q['last_ok']} err={str(q['error'])[:100]}")
print(f"pending (not collected by design): {', '.join(PENDING)}")
if queue:
    d = core.RUNS / "repair"; d.mkdir(parents=True, exist_ok=True)
    p = d / f"{dt.datetime.now(dt.timezone.utc):%Y%m%dT%H%M%SZ}.json"; p.write_text(json.dumps(queue, indent=1)); print(f"repair queue -> {p}")
sys.exit(1 if queue else 0)
