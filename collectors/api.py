"""JSON/API collectors (no login)."""
from __future__ import annotations
import datetime as dt, gzip, json, os, re, time, urllib.parse
import core

FX_SOURCES = [  # (name, url, parser). ECB first; frankfurter republishes the same ECB reference rates.
    ("ecb_eurofxref", "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", "ecb"),
    ("frankfurter.app", "https://api.frankfurter.app/latest?from=EUR", "frankfurter"),
    ("frankfurter.dev", "https://api.frankfurter.dev/v1/latest?base=EUR", "frankfurter"),
]

def _log_fx(ctx, name, url, asof, table, errs):
    """Append-only record of which FX source each run used: data/runs/fx_log.csv."""
    import csv
    p = core.RUNS / "fx_log.csv"; new = not p.exists()
    with open(p, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["run_id", "collected_at_utc", "fx_source", "url", "as_of", "usd_per_eur", "raw_file_ref", "fallback_errors"])
        w.writerow([ctx.run_id, ctx.collected_at.isoformat(), name, url, asof or "", table.get("EUR"),
                    ctx.raw_refs[-1] if ctx.raw_refs else "", "; ".join(errs)])

def ecb_fx(ctx):
    errs = []
    for name, url, kind in FX_SOURCES:
        try:
            r = ctx.get(url, ext="xml" if kind == "ecb" else "json", retries=1, timeout=(6, 15))
            table = core.parse_ecb(r.text) if kind == "ecb" else core.parse_frankfurter(r.json())
            if "EUR" not in table:
                raise ValueError("no EUR rate")
            core.set_fx(table, source=name)
            asof = r.json().get("date") if kind != "ecb" else None
            _log_fx(ctx, name, url, asof, table, errs)
            return {"note": f"fx loaded from {name}" + (f" (as_of {asof})" if asof else "") +
                    (f"; fallback after: {'; '.join(errs)}" if errs else ""), "rows_expected": 0}
        except Exception as ex:
            errs.append(f"{name}: {type(ex).__name__}")
    raise RuntimeError("all FX sources failed: " + "; ".join(errs))

# ---- AWS ----
AWS_GPU = {  # instance -> (gpu label, count)
    "p4d.24xlarge": ("A100 40GB", 8), "p4de.24xlarge": ("A100 80GB", 8), "p5.48xlarge": ("H100 SXM", 8),
    "p5.4xlarge": ("H100 SXM", 1), "p5e.48xlarge": ("H200", 8), "p5en.48xlarge": ("H200", 8),
    "p6-b200.48xlarge": ("B200", 8), "p6-b300.48xlarge": ("B300", 8),
    "p6e-gb200.36xlarge": ("GB200", 4), "p6e-gb300.36xlarge": ("GB300", 4),
    "g6e.xlarge": ("L40S", 1), "g6e.2xlarge": ("L40S", 1), "g6e.4xlarge": ("L40S", 1), "g6e.8xlarge": ("L40S", 1),
    "g6e.16xlarge": ("L40S", 1), "g6e.12xlarge": ("L40S", 4), "g6e.24xlarge": ("L40S", 4), "g6e.48xlarge": ("L40S", 8),
    "g6.xlarge": ("L4", 1), "g6.12xlarge": ("L4", 4), "g6.48xlarge": ("L4", 8),
    "g5.xlarge": ("A10G", 1), "g5.12xlarge": ("A10G", 4), "g5.48xlarge": ("A10G", 8),
    "p3.2xlarge": ("V100", 1), "p3.16xlarge": ("V100", 8),
}
AWS_REGIONS = ["US East (N. Virginia)", "US East (Ohio)", "US West (Oregon)", "EU (Frankfurt)", "EU (London)",
               "EU (Stockholm)", "Asia Pacific (Tokyo)", "Asia Pacific (Mumbai)", "Asia Pacific (Sydney)", "South America (Sao Paulo)"]

def aws_ondemand(ctx):
    for reg in AWS_REGIONS:
        u = "https://b0.p.awsstatic.com/pricing/2.0/meteredUnitMaps/ec2/USD/current/ec2-ondemand-without-sec-sel/" + urllib.parse.quote(reg) + "/Linux/index.json"
        try:
            r = ctx.get(u, ext="json", retries=2)
        except Exception:
            continue
        d = r.json()
        for v in list(d["regions"].values())[0].values():
            it = v.get("Instance Type")
            if it in AWS_GPU:
                g, n = AWS_GPU[it]
                ctx.add(gpu_raw=g, price=v["price"], unit="instance_hr", gpus=n, region=reg, provider="AWS",
                        segment="hyperscaler", sku=it, raw_ref=r.raw_ref, url=u)

