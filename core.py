"""Core: append-only raw/obs storage, GPU canonicalization, normalization. Stdlib + pandas/pyarrow."""
from __future__ import annotations
import csv, gzip, hashlib, json, os, re, time, uuid, datetime as dt
from pathlib import Path
import requests
from urllib3.util import Timeout as _Urllib3Timeout

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("NVDA_DATA", str(ROOT / "data")))
RAW, OBS, RUNS = DATA / "raw", DATA / "obs", DATA / "runs"
PARSER_VERSION = "4"   # v4 (2026-12-17): nebius_spot maps GPU from platform id (H100 NVLink title is SXM, not NVL). v3 (2026-12-17): true spot/preemptible fixes (Nebius floor -> spot_floor, Together preemptible, Jarvislabs spot, Shadeform spot, Silicon Data history/regional). v2 v2 (2026-10-16): B300/GB300 first-class (aliases, rack/NVL72 per-GPU, AWS B300 bounds, CoreWeave spot, computeprices B300)
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"

# Per-request timeouts so one stalled source (e.g. Cloudflare drip) cannot hang a run.
# connect/read are per-phase; total caps the whole attempt (urllib3).
HTTP_CONNECT_TIMEOUT = 30
HTTP_READ_TIMEOUT = 30
HTTP_TOTAL_TIMEOUT = 60          # seconds per attempt
HTTP_TIMEOUT = _Urllib3Timeout(connect=HTTP_CONNECT_TIMEOUT, read=HTTP_READ_TIMEOUT, total=HTTP_TOTAL_TIMEOUT)
BROWSER_HARD_TIMEOUT_S = 90      # wall-clock cap for headless render (goto + wait + extract)
BROWSER_GOTO_TIMEOUT_MS = 30000

# ---------- GPU canonicalization ----------
_GPU_RULES = [
    (r"\bMIG\b|\d+\s*GB\s*MIG|MIG\s*\d", None),               # skip MIG slices
    (r"GB\s?300|Blackwell\s?Ultra.{0,20}(NVL\s?72|NVL\s?36|Superchip|Grace)|p6e-gb300", "GB300"),
    (r"GB\s?200|p6e-gb200", "GB200"),
    (r"B300|Blackwell\s?Ultra", "B300"),      # HGX B300, B300 SXM6 AC, p6-b300, B300x8, 8B300.240V, Blackwell Ultra
    (r"B200", "B200"),
    (r"GH200", "GH200"),
    (r"H200", "H200"),
    (r"H100.{0,12}NVL|H100NVL", "H100_NVL"),
    (r"H100.{0,12}PCI[Ee]|H100[-_ ]?PCIE", "H100_PCIe"),
    (r"H100", "H100_SXM"),
    (r"A100.{0,20}40\s*G|A100[-_ ]?40", "A100_40G"),
    (r"A100.{0,20}PCI[Ee]", "A100_80G_PCIe"),
    (r"A100", "A100_80G_SXM"),
    (r"L40S", "L40S"), (r"\bL40\b", "L40"), (r"\bL4\b", "L4"),
    (r"RTX\s*PRO\s*6000|RTX\s*Pro\s*6000|PRO6000|Pro 6000", "RTX_PRO_6000_BW"),
    (r"RTX\s*6000\s*Ada|6000ADA|RTX6000ADA", "RTX_6000_Ada"),
    (r"\bA6000\b|RTX\s*A6000|RTXA6000", "A6000"),
    (r"5090", "RTX_5090"), (r"4090", "RTX_4090"), (r"3090", "RTX_3090"),
    (r"\bA10G?\b", "A10"), (r"\bT4\b", "T4"), (r"V100", "V100"),
    (r"MI355", "MI355X"), (r"MI350", "MI350X"), (r"MI325", "MI325X"), (r"MI300", "MI300X"),
]
_GPU_RX = [(re.compile(p, re.I), c) for p, c in _GPU_RULES]
GPU_ALIAS_RX = re.compile(r"(GB ?[23]00|Blackwell ?Ultra|\bB[23]00\b|HGX ?B[23]00|B[23]00 ?SXM|GH200|H200|H100|A100|L40S|\bL40\b|RTX ?PRO ?6000|Pro 6000|RTX ?6000 ?Ada|\bA6000\b|RTX ?[345]090|\bMI3[025]5?X?\b)", re.I)

