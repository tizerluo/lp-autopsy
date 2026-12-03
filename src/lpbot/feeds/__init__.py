"""WP3 — event + state ingestion into SQLite, timestamps and USD pricing.

Public API:
  Store(path) : SQLite (WAL). Schema in feeds/store.py SCHEMA (owned by WP3; WP5/WP6 tables declared there too).
       .insert_logs(chain, pool, raw_logs) -> int new ; .events(chain, pool, from_block, to_block) -> list[PoolEvent]
       .insert_state(chain, pool, PoolState) ; .states(chain, pool, t0, t1) -> list[PoolState]
       .block_ts(chain, block) -> int (exact if known else interpolated from states)
       .cursor(chain, pool) / .set_cursor(...)
       extras: .delete_logs_from(chain, pool, block) (reorg), .log_keys, .raw_logs, .state_at, .block_at_ts
  EventPoller(rpc, store, chain, pools, reorg_depth=64, max_span=None, initial_lookback=0).step() -> int new events
  StatePoller(rpc, store, chain, pools).step() -> list[PoolState]
  UsdPricer(store, chains_cfg, metas).usd(chain, token, ts) -> float
  hourly_log_prices(store, chain, pool, t0, t1) -> list[(ts, log P)]   (pool price token1/token0 raw; last value per hour)
"""
from lpbot.feeds.poller import EventPoller, StatePoller
from lpbot.feeds.pricing import PricingError, UsdPricer, hourly_log_prices, log_price, raw_price
from lpbot.feeds.store import SCHEMA, Store

__all__ = ["Store", "SCHEMA", "EventPoller", "StatePoller", "UsdPricer", "PricingError",
           "hourly_log_prices", "log_price", "raw_price"]
