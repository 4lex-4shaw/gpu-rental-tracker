"""HTML collectors: config-driven scanner (static or headless) + custom index parsers."""
from __future__ import annotations
import re
from generic_html import html_to_lines, text_to_lines, scan, merge_tokens, PRICE_RX

# name -> config. mode: static | headless
CONFIGS = {
 "coreweave": dict(url="https://www.coreweave.com/pricing", segment="neocloud", provider="CoreWeave", unit="instance_hr", count="first_int",
                   start=("on_demand", None, ""), max_tokens=7, skip_row_rx=r"On-Demand Price:|Spot Price:|Contact sales", region="us", post="coreweave_spot"),
 "lambda": dict(url="https://lambda.ai/pricing", segment="neocloud", provider="Lambda", name_rx=r"^NVIDIA (B200|H100|A100|GH200|A6000|A10|H200|B300)",
                sections=[(r"NVIDIA HGX B200 systems|NVIDIA H100 systems", "reserved_1m", None, "1cc_cluster"), (r"^Instances pricing$", "on_demand", None, "instance")],
                max_tokens=7, skip_row_rx=r"weeks|year", region="us"),
 "crusoe": dict(url="https://www.crusoe.ai/cloud/pricing", segment="neocloud", provider="Crusoe",
                sections=[(r"^GPU model$", "on_demand", ["on_demand", "spot"], ""), (r"Tailored|^Price per hour$", "reserved_term", None, "tailored")],
                max_tokens=6, region="us"),
 "nebius": dict(url="https://nebius.com/prices", segment="neocloud", provider="Nebius",
                sections=[(r"GPU-hour \(Effective", "on_demand", ["superseded_list", "on_demand"], "effective_2026-10-01"), (r"Spot price, GPU-hour|Preemptible", "spot_floor", ["spot_floor", "on_demand"], "pricing_page")],
                max_tokens=6, skip_row_rx=r"with Intel CPU", region="us/eu"),
 "together": dict(url="https://www.together.ai/pricing", segment="neocloud", provider="Together AI", name_rx=r"^(HGX [HB][123]00|GB[23]00 NVL72)$",
                  sections=[(r"^Dedicated Inference$", "on_demand", None, "dedicated_inference"), (r"^GPU Clusters$", "on_demand", None, "gpu_cluster"),
                            (r"^Preemptible Compute$", "on_demand", ["spot", "on_demand", "reserved_1m", "reserved_3m", "reserved_6m", "reserved_6m_plus"], "gpu_cluster_full"),
                    # 2026-11-13 layout: "Hardware | Preemptible | ON-Demand | Reserved (3-30d | 31-90d | 91+d)"; capacity cells read "Checking…"
                    (r"^Preemptible$", "spot", ["spot", "on_demand", "reserved_1m", "reserved_3m"], "gpu_cluster")],
                  max_tokens=7, region="us"),
 "digitalocean": dict(url="https://www.digitalocean.com/pricing/gpu-droplets", segment="neocloud", provider="DigitalOcean",
                      name_rx=r"^NVIDIA (HGX )?(H100|H200|B300|L40S|RTX)", sections=[(r"12 Month Reserved", "reserved_1y", None, ""), (r"^Spot Plans", "spot", None, ""), (r"On-Demand Plans|GPU Droplets pricing", "on_demand", None, "")],
                      max_tokens=4, region="us"),
 "hyperstack": dict(url="https://www.hyperstack.cloud/gpu-pricing", segment="neocloud", provider="Hyperstack", name_rx=r"^NVIDIA ",
                    sections=[(r"^On-Demand GPU$", "on_demand", None, ""), (r"^Reserve$|Reserved", "reserved_1y", None, ""), (r"^Spot VM$", "spot", None, "")],
                    start=("on_demand", None, "nav"), max_tokens=6, region="eu/us", join_prefix="NVIDIA",
                    alias={"NVIDIA H100": "H100 PCIe", "NVIDIA A100": "A100 80GB PCIe"}),
 "verda": dict(url="https://verda.com/pricing", segment="neocloud", provider="Verda", name_rx=r"^\d+x (GB|B|H|A|L|RTX)",
               sections=[(r"^Spot price$", "on_demand", ["on_demand", "spot"], "")], count="xprefix", unit="instance_hr", max_tokens=6, region="eu"),
 "denvr": dict(url="https://www.denvr.com/pricing", segment="neocloud", provider="Denvr", name_rx=r"^NVIDIA (H200|H100|A100|GH200|B200)",
               max_tokens=9, skip_row_rx=r"MIG", region="us"),
 "thunder": dict(url="https://www.thundercompute.com/pricing", segment="neocloud", provider="Thunder Compute", name_rx=r"^(H100 SXM|A100 80GB|RTX A6000|L40)$",
                 sections=[(r"^Price$", "on_demand", None, "")], start=(None, None, ""), max_tokens=3, region="us"),
 "jarvislabs": dict(url="https://jarvislabs.ai/pricing", segment="neocloud", provider="Jarvislabs", name_rx=r"^NVIDIA (H200|H100|RTX Pro 6000|A100|L4)",
                    max_tokens=12, start=("on_demand", ["on_demand", "spot"], ""), spot_below_od=True, spot_marker="%", region="in/eu"),
 "modal": dict(url="https://modal.com/pricing", segment="serverless", provider="Modal", name_rx=r"^Nvidia ", unit="gpu_sec",
               price_type="serverless_per_sec", max_tokens=3, region="us"),
 "replicate": dict(url="https://replicate.com/pricing", segment="serverless", provider="Replicate", name_rx=r"Nvidia (A100|H100|H200|L40S|B200|T4)", unit="instance_sec",
                   count="xprefix", price_type="serverless_per_sec", max_tokens=4, region="us"),
 "baseten": dict(url="https://www.baseten.co/pricing/", segment="serverless", provider="Baseten", name_rx=r"^(A100|H100|B200|H200|L4|T4|A10G)$",
                 unit="gpu_min", price_type="serverless_per_sec", max_tokens=4, skip_row_rx=r"MIG", region="us",
                 json_fallback="baseten"),
 "fal": dict(url="https://fal.ai/pricing", segment="serverless", provider="fal.ai", name_rx=r"^(B300|GB200|B200|H200|H100|RTX PRO 6000|A100|L40S)$",
             sections=[(r"^As low as$", "on_demand", ["serverless_per_sec", "reserved_volume"], "")], max_tokens=6, region="us"),
 "tensordock_html": dict(url="https://marketplace.tensordock.com/", segment="marketplace", provider="TensorDock", name_rx=r"^(H100 SXM5|A100 SXM4|RTX 4090|L40S|RTX 5090|A6000)$",
                         price_type="cheapest_aggregate", max_tokens=3, region="global"),
 "primeintellect_html": dict(url="https://www.primeintellect.ai/", segment="aggregator_listing", provider="Prime Intellect", name_rx=r"^(H100|H200|B200|B300|GH200|A100|RTX Pro 6000|L40S)$",
                             max_tokens=6, region="global", skip_row_rx=r"^H200 .*\| 80 GB VRAM"),
 "salad": dict(url="https://salad.com/pricing", segment="marketplace", provider="Salad", name_rx=r"^RTX (5090|4090|3090|PRO 6000|5080|4080)$",
               start=("on_demand", ["on_demand", None, None, "spot"], ""), max_tokens=7, region="global",
               tiers_note="cols: high, medium, low, batch priority; high=on_demand, batch=spot"),
 "awscb": dict(url="https://aws.amazon.com/ec2/capacityblocks/pricing/", custom="awscb"),
 "voltagepark": dict(url="https://www.voltagepark.com/pricing", custom="voltagepark"),
 "paperspace": dict(url="https://www.paperspace.com/pricing", segment="neocloud", provider="Paperspace (DO)", name_rx=r"^(H100|A100-80G|A100|A6000|RTX ?A6000)$",
                    max_tokens=3, region="us"),
 # headless
 "vultr": dict(url="https://www.vultr.com/pricing/", mode="headless", segment="neocloud", provider="Vultr", name_rx=r"NVIDIA (HGX )?(B200|H200|H100|A100|L40S|GH200|MI3)",
               max_tokens=10, region="global"),
 "latitude": dict(url="https://www.latitude.sh/pricing", mode="headless", segment="neocloud", provider="Latitude.sh", name_rx=r"x NVIDIA", count="xprefix", unit="instance_hr", max_tokens=14, region="global"),
 "getdeploying": dict(url="https://getdeploying.com/gpu-price-trends", mode="headless", custom="getdeploying"),
 "semianalysis": dict(url="https://gpu-index.semianalysis.com/", custom="semianalysis"),
}

