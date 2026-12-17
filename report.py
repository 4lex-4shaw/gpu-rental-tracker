#!/usr/bin/env python3
"""Deterministic weekly report (no LLM). Reads append-only obs parquet; writes reports/<ISO week>.md + PNG chart.
Usage: report.py [--week 2026-W41]   (default: ISO week of latest data, ET)"""
from __future__ import annotations
import argparse, csv, datetime as dt, glob, os, re, sys
from pathlib import Path
from zoneinfo import ZoneInfo
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
from venv_bootstrap import ensure_venv
if __name__ == "__main__": ensure_venv(ROOT, [sys.executable, *sys.argv])
import pandas as pd
import core

ET = ZoneInfo("America/New_York")
HEAD = ["GB300", "GB200", "B300", "B200", "H200", "H100_SXM", "H100_PCIe", "A100_80G_SXM", "L40S", "RTX_PRO_6000_BW", "RTX_5090", "RTX_4090"]
LIST_TYPES = ["on_demand"]
CHART_GPUS = ["H100_SXM", "H200", "B200", "B300", "GB300"]
SEG_ORDER = ["hyperscaler", "neocloud", "marketplace", "aggregator_listing", "serverless"]

def load():
    files = glob.glob(str(core.OBS / "date=*" / "*.parquet"))
    if not files: sys.exit("no observations yet")
    df = pd.concat([pd.read_parquet(f) for f in files], ignore_index=True)
    df["ts"] = pd.to_datetime(df["collected_at_utc"], utc=True).dt.tz_convert(ET)
    df["date"] = df["ts"].dt.date
    iso = df["ts"].dt.isocalendar(); df["week"] = iso["year"].astype(str) + "-W" + iso["week"].astype(str).str.zfill(2)
    # latest parser version per raw file wins (re-parses append new rows; old kept)
    df["pv"] = pd.to_numeric(df["parser_version"], errors="coerce").fillna(1)
    mx = df.groupby("raw_file_ref")["pv"].transform("max"); df = df[df["pv"] == mx]
    for c in ["tier", "as_of", "stock_status", "extra", "region_raw", "sku_raw"]:
        if c in df: df[c] = df[c].astype(object).where(df[c].notna(), "")
    df.loc[df["extra"] == "", "extra"] = None
    # avoid double votes: Shadeform resells clouds we already scrape directly
    direct = {"lambdalabs", "nebius", "verda", "hyperstack", "digitalocean", "denvr", "voltagepark", "crusoe", "latitude", "paperspace", "vultr"}
    dup = df["provider"].str.startswith("Shadeform:") & df["provider"].str.split(":").str[1].isin(direct)
    df = df[~dup]
    # aws_spot: from 2026-12-17 the source reads the live Vantage feed; rows from the frozen legacy spot.js feed
    # (raw *.js.gz, last modified 2024-05-13) are ignored on any day that also has Vantage-feed rows.
    aws = df["source"] == "aws_spot"
    legacy = aws & df["raw_file_ref"].astype(str).str.contains(r"\.js\.gz$", regex=True)
    live_days = set(df.loc[aws & df["url"].astype(str).str.contains("instances.vantage.sh"), "date"])
    df = df[~(legacy & df["date"].isin(live_days))]
    return df[df["sanity_ok"]]

def latest_snapshot(d):
    """last observation per (source, sku, region, price_type, tier, gpu) within the window"""
    k = ["source", "provider", "sku_raw", "region_raw", "price_type", "tier", "gpu_model", "as_of"]
    return d.sort_values("ts").groupby(k, dropna=False).tail(1)

SPOT_TYPES = ["spot", "preemptible"]   # true provider spot/preemptible list prices
BID_TYPES = ["interruptible_bid"]       # Vast.ai interruptible min-bid (a floor to bid against, not a clearing price)

def spot_clean(snap):
    """True spot/preemptible rows only, minus known non-spot artifacts:
    - Azure 'Spot' meters priced exactly at on-demand for the same SKU+region (tagged spot_eq_ondemand from v3; computed here for older days)
    - Nebius pricing-page 'from $0.79/$0.99' floors (v3 stores them as spot_floor; pre-v3 rows had sku 'from $')
    - Shadeform spot listings with 0 available regions (stale offers)"""
    s = snap[snap.price_type.isin(SPOT_TYPES)]
    if not len(s): return s
    s = s[s.tier.astype(str) != "spot_eq_ondemand"]
    od = snap[(snap.provider == "Azure") & (snap.price_type == "on_demand")][["sku_raw", "region_raw", "usd_per_gpu_hr"]].drop_duplicates(["sku_raw", "region_raw"])
    if len(od):
        m = s.merge(od, on=["sku_raw", "region_raw"], how="left", suffixes=("", "_od"))
        eq = ((m["provider"] == "Azure") & ((m["usd_per_gpu_hr"] - m["usd_per_gpu_hr_od"]).abs() < 1e-6)).to_numpy()
        s = s[~eq]
    s = s[~((s.source == "nebius") & s.sku_raw.astype(str).str.contains("from \\$", regex=True))]
    s = s[~(s.provider.astype(str).str.startswith("Shadeform:") & (pd.to_numeric(s.available_qty, errors="coerce") == 0))]
    return s

