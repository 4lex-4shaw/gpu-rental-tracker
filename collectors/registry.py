from collectors import api, html

def _cfg(name):
    return lambda ctx: html.run_config(ctx, name)

# order: fx first. (name, fn, kind)
SOURCES = [("ecb_fx", api.ecb_fx, "api")]
SOURCES += [(n, getattr(api, n), "api") for n in ["aws_ondemand", "aws_spot", "azure", "oci", "vast", "runpod", "akash", "shadeform", "gpueconomy", "nebius_spot", "hyperbolic"]]
SOURCES += [(n, getattr(html, n), "index_html") for n in ["ornn", "silicondata", "computeprices", "gcp_spot", "spheron"]]
SOURCES += [(n, _cfg(n), "headless" if c.get("mode") == "headless" else "html") for n, c in html.CONFIGS.items()]

# Not collected (need login/key or quote-only/stale). Kept for reporting.
PENDING = {
    "gcp_billing_api": "needs free GCP API key (Cloud Billing Catalog); HTML GPU-component page collected via headless as 'gcp'",
    "sfcompute_orderbook": "needs SF Compute Bearer token",
    "primeintellect_api": "needs API key (homepage 'from' prices collected as primeintellect_html)",
    "ornn_api": "needs key; free HTML pages collected as 'ornn'",
    "silicondata_api": "paid; latest HTML reading collected",
    "lambda_api": "needs key; HTML collected",
    "tensordock_api": "needs key; marketplace HTML 'from' prices collected",
    "aws_capacity_blocks_api": "needs AWS account; HTML collected as 'awscb'",
    "fluidstack": "quote-only (no public pricing page)",
    "nscale": "quote-only (no public pricing page)",
    "gputracker_dev": "public JSON but stale since 2026-04-19; excluded",
    "cudo": "pricing page now 'Quote on request' for all GPUs (quote-only)",
    "ori": "ori.co/pricing now redirects to Radiant (Brookfield) marketing; no public prices",
    "massedcompute": "403 to both curl and headless Chrome (bot-blocked); covered indirectly via Shadeform:massedcompute rows",
    "gcp_html": "GPU pricing page renders no price text even headless (tabbed/iframe tables); use Billing Catalog API once a key exists. Spot: collected as 'gcp_spot' (us-central1 table on spot-vms/pricing)",
    "gcp_spot_other_regions": "spot-vms/pricing embeds 40 more region tables in JSON, but their region order can't be verified; only the rendered default (us-central1) is stored",
    "hyperbolic_spot": "rental-options lists spot capacity (spotAvailable) but no spot price; /v2/spot/rental-options 404",
    "runpod_spot": "RunPod API spot fields are null for all GPUs",
}
DEFERRED = {}  # filled at runtime when a headless source can't render