VANTAGE_URL = "https://instances.vantage.sh/instances.json"
AWS_SPOT_US_REGIONS = ["us-east-1", "us-east-2", "us-west-1", "us-west-2"]

def _aws_spot_legacy_spotjs(ctx, r):
    """Old feed: website.spot.ec2.aws.a2z.com/spot.js froze on 2024-05-13 (Last-Modified) and served identical prices
    every day through 2026-12-17. Kept only so archived raw files still re-parse."""
    d = json.loads(re.sub(r"^callback\(|\);?\s*$", "", r.text.strip()))
    for reg in d["config"]["regions"]:
        for t in reg["instanceTypes"]:
            for s in t["sizes"]:
                if s["size"] in AWS_GPU:
                    p = s["valueColumns"][0]["prices"]["USD"]
                    if re.match(r"^[0-9.]+$", p):
                        g, n = AWS_GPU[s["size"]]
                        ctx.add(gpu_raw=g, price=p, unit="instance_hr", gpus=n, price_type="spot", region=reg["region"],
                                provider="AWS", segment="hyperscaler", sku=s["size"], raw_ref=r.raw_ref)

def _num(x):
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None

def _vantage_filter(instances):
    """Keep only GPU instance types mapped in AWS_GPU, with just the US-region linux on-demand/spot_min/spot_max."""
    out = []
    for it in instances:
        name = it.get("instance_type")
        if name not in AWS_GPU:
            continue
        pr = {}
        for reg in AWS_SPOT_US_REGIONS:
            lin = ((it.get("pricing") or {}).get(reg) or {}).get("linux") or {}
            keep = {k: lin[k] for k in ("ondemand", "spot_min", "spot_max") if lin.get(k) not in (None, "")}
            if keep:
                pr[reg] = {"linux": keep}
        out.append({"instance_type": name, "GPU": it.get("GPU"), "GPU_model": it.get("GPU_model"),
                    "GPU_memory": it.get("GPU_memory"), "pricing": pr})
    return out

def _aws_spot_vantage_rows(ctx, instances, raw_ref):
    for it in instances:
        name = it.get("instance_type")
        if name not in AWS_GPU:
            continue
        g, n = AWS_GPU[name]
        try:
            vg = float(it.get("GPU"))
        except (TypeError, ValueError):
            vg = None
        for reg in AWS_SPOT_US_REGIONS:
            lin = ((it.get("pricing") or {}).get(reg) or {}).get("linux") or {}
            smin, smax, od = _num(lin.get("spot_min")), _num(lin.get("spot_max")), _num(lin.get("ondemand"))
            if smin is None:
                continue
            # spot_min = cheapest AZ spot price in the region (best available spot); spot_max kept as metadata.
            ctx.add(gpu_raw=g, price=smin, unit="instance_hr", gpus=n, price_type="spot", region=reg,
                    provider="AWS", segment="hyperscaler", sku=name, raw_ref=raw_ref, url=VANTAGE_URL,
                    extra={"feed": "vantage", "spot_min": smin, "spot_max": smax, "ondemand_instance_hr": od,
                           "price_basis": "spot_min", "vantage_gpu_count": vg, "vantage_gpu_model": it.get("GPU_model")})

