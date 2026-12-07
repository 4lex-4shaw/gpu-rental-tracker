"""Config-driven row scanner for pricing pages rendered to text lines."""
from __future__ import annotations
import re
from bs4 import BeautifulSoup
from core import GPU_ALIAS_RX

PRICE_RX = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]+)?)")

def html_to_lines(html: str) -> list[str]:
    s = BeautifulSoup(html, "lxml")
    for t in s(["script", "style", "noscript", "svg"]):
        t.decompose()
    return [l.strip() for l in s.get_text("\n").splitlines() if l.strip()]

def text_to_lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if l.strip()]

def merge_tokens(lines):
    out, i = [], 0
    while i < len(lines):
        t = lines[i]
        if t in ("$", "US$") and i + 1 < len(lines) and re.match(r"^[0-9][0-9,]*\.?[0-9]*$", lines[i + 1]):
            num = lines[i + 1]; j = i + 2
            # Modal-style split digits: "$ | 0.001972 | 0 | . | 0" -> keep first numeric
            out.append("$" + num); i = j; continue
        out.append(t); i += 1
    return out

def scan(lines, cfg):
    """Yield dicts: gpu_raw, price, unit, price_type, tier, gpus, row."""
    toks = merge_tokens(lines)
    sections = [(re.compile(rx, re.I), pt, cols, tier) for rx, pt, cols, tier in cfg.get("sections", [])]
    cur = cfg.get("start", ("on_demand", None, ""))
    max_t = cfg.get("max_tokens", 12)
    name_rx = re.compile(cfg["name_rx"], re.I) if cfg.get("name_rx") else GPU_ALIAS_RX
    stop_rx = re.compile(cfg.get("stop_rx", r"^$a"), re.I)
    skip_row = re.compile(cfg["skip_row_rx"], re.I) if cfg.get("skip_row_rx") else None
    results = []
    i = 0
    while i < len(toks):
        t = toks[i]
        for rx, pt, cols, tier in sections:
            if rx.search(t) and len(t) < 120:
                cur = (pt, cols, tier)
        if name_rx.search(t) and len(t) < cfg.get("max_name_len", 70) and not PRICE_RX.search(t) or (name_rx.search(t) and cfg.get("price_in_name")):
            row = [t]; j = i + 1
            while j < len(toks) and len(row) < max_t:
                if name_rx.search(toks[j]) and len(toks[j]) < cfg.get("max_name_len", 70) and not cfg.get("price_in_name"):
                    break
                if stop_rx.search(toks[j]):
                    break
                if any(rx.search(toks[j]) and len(toks[j]) < 120 for rx, *_ in sections):
                    break
                row.append(toks[j]); j += 1
            rowtxt = " | ".join(row)
            ext = [x for x in row[1:4] if re.match(r"^(PCIe|SXM\d?|NVL|NVLink|HGX|\d+\s?GB|\d+GB)$", x, re.I)]
            gname = " ".join([t] + ext)
            for k_, v_ in (cfg.get("alias") or {}).items():
                if t.strip() == k_: gname = v_
            if skip_row and skip_row.search(rowtxt):
                i = j if j > i + 1 else i + 1; continue
            prices = []
            for k, tok in enumerate(row):
                for m in PRICE_RX.finditer(tok):
                    ctxt = " ".join(row[k:k + 3]).lower()
                    unit = "gpu_hr"
                    if re.search(r"/\s*sec|per sec|/s\b", ctxt): unit = "sec"
                    if re.search(r"/\s*mo\b|/\s*month|per month|monthly", ctxt) and not re.search(r"/\s*h(ou)?r", tok.lower()): unit = "month"
                    prices.append((m.group(1).replace(",", ""), unit, tok))
            pt, cols, tier = cur
            gpus = 1
            if cfg.get("count") == "first_int":
                for tok in row[1:]:
                    mm = re.match(r"^(\d{1,2})(\^\d)?$", tok)
                    if mm: gpus = int(mm.group(1)); break
            elif cfg.get("count") == "xprefix":
                mm = re.search(r"(\d{1,2})\s*[x×]\s*(?:NVIDIA|Nvidia|GB|B|H|A|L|RTX)", rowtxt)
                gpus = int(mm.group(1)) if mm else 1
            prices = [p for p in prices if p[1] != "month"]
            if cols:
                for (val, unit, tok), ptype in zip(prices, cols):
                    if ptype:
                        results.append(dict(gpu_raw=gname, price=val, unit=unit, price_type=ptype, tier=tier, gpus=gpus, row=rowtxt))
            elif prices:
                val, unit, tok = prices[0]
                results.append(dict(gpu_raw=gname, price=val, unit=unit, price_type=pt, tier=tier, gpus=gpus, row=rowtxt))
            i = j if j > i + 1 else i + 1
            continue
        i += 1
    return results
