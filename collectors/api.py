"""JSON/API collectors (no login)."""
from __future__ import annotations
import json, re, urllib.parse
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

def aws_spot(ctx):
    r = ctx.get("https://website.spot.ec2.aws.a2z.com/spot.js", ext="js")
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
    # interruption advisor (stored raw only; rows get band in extra)
    try:
        ctx.get("https://spot-bid-advisor.s3.amazonaws.com/spot-advisor-data.json", ext="json")
    except Exception:
        pass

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
            r = ctx.get(u, ext="json"); d = r.json()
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
        avail = [a for a in it.get("availability", []) if a.get("available")]
        regions = sorted({a.get("display_name") or a.get("region") for a in it.get("availability", [])})
        ctx.add(gpu_raw=g + (" PCIe" if c.get("interconnect") == "pcie" and "H100" in g else "") + (f" {c.get('vram_per_gpu_in_gb')}GB" if "A100" in g else ""),
                price=it["hourly_price"] / 100.0, unit="instance_hr", gpus=n, provider=f"Shadeform:{it['cloud']}", segment="aggregator_listing",
                sku=f"{it['cloud']}:{it.get('cloud_instance_type')}", region=(regions[0] if regions else ""),
                available=len(avail), raw_ref=r.raw_ref, extra={"n_regions": len(regions)})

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