def run_config(ctx, name):
    cfg = CONFIGS[name]
    if cfg.get("mode") == "headless":
        text, ref = ctx.render(cfg["url"]); lines = text_to_lines(text)
    else:
        r = ctx.get(cfg["url"], ext="html"); ref = r.raw_ref; lines = html_to_lines(r.text)
    if cfg.get("join_prefix"):  # 2026-12-03: hyperstack split "NVIDIA" / "H100 SXM" into separate lines
        _o, _i = [], 0
        while _i < len(lines):
            if lines[_i].strip() == cfg["join_prefix"] and _i + 1 < len(lines):
                _o.append(cfg["join_prefix"] + " " + lines[_i + 1]); _i += 2
            else:
                _o.append(lines[_i]); _i += 1
        lines = _o
    if cfg.get("json_fallback") and cfg.get("mode") != "headless" and not list(scan(lines, cfg)):
        return JSONFB[cfg["json_fallback"]](ctx, r.text, ref, cfg)
    if cfg.get("custom"):
        return CUSTOM[cfg["custom"]](ctx, lines, ref, cfg)
    if cfg.get("post"):
        POST[cfg["post"]](ctx, lines, ref, cfg)
    unit = cfg.get("unit", "gpu_hr")
    seen = set()
    rows = scan(lines, cfg)
    if cfg.get("spot_below_od"):   # v3: drop a 'spot' column value unless the same row's on-demand price is higher
        odp = {r_["row"]: float(r_["price"]) for r_ in rows if r_["price_type"] == "on_demand"}
        rows = [r_ for r_ in rows if r_["price_type"] != "spot" or (r_["row"] in odp and float(r_["price"]) < odp[r_["row"]]
                                                                   and (not cfg.get("spot_marker") or cfg["spot_marker"] in r_["row"]))]
    for row in rows:
        ptype = row["price_type"] or cfg.get("price_type")
        if ptype is None:
            continue
        if cfg.get("price_type") and row["price_type"] == "on_demand":
            ptype = cfg["price_type"]
        u = unit
        if row["unit"] == "sec" and unit == "gpu_hr": u = "gpu_sec"
        price = float(row["price"])
        if u == "gpu_min": u, price = "gpu_hr", price * 60
        key = (row["gpu_raw"], ptype, row["tier"], price)
        if key in seen: continue
        seen.add(key)
        ctx.add(gpu_raw=row["gpu_raw"], price=price, unit=u, gpus=row["gpus"], price_type=ptype, tier=row["tier"],
                provider=cfg.get("provider", name), segment=cfg.get("segment", "neocloud"), sku=row["row"][:150],
                region=cfg.get("region", ""), raw_ref=ref, url=cfg["url"])