def canon_gpu(raw: str):
    s = raw or ""
    for rx, c in _GPU_RX:
        if rx.search(s):
            return c
    return "UNMAPPED"

BOUNDS = {  # plausible USD/GPU-hr for list prices; spot/bid allowed down to 40% of min
    "GB300": (2, 45), "GB200": (1.5, 30), "B300": (1.5, 40), "B200": (1, 22), "H200": (0.7, 15),
    "H100_SXM": (0.4, 14), "H100_PCIe": (0.4, 12), "H100_NVL": (0.4, 12), "GH200": (0.5, 10),
    "A100_80G_SXM": (0.2, 7), "A100_80G_PCIe": (0.2, 7), "A100_40G": (0.15, 6), "L40S": (0.2, 4),
    "L40": (0.15, 4), "L4": (0.08, 2), "RTX_PRO_6000_BW": (0.2, 6), "RTX_6000_Ada": (0.15, 3.5),
    "A6000": (0.08, 2.5), "RTX_5090": (0.08, 2.5), "RTX_4090": (0.05, 2), "RTX_3090": (0.03, 1.2),
    "A10": (0.08, 3), "T4": (0.04, 1.5), "V100": (0.05, 4), "MI300X": (0.4, 10), "MI325X": (0.5, 12),
    "MI350X": (0.6, 15), "MI355X": (0.6, 15),
}
ON_DEMANDISH = {"on_demand", "serverless_per_sec", "capacity_block"}

def in_bounds(gpu, price, ptype):
    b = BOUNDS.get(gpu)
    if not b or price is None:
        return False
    lo, hi = b
    if ptype in ("spot", "interruptible_bid", "index_settle", "index_composite", "median_aggregate", "cheapest_aggregate"):
        lo *= 0.4
    if ptype.startswith("reserved"):
        lo *= 0.6
    return lo <= price <= hi

# ---------- FX ----------
_FX = None
FX_SOURCE = None

def set_fx(table: dict, source: str = "ecb_eurofxref"):
    global _FX, FX_SOURCE
    _FX, FX_SOURCE = table, source

def parse_frankfurter(j: dict) -> dict:
    """frankfurter JSON (base EUR) -> USD per 1 unit of ccy, same shape as parse_ecb."""
    rates = j["rates"]; usd = float(rates["USD"])
    out = {"EUR": usd}
    for c, v in rates.items():
        out[c] = usd / float(v)
    out["USD"] = 1.0
    return out

def fx_to_usd(ccy: str):
    """USD per 1 unit of ccy, from ECB daily reference rates (loaded by the ecb_fx collector)."""
    global _FX
    if ccy in (None, "", "USD"):
        return 1.0
    if _FX is None:
        try:
            t = requests.get("https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml", timeout=(6, 15)).text
            set_fx(parse_ecb(t))
        except Exception:
            try:
                j = requests.get("https://api.frankfurter.app/latest?from=EUR", timeout=(6, 15)).json()
                set_fx(parse_frankfurter(j), source="frankfurter.app")
            except Exception:
                _FX = {}
    return _FX.get(ccy)

def parse_ecb(text: str) -> dict:
    usd = float(re.search(r"currency='USD' rate='([0-9.]+)'", text).group(1))
    out = {"EUR": usd}
    for c, v in re.findall(r"currency='([A-Z]{3})' rate='([0-9.]+)'", text):
        out[c] = usd / float(v)
    return out