def aws_spot(ctx):
    """AWS EC2 Spot GPU prices from the public, no-auth Vantage instances feed (instances.vantage.sh/instances.json).
    Replaces the frozen spot.js feed (2026-12-17). The ~325 MB download is filtered in memory; only the mapped GPU
    instance rows for US regions are archived as the raw artifact. Price = spot_min per instance / GPU count."""
    files = getattr(ctx, "files", None)
    if files is not None:   # reparse replay: archived vantage subset (json) or legacy spot.js
        if any(f.name.endswith(".js.gz") for f in files):
            r = ctx.get("https://website.spot.ec2.aws.a2z.com/spot.js", ext="js")
            _aws_spot_legacy_spotjs(ctx, r)
            try:
                ctx.get("https://spot-bid-advisor.s3.amazonaws.com/spot-advisor-data.json", ext="json")
            except Exception:
                pass
            return
        r = ctx.get(VANTAGE_URL, ext="json")
        d = r.json()
        _aws_spot_vantage_rows(ctx, d["instances"] if isinstance(d, dict) else d, r.raw_ref)
        return
    resp = None; last = None
    for a in range(3):
        try:
            resp = ctx.s.get(VANTAGE_URL, timeout=(30, 180))
            if resp.status_code >= 400:
                last = RuntimeError(f"HTTP {resp.status_code} {VANTAGE_URL}"); resp = None; time.sleep(2 * (a + 1)); continue
            break
        except Exception as ex:
            last = ex; resp = None; time.sleep(2 * (a + 1))
    if resp is None:
        raise last
    subset = _vantage_filter(resp.json())
    del resp
    if not any(_num(((i["pricing"].get(reg) or {}).get("linux") or {}).get("spot_min")) for i in subset for reg in AWS_SPOT_US_REGIONS):
        raise RuntimeError("vantage feed: no numeric spot_min for mapped GPU instances in US regions")
    payload = {"feed": "vantage", "source_url": VANTAGE_URL, "regions": AWS_SPOT_US_REGIONS,
               "note": "filtered subset of instances.json: AWS_GPU instance types, US regions, linux ondemand/spot_min/spot_max",
               "instances": subset}
    ref = ctx._archive(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode(), "json")
    _aws_spot_vantage_rows(ctx, subset, ref)

# ---- Azure ----
AZ_SKUS = {"Standard_ND96isr_H100_v5": ("H100 SXM", 8), "Standard_ND96isr_H200_v5": ("H200", 8),
           "Standard_ND96asr_v4": ("A100 40GB", 8), "Standard_ND96amsr_A100_v4": ("A100 80GB", 8),
           "Standard_NC40ads_H100_v5": ("H100 NVL", 1), "Standard_NC80adis_H100_v5": ("H100 NVL", 2),
           "Standard_NC24ads_A100_v4": ("A100 80GB PCIe", 1), "Standard_NC96ads_A100_v4": ("A100 80GB PCIe", 4),
           "Standard_ND128isr_NDR_GB200_v6": ("GB200", 4), "Standard_ND128isr_GB300_v6": ("GB300", 4)}

def azure(ctx):
    for sku, (g, n) in AZ_SKUS.items():
        u = "https://prices.azure.com/api/retail/prices?$filter=" + urllib.parse.quote(f"armSkuName eq '{sku}' and priceType ne 'DevTestConsumption'")
        while u:
            time.sleep(0.5)   # v3: the retail API rate-limits bursts (429); core.get backs off on 429
            r = ctx.get(u, ext="json", retries=5); d = r.json()
            for it in d.get("Items", []):
                if "Windows" in it.get("productName", "") or it.get("type") == "DevTestConsumption":
                    continue
                if "Low Priority" in it.get("meterName", ""):
                    continue
                spot = "Spot" in it.get("meterName", "")
                t = it.get("type")
                if t == "Consumption":
                    ptype, unit = ("spot" if spot else "on_demand"), "instance_hr"
                elif t == "Reservation":
                    term = it.get("reservationTerm", "")
                    yrs = 3 if "3" in term else 1
                    ptype, unit = f"reserved_{yrs}y", f"term_total_hours:{8760*yrs}"
                else:
                    continue
                ctx.add(gpu_raw=g, price=it["retailPrice"], unit=unit, gpus=n, price_type=ptype, region=it["armRegionName"],
                        provider="Azure", segment="hyperscaler", sku=sku, raw_ref=r.raw_ref)
            u = d.get("NextPageLink")
    # v3: some SKUs (e.g. ND H200 v5, ND GB200 v6) list a "Spot" meter at exactly the on-demand price: not a real discount.
    od = {(x["sku_raw"], x["region_raw"]): x["price_raw"] for x in ctx.rows if x["price_type"] == "on_demand"}
    for x in ctx.rows:
        if x["price_type"] == "spot" and od.get((x["sku_raw"], x["region_raw"])) is not None and abs(float(x["price_raw"]) - float(od[(x["sku_raw"], x["region_raw"])])) < 1e-9:
            x["tier"] = "spot_eq_ondemand"