# ---------- custom parsers ----------
def _awscb(ctx, lines, ref, cfg):
    txt = "\n".join(lines)
    gmap = {"B300": "B300", "B200": "B200", "H200": "H200", "H100": "H100 SXM", "A100": "A100 80GB"}
    toks = lines
    for i, t in enumerate(toks):
        m = re.match(r"^\$([0-9.,]+) USD \(\$([0-9.]+) USD\)$", t) or re.match(r"^\$([0-9.,]+) \(\$([0-9.]+) USD\)$", t)
        if m and i + 1 < len(toks):
            acc = re.match(r"^(\d+) x (\w+)", toks[i + 1])
            inst = toks[i - 2] if i >= 2 else ""; reg = toks[i - 1] if i >= 1 else ""
            if acc and acc.group(2) in gmap:
                g = gmap[acc.group(2)]
                if inst.startswith("u-p6e-gb200"): g = "GB200"
                if inst.startswith("u-p6e-gb300"): g = "GB300"
                if inst.startswith("p4d."): g = "A100 40GB"
                ctx.add(gpu_raw=g, price=m.group(2), price_type="capacity_block", provider="AWS", segment="hyperscaler",
                        sku=inst, region=reg, raw_ref=ref, url=cfg["url"])

def _voltagepark(ctx, lines, ref, cfg):
    t = " ".join(lines)
    m = re.search(r"rent one H100 GPU for 1 hour starting at \$([0-9.]+)", t)
    if m:
        ctx.add(gpu_raw="H100 SXM", price=m.group(1), provider="Voltage Park", segment="neocloud", sku="H100 on-demand (FAQ)", region="us", raw_ref=ref, url=cfg["url"])