def source_medians(snap, ptypes, segs=None):
    s = snap[snap.price_type.isin(ptypes)]
    if segs: s = s[s.segment.isin(segs)]
    # one vote per provider: provider median first, then median across providers
    pm = s.groupby(["gpu_model", "segment", "provider"])["usd_per_gpu_hr"].median().reset_index()
    return pm

def fmt(x, d=2):
    return "–" if x is None or pd.isna(x) else f"${x:,.{d}f}"

def pct(a, b):
    if a is None or b is None or pd.isna(a) or pd.isna(b) or b == 0: return "–"
    return f"{(a/b-1)*100:+.1f}%"

def versioned(d: Path, stem: str):
    """Return (md_path, png_path) that don't exist yet: stem.md / stem_vN.md (never overwrite)."""
    d.mkdir(parents=True, exist_ok=True)
    tag, i = stem, 0
    while (d / f"{tag}.md").exists() or (d / f"{tag}_gpu_prices.png").exists():
        i += 1; tag = f"{stem}_v{i}"
    return d / f"{tag}.md", d / f"{tag}_gpu_prices.png"

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--week", help="weekly report for ISO week YYYY-Www (default mode; latest week if omitted)")
    ap.add_argument("--day", nargs="?", const="latest", help="daily report for YYYY-MM-DD (default: latest collected day)")
    a = ap.parse_args()
    if a.day:
        return main_daily(a.day)
    df = load()
    week = a.week or sorted(df.week.unique())[-1]
    weeks = sorted(df.week.unique())
    prev = weeks[weeks.index(week) - 1] if week in weeks and weeks.index(week) > 0 else None
    cur = latest_snapshot(df[df.week == week]); prv = latest_snapshot(df[df.week == prev]) if prev else cur.iloc[0:0]
    out = []
    days = sorted(df[df.week == week].date.unique())
    out.append(f"# NVIDIA GPU rental price report — {week}")
    out.append(f"Generated {dt.datetime.now(ET):%Y-%m-%d %H:%M} ET from {len(days)} collection day(s) ({days[0]} → {days[-1]}). "
               f"Prior week: {prev or 'n/a (first week of history)'}. All prices USD per GPU-hour; per-source medians first, then median across sources (one vote per provider). Deterministic; no LLM.\n")

    # 1. headline
    pm = source_medians(cur, ["on_demand", "serverless_per_sec"]); pmp = source_medians(prv, ["on_demand", "serverless_per_sec"])
    def segmed(p, g, segs):
        x = p[(p.gpu_model == g) & (p.segment.isin(segs))]["usd_per_gpu_hr"]
        return (x.median() if len(x) else None), len(x)
    idx = cur[cur.segment == "index"]
    spot = source_medians(spot_clean(cur), SPOT_TYPES); bid = source_medians(cur, BID_TYPES)
    out.append("## 1. Headline: on-demand medians by segment\n")
    out.append("| GPU | All list (n src) | WoW | Hyperscaler | Neocloud | Marketplace | Serverless | Spot med (n) | Bid | Ornn | SemiAnalysis | Silicon Data | getdeploying med |")
    out.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    headline = {}
    for g in HEAD:
        allm, n = segmed(pm, g, ["hyperscaler", "neocloud", "marketplace", "aggregator_listing"])
        allp, _ = segmed(pmp, g, ["hyperscaler", "neocloud", "marketplace", "aggregator_listing"])
        hs, _ = segmed(pm, g, ["hyperscaler"]); nc, _ = segmed(pm, g, ["neocloud"]); mk, _ = segmed(pm, g, ["marketplace", "aggregator_listing"]); sv, _ = segmed(pm, g, ["serverless"])
        sp = spot[spot.gpu_model == g]["usd_per_gpu_hr"].median() if len(spot[spot.gpu_model == g]) else None
        spn = int((spot.gpu_model == g).sum()); bd = bid[bid.gpu_model == g]["usd_per_gpu_hr"].median() if len(bid[bid.gpu_model == g]) else None
        def ix(prov, tier=None):
            x = idx[(idx.gpu_model == g) & (idx.provider == prov)]
            if tier is not None: x = x[x.tier == tier]
            x = x[x.price_type.isin(["index_settle", "index_composite", "median_aggregate"])]
            return x.sort_values("ts")["usd_per_gpu_hr"].iloc[-1] if len(x) else None
        orn = ix("Ornn OCPI", ""); sa = ix("SemiAnalysis"); sd = ix("Silicon Data", "neocloud"); gd = ix("getdeploying")
        headline[g] = allm
        out.append(f"| {g} | {fmt(allm)} ({n}) | {pct(allm, allp)} | {fmt(hs)} | {fmt(nc)} | {fmt(mk)} | {fmt(sv)} | {fmt(sp)} ({spn}){'†' if 0 < spn < 3 else ''} | {fmt(bd)} | {fmt(orn)} | {fmt(sa)} | {fmt(sd)} | {fmt(gd)} |")
    out.append("\n*Spot = true provider spot/preemptible list prices (one vote per provider; Azure spot==on-demand meters, Nebius 'from' floors and unavailable Shadeform spot excluded); † = fewer than 3 providers. Bid = Vast.ai interruptible min-bid median.*")
    out.append("\n*Ornn = transaction-settled OCPI; SemiAnalysis value carries its own as-of month (see §4); getdeploying = its own weekly cross-provider median.*\n")

    # 2. spreads
    out.append("## 2. Spreads and ratios\n")
    def r(a_, b_): return "–" if not a_ or not b_ else f"{a_/b_:.2f}×"
    h_hs, _ = segmed(pm, "H100_SXM", ["hyperscaler"]); h_nc, _ = segmed(pm, "H100_SXM", ["neocloud"])
    out.append(f"- H100 hyperscaler / neocloud on-demand: **{r(h_hs, h_nc)}** ({fmt(h_hs)} vs {fmt(h_nc)})")
    out.append(f"- B200 / H100 (all-list median): **{r(headline.get('B200'), headline.get('H100_SXM'))}**; H200 / H100: **{r(headline.get('H200'), headline.get('H100_SXM'))}**; B300 / B200: **{r(headline.get('B300'), headline.get('B200'))}**")
    for g in ["H100_SXM", "H200", "B200", "B300", "GB300"]:
        od = headline.get(g); sp = spot[spot.gpu_model == g]["usd_per_gpu_hr"].median() if len(spot[spot.gpu_model == g]) else None
        if od and sp: out.append(f"- {g} spot discount vs on-demand: **{(1-sp/od)*100:.0f}%** ({fmt(sp)} vs {fmt(od)})")
    rv = cur[cur.price_type.str.startswith("reserved")]
    if len(rv):
        t = rv[rv.gpu_model.isin(["H100_SXM", "H200", "B200", "B300", "GB300"])].groupby(["gpu_model", "price_type"])["usd_per_gpu_hr"].median().unstack()
        out.append("\nReserved/term pricing medians (where published):\n")
        out.append(t.map(lambda v: fmt(v)).to_markdown() if hasattr(t, "map") else t.to_markdown())
    cb = cur[cur.price_type == "capacity_block"].groupby("gpu_model")["usd_per_gpu_hr"].median()
    if len(cb): out.append("\nAWS Capacity Blocks (median across regions): " + ", ".join(f"{k} {fmt(v)}" for k, v in cb.items()))
    out.append("")

    # 3. availability
    out.append("## 3. Availability / tightness\n")
    ak = cur[(cur.source == "akash") & (cur.tier == "akash_med")]
    if len(ak):
        import json
        tot = av = 0
        for e in ak["extra"].dropna():
            j = json.loads(e); tot += j.get("total") or 0; av += j.get("available") or 0
        out.append(f"- Akash NVIDIA GPUs available/total: {av}/{tot} ({(av/tot*100 if tot else 0):.0f}% free)")
    vs = cur[(cur.source == "vast") & (cur.price_type == "on_demand")].groupby("gpu_model").size()
    if len(vs): out.append("- Vast.ai rentable offers: " + ", ".join(f"{k} {v}" for k, v in vs.sort_values(ascending=False).head(10).items()))
    rp = cur[(cur.source == "runpod") & (cur.tier == "secure")][["gpu_model", "stock_status"]].dropna().drop_duplicates("gpu_model")
    if len(rp): out.append("- RunPod stock status: " + ", ".join(f"{a}={b}" for a, b in rp.values if a in HEAD and b))
    sf = cur[cur.source == "shadeform"]
    if len(sf):
        x = sf.groupby("gpu_model").agg(listings=("sku_raw", "size"), avail=("available_qty", lambda s: int((s > 0).sum())))
        x = x.loc[[g for g in HEAD if g in x.index]]
        out.append("- Shadeform listings with ≥1 available region: " + ", ".join(f"{g} {r_.avail}/{r_.listings}" for g, r_ in x.iterrows()))
    out.append("")

    # 4. indices
    out.append("## 4. Index readings (latest in week)\n")
    out.append("| Index | GPU | Value | As of | Type |\n|---|---|---|---|---|")
    ii = idx[(idx.tier != "history") & ~idx.tier.astype(str).str.startswith("region_")]
    ii = ii.assign(_a=pd.to_datetime(ii["as_of"], errors="coerce")).sort_values(["ts", "_a"]).groupby(["provider", "gpu_model", "tier", "price_type"]).tail(1)
    for _, x in ii.sort_values(["provider", "gpu_model"]).iterrows():
        out.append(f"| {x.provider} {('('+x.tier+')') if x.tier else ''} | {x.gpu_model} | {fmt(x.usd_per_gpu_hr)} | {x.as_of or ''} | {x.price_type} |")
    out.append("")

    # 5. change log
    out.append("## 5. List-price changes vs prior week\n")
    if prev:
        k = ["source", "sku_raw", "region_raw", "price_type", "tier", "gpu_model"]
        m = cur[k + ["usd_per_gpu_hr"]].merge(prv[k + ["usd_per_gpu_hr"]], on=k, how="outer", suffixes=("", "_prev"), indicator=True)
        ch = m[(m._merge == "both") & ((m.usd_per_gpu_hr - m.usd_per_gpu_hr_prev).abs() > 0.005) & (~m.source.isin(["vast"]))]
        ch = ch.assign(d=(ch.usd_per_gpu_hr / ch.usd_per_gpu_hr_prev - 1)).sort_values("d")
        if len(ch):
            out.append("| Source | GPU | Type | SKU | Prev | Now | Δ |\n|---|---|---|---|---|---|---|")
            for _, x in ch.head(40).iterrows():
                out.append(f"| {x.source} | {x.gpu_model} | {x.price_type} | {str(x.sku_raw)[:40]} | {fmt(x.usd_per_gpu_hr_prev)} | {fmt(x.usd_per_gpu_hr)} | {x.d*100:+.1f}% |")
        else:
            out.append("No list-price changes detected.")
        new = m[(m._merge == "left_only") & (~m.source.isin(["vast"]))]; gone = m[(m._merge == "right_only") & (~m.source.isin(["vast"]))]
        out.append(f"\nNew SKUs/price points: {len(new)}; delisted: {len(gone)}." + (" New high-end: " + ", ".join(sorted(set(new[new.gpu_model.isin(['GB300','GB200','B300','B200'])].source + ':' + new[new.gpu_model.isin(['GB300','GB200','B300','B200'])].gpu_model))) if len(new) else ""))
    else:
        out.append("First week of history: no prior week to compare. (Change log activates next week.)")
    out.append("")

    # 6. anomalies
    out.append("## 6. Rule-based anomaly flags\n")
    flags = []
    for g in HEAD:
        a1 = headline.get(g); b1, _ = segmed(pmp, g, ["hyperscaler", "neocloud", "marketplace", "aggregator_listing"])
        if a1 and b1 and abs(a1 / b1 - 1) > 0.10: flags.append(f"- {g}: all-list median moved {pct(a1, b1)} WoW")
    hp = pm[pm.gpu_model == "H100_SXM"]; cons = headline.get("H100_SXM")
    if cons:
        for _, x in hp.iterrows():
            if abs(x.usd_per_gpu_hr / cons - 1) > 0.75 and x.segment != "hyperscaler":
                flags.append(f"- H100 outlier: {x.provider} ({x.segment}) {fmt(x.usd_per_gpu_hr)} vs consensus {fmt(cons)}")
    out.append("\n".join(flags) if flags else "None.")
    out.append("")

    # 7. per-source detail
    out.append("## 7. Per-source on-demand detail (H100 SXM / H200 / B200 / B300 / GB300)\n")
    t = pm[pm.gpu_model.isin(CHART_GPUS)].pivot_table(index=["segment", "provider"], columns="gpu_model", values="usd_per_gpu_hr")
    t = t.reindex(columns=[c for c in CHART_GPUS if c in t.columns])
    out.append(t.map(lambda v: fmt(v)).to_markdown())
    out.append("")

    # 8. data health
    out.append("## 8. Data health\n")
    rp_ = core.RUNS / "runs.csv"
    if rp_.exists():
        runs = pd.read_csv(rp_); runs["ts"] = pd.to_datetime(runs.collected_at_utc, utc=True).dt.tz_convert(ET)
        last = runs.sort_values("ts").groupby("source").tail(1)
        lastok = runs[runs.status == "ok"].groupby("source")["ts"].max()
        now = pd.Timestamp.now(tz=ET)
        bad = last[last.status != "ok"]
        stale = [s for s, t_ in lastok.items() if (now - t_).days >= 3]
        out.append(f"Sources run: {last.source.nunique()} · ok on last run: {(last.status=='ok').sum()} · broken/error: {len(bad)} · stale ≥3d: {len(stale)}\n")
        if len(bad):
            out.append("| Source | Status | Last ok | Error |\n|---|---|---|---|")
            for _, x in bad.iterrows():
                lo = lastok.get(x.source); out.append(f"| {x.source} | {x.status} | {lo:%Y-%m-%d} |" if lo is not None else f"| {x.source} | {x.status} | never |" )
                out[-1] += f" {str(x.error)[:100]} |"
        if stale: out.append("\nStale (≥3 days without ok): " + ", ".join(stale))
    from collectors.registry import PENDING
    out.append("\nPending (need key/login, quote-only, or blocked): " + "; ".join(f"`{k}`" for k in PENDING))
    out.append(f"\nRows this week: {len(df[df.week == week]):,} sane observations from {df[df.week == week].source.nunique()} sources.")

    # chart
    rp, chart = versioned(Path(os.environ.get("NVDA_REPORTS", str(ROOT / "reports"))), week)
    try:
        import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
        fig, axes = plt.subplots(1, 2, figsize=(14, 5.5))
        od = df[df.price_type.isin(["on_demand"]) & df.segment.isin(["hyperscaler", "neocloud", "marketplace", "aggregator_listing"])]
        od = od[od.gpu_model.isin(CHART_GPUS)]
        dm = od.groupby(["date", "gpu_model", "provider"])["usd_per_gpu_hr"].median().reset_index().groupby(["date", "gpu_model"])["usd_per_gpu_hr"].median().unstack()
        for c in dm.columns: axes[0].plot(dm.index, dm[c], marker="o", label=f"{c} list median")
        oi = df[(df.provider == "Ornn OCPI") & df.gpu_model.isin(["H100_SXM", "H200", "B200"])].copy()
        if len(oi):
            yr = oi["ts"].dt.year
            oi["d"] = pd.to_datetime(oi["as_of"].astype(str).str.replace(r",? \d{4}$", "", regex=True) + " " + yr.astype(str), format="%b %d %Y", errors="coerce")
            oi.loc[oi.d.isna(), "d"] = pd.to_datetime(oi.loc[oi.d.isna(), "as_of"], errors="coerce")
            for g, x in oi.dropna(subset=["d"]).groupby("gpu_model"):
                x = x.sort_values("d").drop_duplicates("d", keep="last"); axes[0].plot(x.d, x.usd_per_gpu_hr, ls="--", alpha=.7, label=f"{g} Ornn OCPI")
        axes[0].set_title("Daily medians (solid) and Ornn settled index (dashed)"); axes[0].set_ylabel("USD / GPU-hr"); axes[0].legend(fontsize=7); axes[0].grid(alpha=.3)
        axes[0].tick_params(axis="x", rotation=30)
        bx = latest_snapshot(od[od.week == week]) if "week" in od else od
        gs = [g for g in CHART_GPUS if (bx.gpu_model == g).any()]
        data = [bx[bx.gpu_model == g].groupby("provider")["usd_per_gpu_hr"].median().values for g in gs]
        axes[1].boxplot(data, tick_labels=[g.replace("_", " ") for g in gs], showmeans=True)
        for i, d in enumerate(data, 1): axes[1].scatter([i] * len(d), d, alpha=.5, s=12)
        axes[1].set_title(f"{week}: on-demand list price by provider (one point per provider)"); axes[1].grid(alpha=.3)
        fig.tight_layout(); fig.savefig(chart, dpi=120); plt.close(fig)
        out.insert(2, f"![chart]({chart.name})\n")
    except Exception as e:
        out.append(f"\n(chart failed: {e})")
    out.append("\n## 9. Commentary (LLM / analyst)\n\n_To be added._\n")
    rp.write_text("\n".join(out))
    print(rp); print(chart)