# ---- Oracle ----
def oci(ctx):
    r = ctx.get("https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?currencyCode=USD", ext="json")
    for it in r.json()["items"]:
        name = it["displayName"]
        if "GPU" not in name or re.search(r"VMware|Commit|Year|Month", name) or (not core.GPU_ALIAS_RX.search(name + " ") and not re.search(r"A10|L40S|H100|A100", name)):
            continue
        try:
            p = it["currencyCodeLocalizations"][0]["prices"][0]["value"]
        except Exception:
            continue
        if not p: continue
        m = re.search(r"GPU - (.+)$", name); g = m.group(1) if m else name
        g = g.replace("H100T", "H100")
        ctx.add(gpu_raw=g, price=p, unit="gpu_hr", provider="Oracle OCI", segment="hyperscaler", sku=it["partNumber"] + " " + name, region="global")

# ---- Marketplaces ----
VAST_GPUS = ["H100 SXM", "H100 PCIE", "H100 NVL", "H200", "H200 NVL", "B200", "B300", "GB300", "GH200", "A100 SXM4", "A100 PCIE", "A100X",
             "L40S", "L40", "RTX PRO 6000 WS", "RTX PRO 6000 S", "RTX 6000Ada", "RTX A6000", "RTX 5090", "RTX 4090", "RTX 3090"]

def vast(ctx):
    for g in VAST_GPUS:
        q = {"gpu_name": {"eq": g}, "rentable": {"eq": True}, "rented": {"eq": False}, "type": "on-demand", "limit": 500}
        u = "https://console.vast.ai/api/v0/bundles/?q=" + urllib.parse.quote(json.dumps(q))
        try:
            r = ctx.get(u, ext="json", retries=2)
        except Exception:
            continue
        for o in r.json().get("offers", []):
            n = o.get("num_gpus") or 1
            reg = o.get("geolocation") or ""
            tier = "verified" if o.get("verification") == "verified" or o.get("verified") else "unverified"
            ctx.add(gpu_raw=o.get("gpu_name", g) + (" 40GB" if (o.get("gpu_ram") or 0) < 50000 and "A100" in g else ""),
                    price=o.get("dph_total"), unit="instance_hr", gpus=n, price_type="on_demand", region=reg, provider="Vast.ai",
                    segment="marketplace", sku=f"{o.get('gpu_name')} x{n} host{o.get('host_id')}", tier=tier, raw_ref=r.raw_ref,
                    extra={"min_bid": o.get("min_bid"), "reliability": o.get("reliability2") or o.get("reliability"), "id": o.get("id")})
            if o.get("min_bid"):
                ctx.add(gpu_raw=o.get("gpu_name", g), price=o["min_bid"], unit="instance_hr", gpus=n, price_type="interruptible_bid",
                        region=reg, provider="Vast.ai", segment="marketplace", sku=f"{o.get('gpu_name')} x{n} host{o.get('host_id')}", tier=tier, raw_ref=r.raw_ref)

def runpod(ctx):
    q = '{"query":"query { gpuTypes { id displayName memoryInGb secureCloud communityCloud securePrice communityPrice secureSpotPrice communitySpotPrice lowestPrice(input:{gpuCount:1}){ minimumBidPrice uninterruptablePrice stockStatus } } }"}'
    r = ctx.get("https://api.runpod.io/graphql", method="POST", data=q, headers={"Content-Type": "application/json"}, ext="json")
    for g in r.json()["data"]["gpuTypes"]:
        name = f"{g['id']} {g['displayName']}"
        stock = (g.get("lowestPrice") or {}).get("stockStatus")
        for key, ptype, tier in [("securePrice", "on_demand", "secure"), ("communityPrice", "on_demand", "community"),
                                 ("secureSpotPrice", "spot", "secure"), ("communitySpotPrice", "spot", "community")]:
            if g.get(key):
                ctx.add(gpu_raw=name, price=g[key], price_type=ptype, tier=tier, provider="RunPod", segment="marketplace",
                        sku=g["id"], stock=stock, raw_ref=r.raw_ref)