def _getdeploying(ctx, lines, ref, cfg):
    # page lists models with "$x.xx /GPU/hr" medians; scan generic
    rows = scan(lines, dict(max_tokens=6))
    seen = set()
    for row in rows:
        if row["gpu_raw"] in seen or "→" in row["row"]: continue
        seen.add(row["gpu_raw"])
        ctx.add(gpu_raw=row["gpu_raw"], price=row["price"], price_type="median_aggregate", provider="getdeploying", segment="index",
                sku=row["row"][:150], region="global", raw_ref=ref, url=cfg["url"])

def _semianalysis(ctx, lines, ref, cfg):
    toks = merge_tokens(lines)
    for i, t in enumerate(toks):
        if t in ("H100", "B200", "A100", "H200", "B300", "GB200", "GB300") and i + 2 < len(toks) and re.match(r"^[A-Z][a-z]{2} \d{4}$", toks[i + 1]):
            nxt = toks[i + 2]
            m = PRICE_RX.match(nxt)
            if m:
                ctx.add(gpu_raw=t, price=m.group(1), price_type="index_composite", provider="SemiAnalysis", segment="index",
                        sku=f"SemiAnalysis spot-contract composite {t}", as_of=toks[i + 1], region="global", raw_ref=ref, url=cfg["url"])
                if i + 3 < len(toks):
                    m2 = re.match(r"^\$([0-9.]+)-([0-9.]+)$", toks[i + 3])
                    if m2:
                        mid = (float(m2.group(1)) + float(m2.group(2))) / 2
                        ctx.add(gpu_raw=t, price=mid, price_type="reserved_1y", provider="SemiAnalysis", segment="index", tier="1y_contract_mid",
                                sku=f"SemiAnalysis 1y contract range {toks[i+3]}", as_of=toks[i + 1], region="global", raw_ref=ref, url=cfg["url"])

def _coreweave_spot(ctx, lines, ref, cfg):
    """CoreWeave detail modals: 'NAME | On-Demand Price: | [$x] | / Hour | Spot Price: | $y | / Hour'. Spot is per instance."""
    toks = merge_tokens(lines); counts = {}
    for i, t in enumerate(toks[:-1]):          # instance GPU count from the main table row (first small int after the name)
        if t.startswith("NVIDIA ") and t not in counts and i + 1 < len(toks):
            mm = re.match(r"^(\d{1,2})(\^\d)?$", toks[i + 1])
            if mm: counts[t] = int(mm.group(1))
    spot = {}   # the page repeats each modal (inference-platform block first, general block last): keep the LAST
    for i, t in enumerate(toks):
        if t.startswith("NVIDIA ") and i + 1 < len(toks) and toks[i + 1] == "On-Demand Price:":
            for j in range(i + 2, min(i + 7, len(toks) - 1)):
                if toks[j] == "Spot Price:":
                    m = PRICE_RX.match(toks[j + 1])
                    if m and t in counts: spot[t] = m.group(1)
                    break
    for t, p in spot.items():
        ctx.add(gpu_raw=t, price=p, unit="instance_hr", gpus=counts[t], price_type="spot", provider="CoreWeave",
                segment="neocloud", sku=f"{t} spot (x{counts[t]})", region=cfg.get("region", ""), raw_ref=ref, url=cfg["url"])