# ======================= DAILY MODE =======================
LIST_SEGS = ["hyperscaler", "neocloud", "marketplace", "aggregator_listing"]
DAILY_GPUS = ["GB300", "GB200", "B300", "B200", "H200", "H100_SXM", "H100_PCIe", "A100_80G_SXM", "L40S", "RTX_PRO_6000_BW", "RTX_5090", "RTX_4090"]

def _allmed(snap, g, segs=LIST_SEGS, ptypes=("on_demand",)):
    x = snap[(snap.gpu_model == g) & snap.segment.isin(segs) & snap.price_type.isin(ptypes)]
    if not len(x): return None, 0
    pm = x.groupby("provider")["usd_per_gpu_hr"].median()
    return pm.median(), len(pm)

def _spot(snap, g):
    """(median of provider medians, n providers) over true spot/preemptible rows; Vast bids are separate (_bid)."""
    x = spot_clean(snap); x = x[x.gpu_model == g]
    if not len(x): return None, 0
    pm = x.groupby("provider")["usd_per_gpu_hr"].median()
    return pm.median(), len(pm)

def _bid(snap, g):
    x = snap[(snap.gpu_model == g) & snap.price_type.isin(BID_TYPES)]
    return x.groupby("provider")["usd_per_gpu_hr"].median().median() if len(x) else None