# ---------- Context: every HTTP response is archived immutably ----------
class Ctx:
    def __init__(self, source: str, run_id: str, collected_at: dt.datetime):
        self.source, self.run_id, self.collected_at = source, run_id, collected_at
        self.s = requests.Session(); self.s.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        self.raw_refs: list[str] = []
        self.rows: list[dict] = []
        self.dropped = 0

    def _archive(self, content: bytes, ext: str, source=None) -> str:
        src = source or self.source
        day = self.collected_at.strftime("%Y-%m-%d")
        d = RAW / src / day; d.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256(content).hexdigest()[:10]
        base = f"{self.collected_at.strftime('%H%M%SZ')}_{h}"
        p = d / f"{base}.{ext}.gz"; i = 1
        while p.exists():                       # never overwrite
            p = d / f"{base}_{i}.{ext}.gz"; i += 1
        with gzip.open(p, "wb") as f:
            f.write(content)
        ref = str(p.relative_to(DATA.parent)) if DATA.parent in p.parents else str(p); self.raw_refs.append(ref); return ref

    def get(self, url, method="GET", ext=None, source=None, timeout=None, retries=3, **kw):
        """HTTP fetch with connect/read/total timeouts. On final failure raises (logged as error by runner)."""
        if timeout is None:
            timeout = HTTP_TIMEOUT
        last = None
        for a in range(retries):
            try:
                r = self.s.request(method, url, timeout=timeout, **kw)
                ctype = r.headers.get("content-type", "")
                e = ext or ("json" if "json" in ctype else "html" if "html" in ctype else "txt")
                if r.status_code >= 400:   # archive error bodies under a distinct ext so replays never parse them as data
                    e = f"http{r.status_code}.txt"
                r.raw_ref = self._archive(r.content, e, source)
                if r.status_code >= 400:
                    if r.status_code == 429:
                        ra = r.headers.get("Retry-After", "")
                        wait = float(ra) if ra.replace(".", "", 1).isdigit() else 5 * 2 ** a
                        last = RuntimeError(f"HTTP 429 {url}")
                        if a + 1 < retries: time.sleep(min(wait, 60))
                        continue
                    raise RuntimeError(f"HTTP {r.status_code} {url}")
                return r
            except Exception as ex:
                last = ex
                if a + 1 < retries:
                    time.sleep(2 * (a + 1))
        raise last

    def render(self, url, wait_ms=4000, hard_timeout_s=None):
        """Headless render with a hard wall-clock cap; timeout raises like any other failed fetch."""
        from browser import render_text
        hard = BROWSER_HARD_TIMEOUT_S if hard_timeout_s is None else hard_timeout_s
        html, text = render_text(url, wait_ms=wait_ms, hard_timeout_s=hard, goto_timeout_ms=BROWSER_GOTO_TIMEOUT_MS)
        self._archive(html.encode(), "html")
        ref = self._archive(text.encode(), "txt")
        return text, ref

    def add(self, *, gpu_raw, price, unit="gpu_hr", gpus=1, price_type="on_demand", region="", currency="USD",
            provider=None, segment="neocloud", sku="", raw_ref="", available=None, stock=None, tier="",
            as_of=None, url="", extra=None):
        """unit: gpu_hr | instance_hr | gpu_sec | instance_sec | node_hr | rack_hr | term_total_hours:<h>"""
        try:
            price = float(str(price).replace(",", "").replace("$", ""))
        except Exception:
            self.dropped += 1; return
        gpu = canon_gpu(gpu_raw)
        if gpu is None:
            return
        fx = fx_to_usd(currency)
        if fx is None:
            self.dropped += 1; return
        if currency not in (None, "", "USD"):
            extra = dict(extra or {}, fx_source=FX_SOURCE)
        g = max(float(gpus or 1), 1.0)
        # Rack-scale listings (GB200/GB300 NVL72/NVL36) quoted per rack: divide by GPUs in the rack.
        if gpu in ("GB300", "GB200") and unit in ("instance_hr", "node_hr", "gpu_hr", "rack_hr"):
            mrack = re.search(r"NVL\s?(72|36)", f"{gpu_raw} {sku}", re.I)
            hi = BOUNDS[gpu][1]
            if unit == "rack_hr" or (mrack and price / g > hi and price / int(mrack.group(1)) <= hi):
                g = float(int(mrack.group(1)) if mrack else (gpus if gpus and gpus > 1 else 72)); unit = "instance_hr"
                extra = dict(extra or {}, rack_priced=True)
        per = price
        if unit == "instance_hr": per = price / g
        elif unit == "gpu_sec": per = price * 3600
        elif unit == "instance_sec": per = price * 3600 / g
        elif unit == "node_hr": per = price / g
        elif unit.startswith("term_total_hours:"): per = price / float(unit.split(":")[1]) / g
        usd = round(per * fx, 5)
        ok = gpu != "UNMAPPED" and in_bounds(gpu, usd, price_type)
        row = dict(obs_id=uuid.uuid4().hex, run_id=self.run_id, collected_at_utc=self.collected_at.isoformat(),
                   source=self.source, provider=provider or self.source, segment=segment, sku_raw=str(sku or gpu_raw)[:160],
                   gpu_raw=str(gpu_raw)[:120], gpu_model=gpu, gpus_per_instance=g, region_raw=str(region or ""), region_norm=norm_region(region),
                   price_type=price_type, tier=tier, price_raw=price, currency=currency or "USD", price_unit_raw=unit,
                   fx_rate=fx, usd_per_gpu_hr=usd, available_qty=available, stock_status=stock, as_of=as_of,
                   url=url, raw_file_ref=raw_ref or (self.raw_refs[-1] if self.raw_refs else ""),
                   parser_version=PARSER_VERSION, sanity_ok=bool(ok), extra=json.dumps(extra) if extra else None)
        self.rows.append(row)