def _baseten_json(ctx, raw, ref, cfg):
    """2026-11-03: page became JS-rendered; prices live in embedded flight JSON rows ["H100","80 GiB VRAM","$$0.10833","$$6.50"] (per-min, per-hr)."""
    seen = set()
    for g, mem, pm, ph in re.findall(r'\[\\?"([A-Z0-9 ]+?)\\?",\\?"([^"\\]*?(?:VRAM|VM))\\?",\\?"\$\$?([0-9.]+)\\?",\\?"\$\$?([0-9.]+)\\?"\]', raw):
        if not re.match(cfg["name_rx"], g) or g in seen: continue
        seen.add(g)
        ctx.add(gpu_raw=g, price=float(ph), unit="gpu_hr", price_type=cfg["price_type"], provider=cfg["provider"], segment=cfg["segment"],
                sku=f"{g} {mem} ${pm}/min (embedded JSON)", region=cfg.get("region", ""), raw_ref=ref, url=cfg["url"])

JSONFB = {"baseten": _baseten_json}

POST = {"coreweave_spot": _coreweave_spot}

CUSTOM = {"awscb": _awscb, "voltagepark": _voltagepark, "getdeploying": _getdeploying, "semianalysis": _semianalysis}

# ---------- index pages (static) ----------
def ornn(ctx):
    r = ctx.get("https://data.ornn.com/", ext="html"); lines = html_to_lines(r.text)
    seen = set()
    for i, t in enumerate(lines):
        if t in ("H100 SXM", "H200", "B200", "B300", "GB300", "A100 SXM4") and i + 3 < len(lines):
            m = PRICE_RX.match(lines[i + 1])
            if m and re.match(r"^OCPI-", lines[i + 3]) and t not in seen:
                seen.add(t)
                ctx.add(gpu_raw=t, price=m.group(1), price_type="index_settle", provider="Ornn OCPI", segment="index", sku=lines[i + 3],
                        as_of=lines[i + 2], region="global", raw_ref=r.raw_ref, url=r.url)
    # daily history tables (3 months) per market, stored raw + parsed with as_of
    for slug, g in [("h100-sxm", "H100 SXM"), ("h200", "H200"), ("b200", "B200"), ("a100-sxm4", "A100 SXM4")]:
        try:
            rr = ctx.get(f"https://data.ornn.com/markets/{slug}", ext="html", retries=2)
        except Exception:
            continue
        L = html_to_lines(rr.text); hs = set()
        for i, t in enumerate(L[:-1]):
            if re.match(r"^[A-Z][a-z]{2} \d{1,2}$", t):
                m = PRICE_RX.match(L[i + 1])
                if m and t not in hs:
                    hs.add(t)
                    ctx.add(gpu_raw=g, price=m.group(1), price_type="index_settle", tier="history", provider="Ornn OCPI", segment="index",
                            sku=f"OCPI {g} daily", as_of=t, region="global", raw_ref=rr.raw_ref, url=rr.url)