def _idx(snap, prov, g, tier=""):
    x = snap[(snap.provider == prov) & (snap.gpu_model == g) & (snap.tier == tier) &
             snap.price_type.isin(["index_settle", "index_composite", "median_aggregate"])]
    if not len(x): return None, ""
    x = x.assign(_a=pd.to_datetime(x["as_of"].astype(str).str.replace(r"^([A-Z][a-z]+ \d{1,2})$", lambda m: m.group(1) + " " + str(dt.date.today().year), regex=True), errors="coerce"))
    x = x.sort_values(["_a", "ts"], na_position="first")
    a_ = x["_a"].iloc[-1]
    raw = str(x["as_of"].iloc[-1] or "")
    if re.match(r"^[A-Z][a-z]{2} \d{4}$", raw): return x["usd_per_gpu_hr"].iloc[-1], raw   # month-level as-of (SemiAnalysis)
    return x["usd_per_gpu_hr"].iloc[-1], (a_.strftime("%Y-%m-%d") if pd.notna(a_) else raw)

def main_daily(day_arg):
    df = load()
    days = sorted(df.date.unique())
    D = days[-1] if day_arg == "latest" else dt.date.fromisoformat(day_arg)
    if D not in days: sys.exit(f"no observations for {D}; collected days: {days[-5:]}")
    prior = [d for d in days if d < D]
    P = prior[-1] if prior else None
    W = max([d for d in days if d <= D - dt.timedelta(days=7)], default=None)
    snap = lambda d: latest_snapshot(df[df.date == d]) if d else df.iloc[0:0]
    cur, prv, wk = snap(D), snap(P), snap(W)
    o = [f"# GPU rental daily — {D}",
         f"USD/GPU-hr, on-demand list unless noted; provider medians then cross-provider median. vs prior day: {P or 'n/a'}; 7d base: {W or 'n/a (history <7d)'}. Deterministic, no LLM.",
         "", "## Medians", "| GPU | All (n) | DoD | 7d | Hyper | Neo | Mkt | Srvls | Spot (n) | Bid | Spot disc |", "|---|---|---|---|---|---|---|---|---|---|---|"]
    heads = {}
    for g in DAILY_GPUS:
        a1, n = _allmed(cur, g)
        if a1 is None: continue
        heads[g] = a1
        hs, _ = _allmed(cur, g, ["hyperscaler"]); nc, _ = _allmed(cur, g, ["neocloud"])
        mk, _ = _allmed(cur, g, ["marketplace", "aggregator_listing"]); sv, _ = _allmed(cur, g, ["serverless"], ("on_demand", "serverless_per_sec"))
        sp, spn = _spot(cur, g); bd = _bid(cur, g); disc = f"{(1-sp/a1)*100:.0f}%" if sp else "–"
        spc = "–" if sp is None else f"{fmt(sp)} ({spn})" + ("†" if spn < 3 else "")
        o.append(f"| {g} | {fmt(a1)} ({n}) | {pct(a1, _allmed(prv, g)[0])} | {pct(a1, _allmed(wk, g)[0])} | {fmt(hs)} | {fmt(nc)} | {fmt(mk)} | {fmt(sv)} | {spc} | {fmt(bd)} | {disc} |")
    h, b2, h2 = heads.get("H100_SXM"), heads.get("B200"), heads.get("H200")
    hs_, _ = _allmed(cur, "H100_SXM", ["hyperscaler"]); nc_, _ = _allmed(cur, "H100_SXM", ["neocloud"])
    b3, gb3 = heads.get("B300"), heads.get("GB300")
    o.append(f"\nRatios: B200/H100 {b2/h:.2f}× · H200/H100 {h2/h:.2f}× · H100 hyper/neo {hs_/nc_:.2f}×" + (f" · B300/B200 {b3/b2:.2f}×" if b3 else "") + (f" · GB300/B300 {gb3/b3:.2f}×" if gb3 and b3 else "") if h and b2 and h2 and hs_ and nc_ else "")
    sc = spot_clean(cur); det = []
    for g in ["GB300", "GB200", "B300", "B200", "H200", "H100_SXM", "A100_80G_SXM"]:
        x = sc[sc.gpu_model == g]
        if len(x):
            pm = x.groupby("provider")["usd_per_gpu_hr"].median().sort_values()
            det.append(f"- {g}: " + ", ".join(f"{p_} {fmt(v_)}" for p_, v_ in pm.items()))
    if det: o += ["", "Spot by provider (provider median, $/GPU-hr; † in table = n<3):"] + det

    o += ["", "## Indices (value, as-of; DoD)", "| GPU | Ornn | Silicon Data | SemiAnalysis | getdeploying | GPU Economy |", "|---|---|---|---|---|---|"]
    for g in ["H100_SXM", "H200", "B200", "B300", "GB300", "A100_80G_SXM"]:
        cells = []
        for prov, tier in [("Ornn OCPI", ""), ("Silicon Data", "neocloud"), ("SemiAnalysis", ""), ("getdeploying", ""), ("GPU Economy", "all")]:
            v, asof = _idx(cur, prov, g, tier); pv, _ = _idx(prv, prov, g, tier)
            cells.append("–" if v is None else f"{fmt(v)}" + (f" ({asof[:10]})" if asof else "") + (f" {pct(v, pv)}" if pv else ""))
        if any(c != "–" for c in cells): o.append(f"| {g} | " + " | ".join(cells) + " |")

    o += ["", "## Biggest movers vs prior day"]
    if P:
        k = ["source", "provider", "sku_raw", "region_raw", "price_type", "tier", "gpu_model"]
        nv = lambda d: d[~d.source.isin(["vast"]) & (d.segment != "index")]  # indices have their own section
        m = nv(cur)[k + ["usd_per_gpu_hr"]].merge(nv(prv)[k + ["usd_per_gpu_hr"]], on=k, how="outer", suffixes=("", "_p"), indicator=True)
        ch = m[(m._merge == "both") & ((m.usd_per_gpu_hr - m.usd_per_gpu_hr_p).abs() > 0.005)].copy()
        # Vast: compare per-GPU median of offers (individual offers churn)
        vc = cur[cur.source == "vast"].groupby(["gpu_model", "price_type"])["usd_per_gpu_hr"].median()
        vp = prv[prv.source == "vast"].groupby(["gpu_model", "price_type"])["usd_per_gpu_hr"].median()
        vv = pd.concat([vc, vp], axis=1, keys=["usd_per_gpu_hr", "usd_per_gpu_hr_p"]).dropna().reset_index()
        vv = vv.assign(provider="Vast.ai (median of offers)", sku_raw="", region_raw="")
        ch = pd.concat([ch, vv[(vv.usd_per_gpu_hr - vv.usd_per_gpu_hr_p).abs() > 0.005]], ignore_index=True)
        allch = ch
        if len(ch):
            ch["d"] = ch.usd_per_gpu_hr / ch.usd_per_gpu_hr_p - 1
            allch = ch.copy()
            ch = ch.reindex(ch.d.abs().sort_values(ascending=False).index).drop_duplicates(["provider", "gpu_model", "price_type"]).head(12)
            o += ["| Provider | GPU | Type | Prev → Now | Δ |", "|---|---|---|---|---|"]
            o += [f"| {x.provider} | {x.gpu_model} | {x.price_type} | {fmt(x.usd_per_gpu_hr_p)} → {fmt(x.usd_per_gpu_hr)} | {x.d*100:+.1f}% |" for _, x in ch.iterrows()]
        bu = allch[allch.gpu_model.isin(["B300", "GB300"])].drop(index=ch.index, errors="ignore") if len(allch) else allch
        if len(bu):  # Blackwell Ultra moves that didn't make the top 12
            bu = bu.reindex(bu.d.abs().sort_values(ascending=False).index).drop_duplicates(["provider", "gpu_model", "price_type"]).head(4)
            o.append("B300/GB300 also moved: " + "; ".join(f"{x.provider} {x.gpu_model} {x.price_type} {fmt(x.usd_per_gpu_hr_p)}→{fmt(x.usd_per_gpu_hr)} ({x.d*100:+.1f}%)" for _, x in bu.iterrows()))
        else:
            o.append("No list-price changes.")
        new = m[m._merge == "left_only"]; gone = m[m._merge == "right_only"]
        o.append(f"New price points: {len(new)} · delisted: {len(gone)}" + (" · new high-end: " + ", ".join(sorted(set(new[new.gpu_model.isin(['GB300','GB200','B300'])].provider + ':' + new[new.gpu_model.isin(['GB300','GB200','B300'])].gpu_model)))[:200] if len(new) else ""))
    else:
        o.append("First collected day: no prior day to compare.")

    o += ["", "## Flags"]
    fl = []
    for g, a1 in heads.items():
        pv = _allmed(prv, g)[0]
        if pv and abs(a1 / pv - 1) > 0.05: fl.append(f"{g} list median {pct(a1, pv)} DoD")
    if h:
        x = cur[(cur.gpu_model == "H100_SXM") & (cur.price_type == "on_demand") & cur.segment.isin(["neocloud", "marketplace", "aggregator_listing"])]
        for prov, v in x.groupby("provider")["usd_per_gpu_hr"].median().items():
            if abs(v / h - 1) > 0.6: fl.append(f"H100 outlier {prov} {fmt(v)}")
        orn, _ = _idx(cur, "Ornn OCPI", "H100_SXM")
        if orn and abs(orn / h - 1) > 0.4: fl.append(f"H100 list median vs Ornn transacted gap {pct(h, orn)}")
    if P:
        rc, rp_ = cur.groupby("source").size(), prv.groupby("source").size()
        for s_, n0 in rp_.items():
            if rc.get(s_, 0) < 0.5 * n0: fl.append(f"{s_} rows {n0}→{rc.get(s_, 0)}")
    o.append("; ".join(fl) if fl else "None.")

    o += ["", "## Data health"]
    rpth = core.RUNS / "runs.csv"
    if rpth.exists():
        runs = pd.read_csv(rpth); runs["ts"] = pd.to_datetime(runs.collected_at_utc, utc=True).dt.tz_convert(ET)
        runs = runs[runs.ts.dt.date <= D]
        last = runs.sort_values("ts").groupby("source").tail(1)
        lastok = runs[runs.status == "ok"].groupby("source")["ts"].max()
        end = pd.Timestamp(D, tz=ET) + pd.Timedelta(days=1)
        stale = [s_ for s_, t_ in lastok.items() if (end - t_).days >= 3]
        bad = last[last.status != "ok"]
        o.append(f"{(last.status=='ok').sum()}/{len(last)} sources ok · {len(cur):,} rows" + (f" · broken: {', '.join(bad.source)}" if len(bad) else "") + (f" · stale≥3d: {', '.join(stale)}" if stale else ""))

    o += ["", "## Commentary", "", "_To be added._", ""]
    rp, chart = versioned(Path(os.environ.get("NVDA_REPORTS", str(ROOT / "reports"))) / "daily", str(D))
    try:
        import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
        fig, ax = plt.subplots(1, 2, figsize=(12, 4.2))
        hist = df[df.date.isin([d for d in days if d <= D][-30:])]
        for g in CHART_GPUS:
            ser = [(d, _allmed(latest_snapshot(hist[hist.date == d]), g)[0]) for d in sorted(hist.date.unique())]
            ser = [(d, v) for d, v in ser if v]
            if ser: ax[0].plot([d for d, _ in ser], [v for _, v in ser], marker="o", label=f"{g} list")
            oi = hist[(hist.provider == "Ornn OCPI") & (hist.gpu_model == g) & (hist.tier == "history")].copy()
            if len(oi):
                oi["d"] = pd.to_datetime(oi["as_of"].astype(str) + " " + oi["ts"].dt.year.astype(str), format="%b %d %Y", errors="coerce")
                oi = oi.dropna(subset=["d"]).sort_values("d").drop_duplicates("d", keep="last")
                oi = oi[oi.d.dt.date >= D - dt.timedelta(days=30)]
                ax[0].plot(oi.d, oi.usd_per_gpu_hr, ls="--", alpha=.6, label=f"{g} Ornn")
        ax[0].set_title("30d: list median (solid) vs Ornn settled (dashed)", fontsize=9); ax[0].legend(fontsize=6); ax[0].grid(alpha=.3); ax[0].tick_params(axis="x", rotation=30, labelsize=7)
        od = cur[(cur.price_type == "on_demand") & cur.segment.isin(LIST_SEGS)]
        gs = [g for g in CHART_GPUS if (od.gpu_model == g).any()]
        data = [od[od.gpu_model == g].groupby("provider")["usd_per_gpu_hr"].median().values for g in gs]
        ax[1].boxplot(data, tick_labels=[g.replace("_", " ") for g in gs], showmeans=True)
        for i, d_ in enumerate(data, 1): ax[1].scatter([i] * len(d_), d_, s=10, alpha=.5)
        ax[1].set_title(f"{D}: on-demand by provider", fontsize=9); ax[1].grid(alpha=.3)
        fig.tight_layout(); fig.savefig(chart, dpi=100); plt.close(fig)
        o.insert(2, f"Chart: {chart.name}")
    except Exception as e:
        o.append(f"(chart failed: {e})")
    rp.write_text("\n".join(l for l in o if l is not None))
    print(rp); print(chart)

if __name__ == "__main__":
    main()
