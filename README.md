# GPU rental price tracker

Collects public list and index prices for cloud GPU rentals and normalizes them to **USD per GPU-hour**. Plain Python, no API keys, no LLM. Data is **append-only**: every collection writes new raw files and a new parquet part; history is never overwritten.

The collected series and reports stay on the machine that runs the tracker and are not in this repository.

Companion repo for transaction-side signals (occupancy, inferred fills, on-chain leases): [gpu-transaction-proxy](https://github.com/4lex-4shaw/gpu-transaction-proxy).

## What it tracks

Chip types include H100 (SXM / PCIe / NVL), H200, B200, B300, GB200, GB300, A100, and other NVIDIA data-center and pro GPUs as they appear on source pages.

About 42 sources, covering:

- **Hyperscalers** — AWS on-demand and spot, Azure retail prices (including spot and reservations), GCP spot (us-central1), Oracle OCI, AWS Capacity Blocks
- **Neoclouds** — CoreWeave, Lambda, Crusoe, Nebius (pricing page plus its live spot-price API), Together AI (including preemptible), Hyperbolic, DigitalOcean / Paperspace, Hyperstack, Verda, Denvr, Thunder Compute, Jarvislabs, Voltage Park, Latitude.sh, and others
- **Marketplaces** — Vast.ai, RunPod, Spheron (on-demand and spot), Akash, Salad, TensorDock (retired; see below)
- **Aggregators and indices** — Shadeform (including spot listings), Prime Intellect, Ornn, Silicon Data (headline, 30-day daily table, regional table; H100/H200/B200/B300/A100/MI300X), GPU Economy, computeprices, SemiAnalysis, getdeploying
- **Serverless** — Modal, Replicate, Baseten, fal.ai
- **FX** — ECB reference rates (with Frankfurter fallbacks) for non-USD quotes

Sources that are not collected by design (key-gated, quote-only, or stale) are listed in `collectors/registry.py` under `PENDING`.

## Setup

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

Headless sources (Vultr, Latitude.sh, getdeploying) need Google Chrome on `PATH`. Playwright uses the system browser (`channel="chrome"`); no Playwright browser download is required.

## Run

```bash
# Daily collection (idempotent: sources already ok today in America/New_York are skipped)
.venv/bin/python run_collect.py
.venv/bin/python run_collect.py --force            # re-run even if already ok today
.venv/bin/python run_collect.py --only vast runpod

# Self-heal + collect if due (after 06:00 America/New_York).
# The bundled guard.sh uses ROOT=/workspace/nvda; edit that path if you install elsewhere.
./guard.sh --collect-if-due

# Daily report: reports/daily/YYYY-MM-DD.md plus a chart PNG (re-runs write _v1, _v2, …)
.venv/bin/python report.py --day
.venv/bin/python report.py --day YYYY-MM-DD

# Weekly report
.venv/bin/python report.py
.venv/bin/python report.py --week YYYY-Www

# Freshness / repair queue (exits 1 if anything is broken or stale > 72h)
.venv/bin/python status.py

# After a parser fix, bump core.PARSER_VERSION and replay stored raw files (no network)
.venv/bin/python reparse.py --since YYYY-MM-DD --sources ...
```

`NVDA_DATA` and `NVDA_REPORTS` can point the writers and `report.py` at alternate folders.

## Append-only storage

Nothing under `data/` or `reports/` is edited or deleted.

- Raw responses: `data/raw/<source>/<YYYY-MM-DD>/<HHMMSSZ>_<sha10>.<ext>.gz`. A name collision gets a `_N` suffix.
- Normalized rows: `data/obs/date=<YYYY-MM-DD>/<source>_<HHMMSSZ>.parquet`. Each run writes a new part file.
- Run log: `data/runs/runs.csv` (append-only).
- Parser fixes re-parse stored raw files with a bumped `core.PARSER_VERSION` and append new rows. `report.py` uses the max `parser_version` per raw file; old rows stay.
- Rows that fail sanity bounds are kept with `sanity_ok=False` and excluded from the stats.

Keep these directories locally so the time series get longer over time.

## Normalization

`usd_per_gpu_hr` = price / GPUs per instance. Per-second prices are multiplied by 3600, per-minute by 60. Azure reservations are divided by (8760 × years × GPUs). Non-USD prices use ECB daily FX.

The report takes the median per provider first, then the median across providers (one vote each). Shadeform rows for clouds that are also scraped directly are dropped to avoid double-counting.

## Spot vs bid

- **Spot** (`price_type` `spot` or `preemptible`) means a provider's own interruptible list price: AWS, Azure, GCP, CoreWeave, Nebius (live API), Together AI, Jarvislabs, Verda, DigitalOcean, Hyperstack, Spheron, and Shadeform spot listings.
  - Prime Intellect (`prime_intellect`, API key `PRIME_INTELLECT_API_KEY` from the environment or `.env`): GPU-sandbox spot and on-demand prices come from the official docs table (`docs.primeintellect.ai/sandboxes/gpus.md`, fetched each run), because the authenticated `GET /api/v1/sandbox/gpu-availability?spot=true|false` returns availability booleans only; those are stored per row in `stock_status`/`extra.available`. Hosted Training on-demand rates and availability come live from `GET /api/v1/training/available-fft-models` (tier `hosted_training`).
  - AWS spot (`aws_spot`) comes from the public Vantage feed `instances.vantage.sh/instances.json` since 2026-12-17: `spot_min` (cheapest AZ in the region) per instance divided by GPU count, US regions only (us-east-1, us-east-2, us-west-1, us-west-2); `spot_max` and on-demand are kept in `extra`. Only the mapped GPU instance rows are archived. The earlier feed (`spot.js`) had been frozen since 2024-05-13; its rows are ignored in reports on days that also have Vantage rows.
- **Bid** (`interruptible_bid`) is the Vast.ai interruptible minimum bid. It is a floor to bid against, not a clearing price, so the reports show it in its own column.
- Excluded from the Spot median:
  - Azure "Spot" meters priced exactly at on-demand for the same SKU and region (tier `spot_eq_ondemand`)
  - Nebius pricing-page "from $0.79" floors (stored as `spot_floor`)
  - Shadeform spot listings with no available region
- The daily table shows `Spot (n)`, where n is the number of providers. A `†` marks n < 3.
- Instance-priced spot (GCP machine types, Shadeform 8-GPU listings, Azure VMs) is divided by GPUs per instance like everything else.

## Known-broken sources

These still appear in the source list so a failed fetch is logged, but they are currently expected to fail:

- **Akash** (`console-api.akash.network`) — HTTP 403
- **Vultr** — pricing page is blocked or unreliable without a successful headless render
- **TensorDock** — marketplace has shut down and redirects to Lightning AI; the HTML collector cannot be repaired

## Layout

- `run_collect.py` — daily runner (file lock, parallel JSON/HTML, sequential headless)
- `collectors/api.py` — JSON/API sources
- `collectors/html.py` — config-driven HTML scanner, custom parsers, and index pages
- `collectors/registry.py` — source list plus `PENDING`
- `core.py` — GPU canonicalization, sanity bounds, USD/GPU-hour normalization, append-only writers
- `browser.py` — headless system Chrome via Playwright
- `report.py` — daily and weekly Markdown plus chart
- `status.py` — freshness check
- `guard.sh` — venv self-heal, cron, collect-if-due
- `reparse.py` — replay stored raw files (no network)
- `venv_bootstrap.py` — recreate `.venv` from `requirements.txt` when it is missing
- `urls.txt` — public pricing and API URLs used during research