def silicondata(ctx):
    for slug, g in [("h100", "H100 SXM"), ("a100", "A100 80GB"), ("b200", "B200"), ("h200", "H200"), ("b300", "B300"), ("mi300x", "MI300X")]:
        try:
            r = ctx.get(f"https://www.silicondata.com/products/silicon-index/{slug}", ext="html", retries=2)
        except Exception:
            continue
        L = html_to_lines(r.text)
        for i, t in enumerate(L):   # headline reading (unchanged: tier "neocloud")
            if t.startswith("As of ") and i + 1 < len(L) and re.match(r"^[0-9.]+$", L[i + 1]):
                ctx.add(gpu_raw=g, price=L[i + 1], price_type="index_settle", tier="neocloud", provider="Silicon Data", segment="index",
                        sku=f"Silicon Data {slug.upper()} rental index", as_of=t[6:], region="global", raw_ref=r.raw_ref, url=r.url)
                break
        seen = set()   # v3: trailing 30-day daily table "Date | Price (USD/hr) | Nov 17, 2026 | 7.10 ..."
        for i, t in enumerate(L[:-1]):
            if re.match(r"^[A-Z][a-z]{2} \d{1,2}, \d{4}$", t) and re.match(r"^[0-9]+\.[0-9]+$", L[i + 1]) and t not in seen:
                seen.add(t)
                ctx.add(gpu_raw=g, price=L[i + 1], price_type="index_settle", tier="history", provider="Silicon Data", segment="index",
                        sku=f"Silicon Data {slug.upper()} daily", as_of=t, region="global", raw_ref=r.raw_ref, url=r.url)
        # v3: embedded "rental prices by region" table (neo-cloud vs hyperscaler averages). Kept as data only;
        # values often disagree with the headline index, so the report does not use them.
        m = re.search(r'Neo-cloud avg.{0,200}?rows\\?":(.{0,3000}?)\]\]', r.text, re.S)
        if m:
            for reg, nc, hs in re.findall(r'\[\\?"([A-Za-z][A-Za-z \-]+)\\?",\\?"\$\$?([0-9.]+)\\?",\\?"\$\$?([0-9.]+)\\?"', m.group(1) + "]]"):
                for tier, v in (("region_neocloud", nc), ("region_hyperscaler", hs)):
                    ctx.add(gpu_raw=g, price=v, price_type="index_composite", tier=f"{tier}:{reg}", provider="Silicon Data", segment="index",
                            sku=f"Silicon Data {slug.upper()} regional avg", region=reg, raw_ref=r.raw_ref, url=r.url,
                            extra={"note": "page regional table; not the headline index"})

# ---------- spot pages (static, no auth) ----------
GCP_GPU = {"Nvidia B200": "B200", "Nvidia H200": "H200", "Nvidia H100": "H100 SXM", "NVIDIA L4": "L4", "NVIDIA RTX PRO 6000": "RTX PRO 6000"}

def gcp_spot(ctx):
    """cloud.google.com/spot-vms/pricing: the static HTML carries one rendered accelerator table for the page's default
    region (asserted to be Iowa / us-central1). Prices are per whole VM per hour -> unit instance_hr, gpus from the
    'GPUs: N' component cell. Other regions live in embedded JSON whose region order can't be verified, so they're skipped."""
    from bs4 import BeautifulSoup
    r = ctx.get("https://cloud.google.com/spot-vms/pricing", ext="html", timeout=(10, 120))
    raw = r.text
    seen = set(); n_tab = 0
    for tm in re.finditer(r"<table", raw):
        t0 = tm.start(); t1 = raw.find("</table>", t0)
        seg = raw[t0:t1 + 8]
        if "Current Spot pricing" not in seg or "GPU" not in seg or not re.search(r"<p>(a[0-9]|g[0-9])-[a-z]+-", seg): continue
        sel = re.findall(r'aria-selected="true" data-value="([^"]+)"', raw[max(0, t0 - 80000):t0])
        region_label = sel[-1] if sel else ""
        mreg = re.search(r"\(([a-z]+-[a-z]+\d+)\)", region_label)
        if not mreg: continue
        region = mreg.group(1); n_tab += 1
        for tr in BeautifulSoup(seg, "lxml").find_all("tr"):
            td = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
            if len(td) < 4: continue
            mt, gname, comp, price = td[0], td[1], td[2], td[3]
            pm = re.search(r"\$([0-9][0-9,]*\.?[0-9]*)\s*/\s*1 hour", price); gm = re.search(r"GPUs?:\s*(\d+)", comp)
            if not pm or not gm or not re.match(r"^[a-z0-9]+-[a-z0-9]+-[a-z0-9]+$", mt) or (mt, region) in seen: continue
            seen.add((mt, region))
            g = GCP_GPU.get(gname)
            if gname == "Nvidia A100": g = "A100 80GB" if "ultragpu" in mt else "A100 40GB"
            if not g: continue
            n = int(gm.group(1))
            ctx.add(gpu_raw=g, price=float(pm.group(1).replace(",", "")), unit="instance_hr", gpus=n, price_type="spot", provider="GCP",
                    segment="hyperscaler", sku=f"{mt} spot ({gname} x{n})", region=region, raw_ref=r.raw_ref, url=r.url,
                    extra={"region_label": region_label})
    if not n_tab: raise RuntimeError("GCP spot accelerator table not found")