def akash(ctx):
    r = ctx.get("https://console-api.akash.network/v1/gpu-prices", ext="json")
    for m in r.json().get("models", []):
        if m.get("vendor") != "nvidia": continue
        name = f"{m['model']} {m.get('ram','')} {m.get('interface','')}"
        av = m.get("availability", {})
        pr = m.get("price") or {}
        for k, pt in [("med", "median_aggregate"), ("min", "cheapest_aggregate")]:
            if pr.get(k):
                ctx.add(gpu_raw=name, price=pr[k], price_type=pt if k == "min" else "on_demand", tier=f"akash_{k}", provider="Akash",
                        segment="marketplace", sku=name, available=av.get("available"), raw_ref=r.raw_ref,
                        extra={"total": av.get("total"), "available": av.get("available"), "weighted": pr.get("weightedAverage")})

def shadeform(ctx):
    r = ctx.get("https://api.shadeform.ai/v1/instances/types", ext="json")
    for it in r.json().get("instance_types", []):
        c = it.get("configuration", {})
        g = c.get("gpu_type", ""); n = c.get("num_gpus") or 1
        if c.get("gpu_manufacturer") not in (None, "nvidia"): continue
        allav = it.get("availability", [])
        odav = [a for a in allav if a.get("rental_type") != "spot"]   # v3: spot entries carry their own price (below)
        avail = [a for a in odav if a.get("available")]
        regions = sorted({a.get("display_name") or a.get("region") for a in odav})
        gname = g + (" PCIe" if c.get("interconnect") == "pcie" and "H100" in g else "") + (f" {c.get('vram_per_gpu_in_gb')}GB" if "A100" in g else "")
        od_inst = it["hourly_price"] / 100.0
        ctx.add(gpu_raw=gname, price=od_inst, unit="instance_hr", gpus=n, provider=f"Shadeform:{it['cloud']}", segment="aggregator_listing",
                sku=f"{it['cloud']}:{it.get('cloud_instance_type')}", region=(regions[0] if regions else ""),
                available=len(avail), raw_ref=r.raw_ref, extra={"n_regions": len(regions)})
        # v3: availability[] entries with rental_type == "spot" have hourly_price as a USD string per whole instance
        # (e.g. excesssupply H200x8: "28.8" vs on-demand 3480 cents) -> unit instance_hr, divided by num_gpus in core.
        by = {}
        for a in allav:
            if a.get("rental_type") == "spot" and a.get("hourly_price") not in (None, ""):
                try: by.setdefault(float(a["hourly_price"]), []).append(a)
                except (TypeError, ValueError): pass
        for p, al in sorted(by.items()):
            if not (0 < p < od_inst * 1.05): continue   # guard against unit drift (cents vs dollars)
            regs = sorted({a.get("display_name") or a.get("region") or "" for a in al})
            ctx.add(gpu_raw=gname, price=p, unit="instance_hr", gpus=n, price_type="spot", provider=f"Shadeform:{it['cloud']}",
                    segment="aggregator_listing", sku=f"{it['cloud']}:{it.get('cloud_instance_type')} spot", region=(regs[0] if regs else ""),
                    available=sum(1 for a in al if a.get("available")), raw_ref=r.raw_ref,
                    extra={"n_regions": len(regs), "ondemand_instance_usd": od_inst})

