"""Safety-rail limits for the cart.

Defaults live here; the owner overrides them with the KROGER_RULES env var (JSON, e.g. in fly.toml) and
KROGER_BLOCKLIST (comma-separated). Deliberately NOT settable through any MCP tool, so the model can
never loosen its own limits.
"""
import json
import logging
import os

log = logging.getLogger("kroger.rules")

DEFAULTS: dict = {
    "max_qty_per_line": 6,        # units of one product before the line needs explicit confirmation
    "max_line_total": 30.0,       # estimated $ for one line before confirmation
    "max_basket_total": 250.0,    # estimated $ for the whole basket before confirmation
    "max_lines": 60,
    "price_spike_pct": 15.0,      # % above the last price we logged for the same UPC
    "price_spike_min_dollars": 0.50,
    "duplicate_days": 4,          # same UPC already added (and not marked checked out) within N days
    "default_lb_per_unit": 1.5,   # fallback estimated weight of one unit of a by-weight item
    "low_match_threshold": 0.5,   # share of requested words that must appear in the product name
    "high_unit_price": 25.0,      # single unit price that always needs a second look
    "basket_expiry_hours": 24,
    "price_drift_pct": 5.0,       # at commit, a price this much above what was staged forces a re-review
}


def load() -> dict:
    rules = dict(DEFAULTS)
    raw = os.environ.get("KROGER_RULES", "").strip()
    if raw:
        try:
            for k, v in json.loads(raw).items():
                if k in DEFAULTS and isinstance(v, (int, float)) and not isinstance(v, bool):
                    rules[k] = type(DEFAULTS[k])(v)
                else:
                    log.warning("ignoring unknown/invalid KROGER_RULES entry %r", k)
        except ValueError:
            log.error("KROGER_RULES is not valid JSON; using defaults")
    rules["blocklist"] = [t.strip().lower() for t in os.environ.get("KROGER_BLOCKLIST", "").split(",") if t.strip()]
    return rules