def spheron(ctx):
    """spheron.network/pricing 'Live marketplace rates': cheapest live per-GPU on-demand + spot rate per model.
    Rows: NN | model | arch | mem ... | $OD | /hr | [Spot | $SPOT | − | pct | %] | [Last known | date] | View."""
    r = ctx.get("https://spheron.network/pricing", ext="html")
    T = merge_tokens(html_to_lines(r.text))
    try: s = next(i for i, t in enumerate(T) if "Live marketplace rates" in t)
    except StopIteration: raise RuntimeError("Spheron live table not found")
    i = s
    while i < min(len(T), s + 1500):
        if re.match(r"^\d{2}$", T[i]) and i + 1 < len(T) and core_gpu(T[i + 1]):
            try: e = T.index("View", i)
            except ValueError: break
            row = T[i:e]; name = T[i + 1]
            stale = "Last known" in row
            prices = [(k, PRICE_RX.match(x)) for k, x in enumerate(row) if PRICE_RX.match(x)]
            if prices and not stale:
                od = prices[0][1].group(1)
                ctx.add(gpu_raw=name, price=od, price_type="on_demand", provider="Spheron", segment="marketplace",
                        sku=" | ".join(row)[:150], region="global", raw_ref=r.raw_ref, url=r.url)
                if "Spot" in row:
                    sk = row.index("Spot")
                    sp = [m for k, m in prices if k > sk]
                    if sp:
                        ctx.add(gpu_raw=name, price=sp[0].group(1), price_type="spot", provider="Spheron", segment="marketplace",
                                sku=" | ".join(row)[:150], region="global", raw_ref=r.raw_ref, url=r.url)
            i = e + 1; continue
        i += 1

def core_gpu(name):
    import core
    return name and core.canon_gpu(name) not in (None, "UNMAPPED") and len(name) < 30

def computeprices(ctx):
    r = ctx.get("https://computeprices.com/", ext="html"); L = merge_tokens(html_to_lines(r.text))
    for i, t in enumerate(L[:-1]):
        m = re.match(r"^(Cheapest|Median) (H100 SXM|HGX B300|B300|GB300 NVL72|GB300|B200|H200|A100 SXM|L40S|RTX 5090|RTX PRO 6000)$", t)
        if m:
            pm = PRICE_RX.match(L[i + 1])
            if pm:
                ctx.add(gpu_raw=m.group(2), price=pm.group(1), price_type="median_aggregate" if m.group(1) == "Median" else "cheapest_aggregate",
                        provider="computeprices.com", segment="index", sku=t + " " + " ".join(L[i + 2:i + 4]), region="global", raw_ref=r.raw_ref, url=r.url)
    # B300/GB300 cheapest-offer cards: 'HGX B300 | 288 | GB | $4.89 | <provider>'
    done = set()
    for i, t in enumerate(L[:-4]):
        if re.match(r"^(HGX B300|B300|GB300( NVL72)?)$", t) and L[i + 2] == "GB" and t not in done:
            pm = PRICE_RX.match(L[i + 3])
            if pm:
                done.add(t)
                ctx.add(gpu_raw=t, price=pm.group(1), price_type="cheapest_aggregate", provider="computeprices.com", segment="index",
                        sku=f"Cheapest {t} /hr · {L[i + 4]}", region="global", raw_ref=r.raw_ref, url=r.url)
