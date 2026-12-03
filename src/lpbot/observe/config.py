"""Independent opt-in configuration, deliberately outside PaperRunner._cfg_hash."""
from copy import deepcopy
from datetime import datetime, timezone
import math
from pathlib import Path
import re

from lpbot import config

DEFAULTS = {"since": None, "history_path": "../m4/onchain_universe/discovery_history.jsonl", "top_n": 20,
            "min_streak": 12, "drop_streak": 12, "min_valid_samples": 20,
            "max_pools_per_chain": 6, "max_pools_total": 12, "scales": {"usd90": 90., "usd1000": 1000.},
            "narrow_half_width": .0005, "poll_seconds": 60, "state_seconds": 300, "risk_seconds": 3600,
            "lag_seconds": 60, "journal_checkpoint_seconds": 900,
            "public_history_blocks": {"robinhood": 2000, "bsc": 5000},
            "hyper_backfill_enabled": False, "hyper_backfill_retry_seconds": 3600,
            "max_liq_share": None, "liq_share_cap_since": None,
            "meme_since": None, "max_meme_pools_per_chain": 3, "max_meme_pools_total": 6,
            "v4_since": None, "max_v4_pools_per_chain": 3, "max_v4_pools_total": 6}


def utc_ts(value):
    if value is None:
        return None
    d = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


def narrow_widths(values):
    if not isinstance(values, dict) or not values:
        raise ValueError("observation.narrow_half_widths must be a nonempty arm-to-width mapping")
    widths = {}
    for arm, value in values.items():
        if not isinstance(arm, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", arm) or arm == "primary":
            raise ValueError("observation narrow arm names must be lowercase identifiers other than primary")
        if type(value) not in (int,float) or not math.isfinite(value) or not 0 < value < 1:
            raise ValueError("observation narrow widths must be finite and between zero and one")
        widths[arm] = float(value)
    if len(set(widths.values())) != len(widths):
        raise ValueError("observation narrow widths must be distinct")
    return dict(sorted(widths.items()))


def load(cfg_dir=None):
    folder = Path(cfg_dir) if cfg_dir else config.CONFIG_DIR
    values = config.load("observation", folder) if (folder / "observation.yaml").exists() else {}
    result = {**deepcopy(DEFAULTS), **(values or {})}
    result["since_ts"] = utc_ts(result["since"])
    if result["since_ts"] is not None:
        result["since"] = datetime.fromtimestamp(result["since_ts"], timezone.utc).isoformat().replace("+00:00", "Z")
    for name in ("top_n", "min_streak", "drop_streak", "min_valid_samples", "max_pools_per_chain", "max_pools_total",
                 "max_meme_pools_per_chain", "max_meme_pools_total", "max_v4_pools_per_chain", "max_v4_pools_total"):
        if type(result[name]) is not int or result[name] <= 0:
            raise ValueError(f"observation.{name} must be a positive integer")
    for name in ("poll_seconds", "state_seconds", "risk_seconds", "lag_seconds",
                 "journal_checkpoint_seconds", "hyper_backfill_retry_seconds"):
        value = result[name]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError(f"observation.{name} must be finite and nonnegative")
    result["narrow_half_widths"] = narrow_widths((values or {}).get("narrow_half_widths", {"ultra":result["narrow_half_width"]}))
    if min(result[n] for n in ("poll_seconds", "state_seconds", "risk_seconds",
            "journal_checkpoint_seconds", "hyper_backfill_retry_seconds")) <= 0:
        raise ValueError("observation intervals and narrow width must be positive")
    scales = result["scales"]
    if not isinstance(scales, dict) or not scales or any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in scales.values()):
        raise ValueError("observation scales must be positive finite USD amounts")
    if type(result["hyper_backfill_enabled"]) is not bool:
        raise ValueError("observation.hyper_backfill_enabled must be boolean")
    history = result["public_history_blocks"]
    if not isinstance(history, dict) or any(v is not None and (type(v) is not int or v <= 0) for v in history.values()):
        raise ValueError("observation public history bounds must be positive integers or null")
    mls = result["max_liq_share"]
    if mls is not None and (isinstance(mls, bool) or not isinstance(mls, (int, float)) or not math.isfinite(mls) or not 0 < mls <= 1.0):
        raise ValueError("observation.max_liq_share must be in (0, 1] or null")
    result["liq_share_cap_since_ts"] = utc_ts(result["liq_share_cap_since"])
    if result["liq_share_cap_since_ts"] is not None:
        result["liq_share_cap_since"] = datetime.fromtimestamp(result["liq_share_cap_since_ts"], timezone.utc).isoformat().replace("+00:00", "Z")
    result["meme_since_ts"] = utc_ts(result["meme_since"])
    if result["meme_since_ts"] is not None:
        result["meme_since"] = datetime.fromtimestamp(result["meme_since_ts"], timezone.utc).isoformat().replace("+00:00", "Z")
    result["v4_since_ts"] = utc_ts(result["v4_since"])
    if result["v4_since_ts"] is not None:
        result["v4_since"] = datetime.fromtimestamp(result["v4_since_ts"], timezone.utc).isoformat().replace("+00:00", "Z")
    return result


def active(cfg, ts):
    return cfg["since_ts"] is not None and ts >= cfg["since_ts"]


def meme_active(cfg, ts):
    return cfg.get("meme_since_ts") is not None and ts >= cfg["meme_since_ts"]


def v4_active(cfg, ts):
    return cfg.get("v4_since_ts") is not None and ts >= cfg["v4_since_ts"]