# ---- Nebius live spot (public billing API, no auth) ----
def nebius_spot(ctx):
    """api.nebius.cloud/billing/v1alpha1/spot-price: current preemptible price per SKU/region, unitTitle 'GPU hour'
    (already per GPU). list-series adds a trailing-24h hourly avg/min/max per SKU into extra."""
    r = ctx.get("https://api.nebius.cloud/billing/v1alpha1/spot-price?pageSize=500", ext="json")
    d = r.json(); items = d.get("items", [])
    hist = {}
    try:
        start = (ctx.collected_at - dt.timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        h = ctx.get("https://api.nebius.cloud/billing/v1alpha1/spot-price/list-series?pageSize=500&filters.startTime=" + start +
                    "&aggregation.granularity=GRANULARITY_HOUR_1&aggregation.method=METHOD_AVG_PRICE", ext="json", retries=2).json()
        for s in h.get("items", []):
            vals = [float(p["value"]) for p in s.get("points", []) if p.get("value") not in (None, "")]
            key = (s.get("skuId") or (s.get("sku") or {}).get("id"), s.get("region"))
            if vals: hist[key] = {"avg24h": round(sum(vals) / len(vals), 4), "min24h": min(vals), "max24h": max(vals), "n24h": len(vals)}
    except Exception:
        pass
    for it in items:
        pr = it.get("price") or {}
        unit_t = (pr.get("unitTitle") or "").lower()
        if unit_t != "gpu hour" or (pr.get("currency") or "usd").lower() != "usd": continue
        plat = (it.get("computeInstance") or {}).get("platform", "")
        title = it.get("productTitle", "")
        # map from the platform id (gpu-h100-sxm, gpu-b200-sxm-a, gpu-rtx6000): titles say "H100 NVLink", which would read as H100 NVL
        pm_ = re.match(r"^gpu-([a-z0-9]+?)(?:-sxm)?(?:-[a-z])?$", plat)
        base = pm_.group(1).upper() if pm_ else ""
        graw = {"RTX6000": "RTX PRO 6000"}.get(base, f"{base} SXM" if base in ("H100", "H200", "B200", "B300") else base) or title
        ctx.add(gpu_raw=graw, price=pr.get("value"), unit="gpu_hr", price_type="spot",
                provider="Nebius", segment="neocloud", sku=f"{plat} {it.get('skuId', '')}".strip(), region=it.get("region", ""), raw_ref=r.raw_ref,
                as_of=it.get("effectiveTime"), extra=dict(hist.get((it.get("skuId"), it.get("region")), {}), platform=plat, title=title))

# ---- Hyperbolic (public rental-options API, no auth) ----
def hyperbolic(ctx):
    """api.hyperbolic.xyz/v2/on-demand/rental-options: costPerHourCents is per instance of gpuCount GPUs -> instance_hr.
    One row per (gpuType, region, form factor) at the smallest gpuCount (bigger bundles repeat the same per-GPU rate).
    No spot price is published (supportsSpot false); spot capacity counts go into extra."""
    r = ctx.get("https://api.hyperbolic.xyz/v2/on-demand/rental-options", ext="json")
    d = r.json(); rows = d if isinstance(d, list) else (d.get("data") or d.get("items") or d.get("options") or d.get("rentalOptions") or [])
    best = {}
    for it in rows:
        if not it.get("enabled", True) or not it.get("costPerHourCents") or not it.get("gpuCount"): continue
        k = (it.get("gpuType"), it.get("region"), it.get("gpuFormFactor"))
        if k not in best or it["gpuCount"] < best[k]["gpuCount"]: best[k] = it
    for (gt, reg, ff), it in sorted(best.items(), key=lambda kv: tuple(str(x) for x in kv[0])):
        n = int(it["gpuCount"])
        ctx.add(gpu_raw=f"{str(gt).upper()} {ff or ''}".strip(), price=it["costPerHourCents"] / 100.0, unit="instance_hr", gpus=n,
                price_type="on_demand", provider="Hyperbolic", segment="neocloud", sku=f"{gt} {ff or ''} x{n}".strip(), region=reg or "",
                available=it.get("totalAvailable"), raw_ref=r.raw_ref,
                extra={k_: it.get(k_) for k_ in ("supportsSpot", "spotAvailable", "spotNoticeSeconds", "spotOnly")})

# ---- Indices ----
def gpueconomy(ctx):
    import csv, io
    r = ctx.get("https://gpueconomy.com/price-index.csv", ext="csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    for row in rows[-8:]:
        for col, tier in [("usd_per_gpu_hour", "all"), ("hyperscaler_usd_per_gpu_hour", "hyperscaler"), ("specialist_usd_per_gpu_hour", "specialist")]:
            if row.get(col):
                ctx.add(gpu_raw="H100 SXM", price=row[col], price_type="median_aggregate", tier=tier, provider="GPU Economy",
                        segment="index", sku=f"GPUEconomy weekly median ({tier})", as_of=row.get("week_start"), region="global",
                        raw_ref=r.raw_ref, extra={"vintage": row.get("vintage"), "providers": row.get("providers"), "quotes": row.get("quotes")})

# ---- Prime Intellect (GPU sandboxes + hosted-training on-demand) ----
PI_API = "https://api.primeintellect.ai/api/v1"
PI_SANDBOX_AVAIL = PI_API + "/sandbox/gpu-availability"
PI_FFT_MODELS = PI_API + "/training/available-fft-models"
PI_SANDBOX_DOCS = "https://docs.primeintellect.ai/sandboxes/gpus.md"
PI_GPU = {  # canonical GPUType -> gpu_raw label understood by core.canon_gpu
    "H200_141GB": "H200", "H100_80GB": "H100 SXM", "A100_80GB": "A100 80GB",
    "RTX_PRO_6000B_96GB": "RTX PRO 6000", "RTX_PRO_6000": "RTX PRO 6000", "B200_180GB": "B200", "B300_262GB": "B300",
}

def _pi_key():
    """PRIME_INTELLECT_API_KEY from the environment, else from <repo>/.env. Never logged or archived."""
    k = os.environ.get("PRIME_INTELLECT_API_KEY", "").strip()
    if not k:
        p = core.ROOT / ".env"
        if p.exists():
            for line in p.read_text().splitlines():
                line = line.strip()
                if line.startswith("export "): line = line[7:].strip()
                if line.startswith("PRIME_INTELLECT_API_KEY="):
                    k = line.split("=", 1)[1].strip().strip('"').strip("'")
    return k

def _pi_get(ctx, url, key):
    """GET (optionally with bearer key); archives only the response body. Errors never include the key."""
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    last = None
    for a in range(3):
        try:
            r = ctx.s.get(url, headers=headers, timeout=core.HTTP_TIMEOUT)
        except Exception as ex:
            last = RuntimeError(f"{type(ex).__name__} {url}"); time.sleep(2 * (a + 1)); continue
        if r.status_code == 429 and a < 2:
            time.sleep(5 * (a + 1)); continue
        if r.status_code >= 400:
            ctx._archive(r.content, f"http{r.status_code}.txt")
            raise RuntimeError(f"HTTP {r.status_code} {url}")
        r.raw_ref = ctx._archive(r.content, "md" if url.endswith(".md") else "json")
        return r
    raise last

def _pi_sandbox_prices(md):
    """Parse the 'Supported GPUs & pricing' table of docs.primeintellect.ai/sandboxes/gpus.md.
    -> {GPUType: {'on_demand': float, 'spot': float}}"""
    out = {}
    for line in md.splitlines():
        if not line.strip().startswith("|"): continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 5: continue
        m = re.search(r"`([A-Z0-9_]+)`", cells[2])
        if not m: continue
        def money(c):
            mm = re.search(r"\$\s*([0-9]+(?:\.[0-9]+)?)", c.replace("\\$", "$"))
            return float(mm.group(1)) if mm else None
        od, sp = money(cells[3]), money(cells[4])
        if od is None and sp is None: continue
        out[m.group(1)] = {"on_demand": od, "spot": sp}
    return out

def _pi_avail_map(j):
    return {g.get("gpu_type"): g for g in (j or {}).get("gpus", []) if isinstance(g, dict)}

def _pi_replay_tag(f, files):
    """Classify an archived prime_intellect response: docs | fft | spot | ondemand.
    Live runs archive in order docs, availability spot=true, availability spot=false, fft-models, so the earlier
    availability file in a run group is spot. A lone availability file is treated as spot."""
    txt = gzip.open(f).read().decode("utf-8", "ignore")
    if f.name.endswith(".md.gz"): return "docs"
    if '"pricePerGpuHour"' in txt or '"onDemand"' in txt: return "fft"
    if '"gpus"' in txt:
        av = []
        for g in sorted(files, key=lambda x: x.name):
            if ".http" in g.name or not g.name.endswith(".json.gz"): continue
            t = gzip.open(g).read().decode("utf-8", "ignore")
            if '"gpus"' in t and '"pricePerGpuHour"' not in t: av.append(g.name)
        return "spot" if len(av) <= 1 or av.index(f.name) == 0 else "ondemand"
    return None

def prime_intellect(ctx):
    """Prime Intellect GPU prices + live availability.
    - GPU sandboxes: GET /api/v1/sandbox/gpu-availability?spot=true|false (bearer key) returns availability booleans
      only, so prices come from Prime Intellect's official docs table (docs.primeintellect.ai/sandboxes/gpus.md,
      fetched every run): on-demand and spot $/GPU/hr. Availability is attached per GPU and price type.
    - Hosted Training on-demand: GET /api/v1/training/available-fft-models returns live pricePerGpuHour and
      availableNow/atCapacity per GPU type (tier 'hosted_training')."""
    files = getattr(ctx, "files", None)
    docs = av_spot = av_od = fft = None
    errs = []
    if files is not None:
        for f in sorted(files, key=lambda x: x.name):
            if ".http" in f.name: continue
            tag = _pi_replay_tag(f, files)
            txt = gzip.open(f).read().decode("utf-8", "ignore")
            ref = str(f.relative_to(core.DATA.parent)) if core.DATA.parent in f.parents else str(f)
            if tag == "docs": docs = (txt, ref)
            elif tag == "fft": fft = (json.loads(txt), ref)
            elif tag == "spot": av_spot = (json.loads(txt), ref)
            elif tag == "ondemand": av_od = (json.loads(txt), ref)
        ctx.raw_refs.extend(x[1] for x in (docs, av_spot, av_od, fft) if x)
    else:
        key = _pi_key()
        if not key:
            raise RuntimeError("PRIME_INTELLECT_API_KEY not set (env or .env)")
        try:
            r = _pi_get(ctx, PI_SANDBOX_DOCS, None); docs = (r.text, r.raw_ref)
        except Exception as ex:
            errs.append(f"docs: {ex}")
        for spot in (True, False):
            try:
                r = _pi_get(ctx, f"{PI_SANDBOX_AVAIL}?gpu_count=1&spot={'true' if spot else 'false'}", key)
                if spot: av_spot = (r.json(), r.raw_ref)
                else: av_od = (r.json(), r.raw_ref)
            except Exception as ex:
                errs.append(f"availability spot={spot}: {ex}")
        try:
            r = _pi_get(ctx, PI_FFT_MODELS, key); fft = (r.json(), r.raw_ref)
        except Exception as ex:
            errs.append(f"fft-models: {ex}")
        if docs is None and fft is None:
            raise RuntimeError("prime_intellect: no price source: " + "; ".join(errs))

    if docs is not None:
        avs, avo = _pi_avail_map(av_spot[0]) if av_spot else {}, _pi_avail_map(av_od[0]) if av_od else {}
        for gt, pr in _pi_sandbox_prices(docs[0]).items():
            g = PI_GPU.get(gt, gt)
            alias = {"RTX_PRO_6000": "RTX_PRO_6000B_96GB"}.get(gt, gt)   # docs create-name vs API canonical enum
            for ptype, av, avresp in (("spot", avs.get(alias), av_spot), ("on_demand", avo.get(alias), av_od)):
                if pr.get(ptype) is None: continue
                avail = av.get("available") if av else None
                ctx.add(gpu_raw=g, price=pr[ptype], unit="gpu_hr", gpus=1, price_type=ptype, provider="Prime Intellect",
                        segment="neocloud", sku=f"sandbox {gt} {ptype}", tier="gpu_sandbox",
                        stock=("available" if avail else "unavailable") if avail is not None else None,
                        raw_ref=docs[1], url=PI_SANDBOX_DOCS,
                        extra={"product": "gpu_sandbox", "price_source": PI_SANDBOX_DOCS, "gpu_type": gt,
                               "availability_source": (PI_SANDBOX_AVAIL + ("?spot=true" if ptype == "spot" else "?spot=false")) if avresp else None,
                               "available": avail, "sxm": av.get("sxm") if av else None,
                               "availability_raw_ref": avresp[1] if avresp else None})
    if fft is not None:
        for it in (fft[0] or {}).get("onDemand", []) or []:
            gt = it.get("gpuType"); p = it.get("pricePerGpuHour")
            if p in (None, "") or not gt: continue
            an, ac = it.get("availableNow"), it.get("atCapacity")
            stock = "at_capacity" if ac else (("available" if an else "busy") if an is not None else None)
            ctx.add(gpu_raw=PI_GPU.get(gt, gt), price=p, unit="gpu_hr", gpus=1, price_type="on_demand", provider="Prime Intellect",
                    segment="neocloud", sku=f"hosted-training {gt} on_demand", tier="hosted_training", stock=stock,
                    raw_ref=fft[1], url=PI_FFT_MODELS,
                    extra={"product": "hosted_training", "gpu_type": gt, "availableNow": an, "atCapacity": ac,
                           "isBeta": it.get("isBeta"), "discountLabel": it.get("discountLabel"), "ownedType": it.get("ownedType")})