def norm_region(r: str) -> str:
    s = (r or "").lower()
    if not s: return ""
    if re.search(r"us|virginia|ohio|oregon|california|texas|dallas|atlanta|chicago|new york|seattle|utah|arizona|washington|iowa|nevada|north america|united states|central|east|west", s) and not re.search(r"europe|eu-|asia|ap-|australia|japan|korea|india|brazil|canada", s):
        return "us"
    if re.search(r"canada|ca-", s): return "ca"
    if re.search(r"eu|europe|germany|france|uk|london|frankfurt|paris|amsterdam|netherlands|sweden|stockholm|norway|finland|ireland|poland|spain|italy|iceland|switzerland|milan|zurich|madrid|warsaw|par-|ams-|waw-|nl-|se-|fr-|de-", s): return "eu"
    if re.search(r"asia|ap-|japan|tokyo|korea|seoul|singapore|india|mumbai|hyderabad|jakarta|sydney|australia|hong kong|taiwan|osaka|melbourne", s): return "apac"
    if re.search(r"brazil|sa-|chile|mexico|south america", s): return "latam"
    if re.search(r"middle east|uae|israel|me-|il-|qatar|saudi|africa|af-", s): return "mea"
    return "other"

# ---------- append-only writers ----------
OBS_COLS = None
def write_obs(rows: list[dict], source: str, collected_at: dt.datetime) -> str | None:
    if not rows: return None
    import pandas as pd
    d = OBS / f"date={collected_at.strftime('%Y-%m-%d')}"; d.mkdir(parents=True, exist_ok=True)
    p = d / f"{source}_{collected_at.strftime('%H%M%SZ')}.parquet"; i = 1
    while p.exists():
        p = d / f"{source}_{collected_at.strftime('%H%M%SZ')}_{i}.parquet"; i += 1
    df = pd.DataFrame(rows)
    for c in ("available_qty",): df[c] = pd.to_numeric(df[c], errors="coerce")
    for c in ("stock_status", "as_of", "extra", "tier", "url"): df[c] = df[c].astype("string")
    tmp = p.with_suffix(".tmp"); df.to_parquet(tmp, index=False); os.replace(tmp, p)
    return str(p)

RUN_FIELDS = ["run_id", "collected_at_utc", "source", "status", "rows", "rows_sane", "dropped", "elapsed_s", "obs_file", "raw_files", "error"]
def log_run(rec: dict):
    RUNS.mkdir(parents=True, exist_ok=True); p = RUNS / "runs.csv"; new = not p.exists()
    with open(p, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=RUN_FIELDS)
        if new: w.writeheader()
        w.writerow({k: rec.get(k, "") for k in RUN_FIELDS})
