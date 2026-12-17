#!/usr/bin/env python3
"""Re-parse stored raw files with the current core.PARSER_VERSION (append-only).
For each (source, day, run-timestamp group) of raw files it replays the archived responses through the
collector's parse code (no network, no new raw files) and writes a NEW obs parquet part with the original
collected_at. Old rows are never touched; report.py keeps the max parser_version per raw file.
Usage: reparse.py --since 2026-10-10 --sources aws_ondemand coreweave computeprices [--dry-run]"""
from __future__ import annotations
import argparse, csv, datetime as dt, gzip, json, re, sys, urllib.parse, uuid
from pathlib import Path
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from venv_bootstrap import ensure_venv
if __name__ == "__main__": ensure_venv(ROOT, [sys.executable, *sys.argv])
import core
from collectors.registry import SOURCES

class _Resp:
    def __init__(self, path: Path, url: str):
        self.content = gzip.open(path).read(); self.text = self.content.decode("utf-8", "ignore")
        self.url, self.status_code, self.headers = url, 200, {}
        self.raw_ref = str(path.relative_to(core.DATA.parent)) if core.DATA.parent in path.parents else str(path)
    def json(self): return json.loads(self.text)

def _pick(source, url, files):
    """Choose the archived file for a URL within one run group."""
    if source == "aws_ondemand":
        reg = urllib.parse.unquote(url.split("/ec2-ondemand-without-sec-sel/")[1].split("/Linux")[0])
        for f in files:
            head = gzip.open(f).read(4000).decode("utf-8", "ignore")
            if f'"{reg}"' in head: return f
        return None
    if source == "aws_spot":   # legacy runs archived spot.js + spot-advisor json; Vantage runs archive one filtered json
        js = [f for f in files if f.name.endswith(".js.gz")]
        if "spot.js" in url and js: return js[0]
        js_json = [f for f in files if f.name.endswith(".json.gz")]
        return js_json[0] if "vantage" in url and js_json and not js else None
    if source == "nebius_spot":   # current-price list vs 24h list-series (only the series has "points")
        want = "list-series" in url
        for f in files:
            if ('"points"' in gzip.open(f).read().decode("utf-8", "ignore")) == want: return f
        return None
    if source == "silicondata":   # one page per GPU slug in each run group: match on the page title
        slug = url.rstrip("/").rsplit("/", 1)[1].upper()
        for f in files:
            head = gzip.open(f).read(300000).decode("utf-8", "ignore")
            if re.search(rf"<title>{re.escape(slug)} Rental Price Index", head): return f
        return None
    return files[0] if len(files) == 1 else None

class ReplayCtx(core.Ctx):
    def __init__(self, source, run_id, collected_at, files):
        super().__init__(source, run_id, collected_at); self.files = files
    def _archive(self, *a, **k): raise RuntimeError("replay must not archive")
    def get(self, url, method="GET", ext=None, source=None, **kw):
        if "eurofxref" in url: raise RuntimeError("fx not replayed")
        f = _pick(self.source, url, self.files)
        if f is None: raise RuntimeError(f"no archived response for {url}")
        r = _Resp(f, url); self.raw_refs.append(r.raw_ref); return r
    def render(self, url, **kw):
        txt = [f for f in self.files if ".txt." in f.name]
        if not txt: raise RuntimeError("no archived render")
        r = _Resp(txt[0], url); self.raw_refs.append(r.raw_ref); return r.text, r.raw_ref

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", required=True); ap.add_argument("--sources", nargs="+", required=True)
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    fns = {n: f for n, f, k in SOURCES}
    since = dt.date.fromisoformat(a.since)
    run_id = f"reparse_v{core.PARSER_VERSION}_" + dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:4]
    log = []
    for src in a.sources:
        for dd in sorted((core.RAW / src).glob("20*")):
            day = dt.date.fromisoformat(dd.name)
            if day < since: continue
            groups = {}
            for f in sorted(dd.glob("*.gz")):
                if ".http" in f.name: continue   # archived HTTP error bodies (>=400) are not data
                groups.setdefault(f.name.split("_")[0], []).append(f)
            for hms, files in groups.items():
                ca = dt.datetime.strptime(f"{dd.name} {hms}", "%Y-%m-%d %H%M%SZ").replace(tzinfo=dt.timezone.utc)
                ctx = ReplayCtx(src, run_id, ca, files); err = ""
                try: fns[src](ctx)
                except Exception as e: err = f"{type(e).__name__}: {e}"[:200]
                sane = sum(r["sanity_ok"] for r in ctx.rows)
                b3 = sum(1 for r in ctx.rows if r["gpu_model"] in ("B300", "GB300") and r["sanity_ok"])
                out = None if a.dry_run or not ctx.rows else core.write_obs(ctx.rows, src, ca)
                log.append(dict(run_id=run_id, source=src, day=dd.name, group=hms, files=len(files), rows=len(ctx.rows), sane=sane,
                                b300_gb300_sane=b3, obs_file=out or "", error=err))
                print(f"{src:14} {dd.name} {hms} files={len(files):2} rows={len(ctx.rows):4} sane={sane:4} B300/GB300={b3:3} {err}")
    if not a.dry_run and log:
        p = core.RUNS / "reparse_log.csv"; new = not p.exists()
        with open(p, "a", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(log[0])); new and w.writeheader(); w.writerows(log)

if __name__ == "__main__":
    main()
