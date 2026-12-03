"""WP8 paper-mode runner (architecture spec §6, §8). Read-only chain access; nothing here can sign or send.

State directory layout
  lpbot.sqlite            WP3 Store (raw logs, pool states, cursors, weekly reports)
  snapshots/<chain>_<pool>.json   {"meta", "snapshot"}: the replay start of every pool (written once by `init`)
  journal.jsonl           every online observation injected into the engine: {"t": engine_now, "pool", "fields"}; plus
                          kind=add_pool / retire_pool / extend_cov (tick-map words read when the price nears their edge)
                          kind=owner (durable owner resume_slot / resume_pool / reset_halt, applied in journal order)
  owner_requests/pending/<id>.json   atomic CLI requests, picked up after observations at the next engine step
  owner_requests/results/<id>.json   completion receipts; the journal remains the idempotency authority
  runner_state.json       engine_now, alert cursors, counters, last-times (small, rewritten atomically each step)
  alerts.log              append-only JSON lines (kill events, slot switches, feed stale, RPC error bursts, ...)
  status.json / status.md rewritten every `status_every_s`
  portfolio_daily.jsonl   completed UTC days, replay-derived lifetime primary portfolio/slot figures
  live_target.json        every step: the main/dust primary book's latest action, mirrored by lpbot.live.follower
  weekly/<YYYY-Www>.md|json   on Monday 00:00 UTC (engine time) and on demand

Resume = rebuild the engine deterministically: PaperEngine over a StoreSource (snapshots + stored raw logs + stored
states), replaying the journal (run_until(t) then inject, exactly as it happened live) and then run_until(engine_now).
The engine only ever advances to a *safe time*: the chain time of min(last stored state block, every pool's event
cursor) minus `lag_s`, so event timestamps are final (interpolated between two stored states) and reorgs are settled.
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import signal
import shlex
import subprocess
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from lpbot import config
from lpbot.ops import owner as owner_ops
from lpbot.ops.lifetime import advance_with_daily, lifetime
from lpbot.chain import abi, secrets, snapshot
from lpbot.chain.rpc import Rpc
from lpbot.feeds import EventPoller, StatePoller, Store
from lpbot.feeds.logs_fallback import LogsFallback, LogsUnavailable, coarse_reason, make_logs_source
from lpbot.paper import BookKey, PaperEngine, StoreSource, render_markdown, week_start_of, weekly_report
from lpbot.paper.weekly import pa1
from lpbot.risk import gates as _gates
from lpbot.types import FullSnapshot, PoolMeta, PoolState, QuoteCase, SwapEvent, TickInfo, TokenMeta

WEEK = 7 * 86400
DAY = 86400
DEFAULT_SNAPSHOTTER = SimpleNamespace(pool_meta=snapshot.pool_meta, full_snapshot=snapshot.full_snapshot,
                                      coverage_snapshot=snapshot.coverage_snapshot)


def _iso(ts: float | int | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def _snap_to_json(meta: PoolMeta, snap: FullSnapshot) -> dict:
    import dataclasses as dc
    return {"meta": dc.asdict(meta),
            "snapshot": {"state": dc.asdict(snap.state), "bitmap": {str(k): v for k, v in snap.bitmap.items()},
                         "ticks": {str(k): dc.asdict(v) for k, v in snap.ticks.items()},
                         "quotes": [dc.asdict(q) for q in snap.quotes]}}


def _snap_from_json(d: dict) -> tuple[PoolMeta, FullSnapshot]:
    m = d["meta"]
    meta = PoolMeta(**{**m, "token0": TokenMeta(**m["token0"]), "token1": TokenMeta(**m["token1"])})
    s = d["snapshot"]
    return meta, FullSnapshot(PoolState(**s["state"]), {int(k): v for k, v in s["bitmap"].items()},
                              {int(k): TickInfo(**v) for k, v in s["ticks"].items()},
                              tuple(QuoteCase(**q) for q in s["quotes"]))


def _split(pool_key: str) -> tuple[str, str]:
    chain, addr = pool_key.split(":", 1)
    return chain, addr.lower()


class PaperRunner:
    def __init__(self, state_dir, cfg_dir=None, rpc_factory=Rpc, clock=time.time, use_hyperrpc: bool = False, *,
                 snapshotter=None, gates=None, notify: bool = False, status_every_s: float = 300.0,
                 risk_refresh_s: float = 3600.0, state_every_s: float = 30.0, lag_s: float = 60.0,
                 feed_obs_every_s: float = 60.0, engine_kwargs: dict | None = None, review_path=None,
                 burst_n: int = 5, burst_window_s: float = 300.0, max_workers: int = 4, universe_job=None,
                 hyper_rpc_factory=None, universe_sync: bool = False):
        self.dir = Path(state_dir)
        self.cfg_dir = Path(cfg_dir) if cfg_dir else config.CONFIG_DIR
        self.rpc_factory, self.clock, self.use_hyperrpc = rpc_factory, clock, use_hyperrpc
        self.snapshotter = snapshotter or DEFAULT_SNAPSHOTTER
        self.gates = gates or _gates
        self.notify = notify
        self.status_every_s, self.risk_refresh_s, self.state_every_s = status_every_s, risk_refresh_s, state_every_s
        self.lag_s, self.feed_obs_every_s = lag_s, feed_obs_every_s
        self.engine_kwargs = dict(engine_kwargs or {})
        self.burst_n, self.burst_window_s, self.max_workers = burst_n, burst_window_s, max_workers
        self.chains_cfg = config.load("chains", self.cfg_dir)
        self.risk_cfg = config.load("risk", self.cfg_dir)
        self.targets_cfg = config.load("targets", self.cfg_dir)
        self.review_path = Path(review_path) if review_path else config.ROOT.parent / "reports" / "contract-review-data.json"
        self.pool_keys = self._pool_set()
        self.chains = sorted({_split(k)[0] for k in self.pool_keys})
        # runtime state
        self.store: Store | None = None
        self.metas: dict[str, PoolMeta] = {}
        self.snaps: dict[str, FullSnapshot] = {}
        self.engine: PaperEngine | None = None
        self.state: dict = {}
        self._rpcs: dict[str, object] = {}
        self._ev_pollers: dict[str, EventPoller] = {}
        self._logs_fallback: LogsFallback | None = None
        self._logs_started = int(self.clock())
        self._st_pollers: dict[str, StatePoller] = {}
        self._next_poll = {c: 0.0 for c in self.chains}
        self._next_state = {c: 0.0 for c in self.chains}
        self._backoff_k = {c: 0 for c in self.chains}
        self._err_times = {c: deque() for c in self.chains}
        self._last_burst = {c: -1e18 for c in self.chains}
        self._last_state_ok: dict[str, float] = {}
        self._stale = {c: False for c in self.chains}
        self._last_obs: dict[str, int | None] = {c: None for c in self.chains}
        self._disagree: dict[str, float] = {c: 0.0 for c in self.chains}
        self._last_selltax: dict[str, float] = {}
        self._baselines: dict[tuple[str, str], dict] | None = None
        self._pool = None
        self.alerts_tail: deque = deque(maxlen=20)
        self._alert_lock = threading.RLock()
        self.stop_event = threading.Event()
        # rotation universe (addendum v2): scan + entry gate + snapshot run in a background thread; registration and
        # the engine add happen in the step loop; every add is journaled (kind=add_pool) so rebuilds replay it
        self.ucfg = self.targets_cfg.get("universe") or {}
        self.universe_job = universe_job or self._universe_job
        self.universe_sync = universe_sync                 # tests: run the job inline instead of in a thread
        self.hyper_rpc_factory = hyper_rpc_factory or (lambda chain: Rpc(chain, use_hyperrpc=True))
        self._pending: list[dict] = []
        self._pending_lock = threading.Lock()
        self._uni_thread: threading.Thread | None = None
        self._awaiting: dict[str, dict] = {}
        self._retired: set[str] = set()                    # retired dynamic pools (journal kind=retire_pool)
        self._dyn_baselines: dict[tuple[str, str], dict] = {}
        self._cov_wall: dict[str, float] = {}              # pool -> last coverage read attempt (wall)
        self._owner_records: dict[str, dict] = {}

    # ------------------------------------------------------------------ config-derived sets
    def _pool_set(self) -> list[str]:
        out: dict[str, None] = {}
        for p in config.all_pools(self.cfg_dir):
            out[str(p)] = None
        for k in self.targets_cfg.get("owner_consent_required") or []:
            out[str(config.PoolRef.parse(k))] = None
        for ch, c in self.chains_cfg.items():
            if c.get("usd_ref_pool"):
                out[f"{ch}:{c['usd_ref_pool'].lower()}"] = None
        for a, b in (self.risk_cfg.get("anchors") or {}).items():
            out[str(config.PoolRef.parse(a))] = None
            out[str(config.PoolRef.parse(b))] = None
        return list(out)

    def _cfg_hash(self) -> str:
        h = hashlib.sha256()
        for n in ("chains", "risk", "strategy", "targets"):
            h.update((self.cfg_dir / f"{n}.yaml").read_bytes())
        return h.hexdigest()[:16]

    def _rpc(self, chain: str):
        if chain not in self._rpcs:
            self._rpcs[chain] = self.rpc_factory(chain, use_hyperrpc=self.use_hyperrpc)
        return self._rpcs[chain]

    # ------------------------------------------------------------------ paths / persistence
    @property
    def initialised(self) -> bool:
        return all((self.dir / "snapshots" / f"{k.replace(':', '_')}.json").exists() for k in self.pool_keys)

    def _save_state(self) -> None:
        _atomic_write(self.dir / "runner_state.json", json.dumps(self.state, indent=1, default=str))

    def _open(self) -> None:
        """Load snapshots + store + runner_state (no network)."""
        if self.store is not None:
            return
        for j in self._journal():
            if j.get("kind") == "owner":
                self._owner_records.setdefault(j["id"], j)
            if j.get("kind") == "retire_pool":
                self._retired.add(j["pool"])
            if j.get("kind") == "add_pool":
                if j["pool"] not in self.pool_keys:
                    self.pool_keys.append(j["pool"])
                if j.get("baseline") and j.get("risky"):
                    self._dyn_baselines[(_split(j["pool"])[0], j["risky"])] = j["baseline"]
        if not self.initialised:
            raise RuntimeError(f"{self.dir} is not initialised (run `init` first)")
        self.store = Store(self.dir / "lpbot.sqlite")
        for k in self.pool_keys:
            meta, snap = _snap_from_json(json.loads((self.dir / "snapshots" / f"{k.replace(':', '_')}.json").read_text()))
            self.metas[k], self.snaps[k] = meta, snap
        sp = self.dir / "runner_state.json"
        self.state = json.loads(sp.read_text()) if sp.exists() else {}
        self.state.setdefault("start_ts", max(s.state.ts for s in self.snaps.values()))
        for key, dflt in (("kill_alerted", 0), ("switch_alerted", 0), ("errors", {}), ("polls", {}), ("engine_now", None),
                          ("last_universe_wall", 0.0), ("universe_rejects", {}),
                          ("last_weekly_ws", None), ("last_risk_wall", 0.0), ("last_status_wall", 0.0),
                          ("steps", 0), ("step_errors", 0), ("risk_refreshes", 0)):
            self.state.setdefault(key, dflt)
        for c in self.chains:
            self.state["errors"].setdefault(c, {"total": 0, "consecutive": 0, "last": None, "last_ts": None})
            self.state["polls"].setdefault(c, 0)
        self._seed_store()
        h = self._cfg_hash()
        if self.state.get("cfg_hash") not in (None, h):
            self._alert("config_changed", old=self.state["cfg_hash"], new=h)
        self.state["cfg_hash"] = h
        self._management_activation_notice()
        self._ev_pollers = {c: EventPoller(None, self.store, c, [_split(k)[1] for k in self.pool_keys if _split(k)[0] == c])
                            for c in self.chains}
        self._last_obs.update({c: v for c, v in self.state.get("last_obs", {}).items() if c in self._last_obs})
        self._last_selltax.update(self.state.get("last_selltax", {}))

    def _management_activation_notice(self):
        """Advisory only: flag a newly enabled slot that could rewrite already recorded history."""
        from lpbot.paper.management import activation_ts, configs_for_slots
        raw = config.load("strategy",self.cfg_dir).get("management") or {}
        if "management_enabled" not in self.state and (raw.get("since") is None or not raw.get("slots")):
            return  # Keep legacy global-only/null startup bytes; explicit slot rollout opts into the snapshot.
        cfgs = configs_for_slots(raw,[slot.name for slot in config.slots(self.cfg_dir)])
        enabled = {slot:cfg["enabled"] for slot,cfg in cfgs.items()}
        previous = self.state.get("management_enabled")
        explicit = raw.get("slots") or {}
        candidates = {slot for slot,value in enabled.items() if value and
                      (previous.get(slot) is False if previous is not None else explicit.get(slot,{}).get("enabled") is True)}
        bad = {slot for slot,cfg in cfgs.items() if enabled[slot] and raw.get("since") is not None and
               (explicit.get(slot,{}).get("since") is None or activation_ts(cfg["since"]) < self.clock()-3600)}
        warnings = {row["slot"]:row for row in self.state.get("management_activation_warnings",[]) if row["slot"] in bad}
        for slot in sorted(candidates & bad):
            if slot not in warnings:
                warnings[slot] = {"slot":slot,"since":explicit.get(slot,{}).get("since"),
                                  "reason":"newly_enabled_slot_may_rewrite_history","detected_wall":int(self.clock()),
                                  "previous_enabled":None if previous is None else previous.get(slot)}
                self._alert("config_changed",management_activation=warnings[slot])
        self.state["management_enabled"] = enabled
        self.state["management_activation_warnings"] = list(warnings.values())

    def _seed_store(self) -> None:
        for k, snap in self.snaps.items():
            chain, addr = _split(k)
            self.store.insert_state(chain, addr, snap.state)
            if self.store.cursor(chain, addr) is None:
                self.store.set_cursor(chain, addr, snap.state.block)

    # ------------------------------------------------------------------ init
    def init(self) -> dict:
        """First start: pool_meta + full_snapshot of every tracked pool (resumable: existing files are kept)."""
        (self.dir / "snapshots").mkdir(parents=True, exist_ok=True)
        timings: dict = {}

        def one_pool(k: str) -> None:
            chain, addr = _split(k)
            path = self.dir / "snapshots" / f"{k.replace(':', '_')}.json"
            if path.exists():
                return
            rpc = self._rpc(chain)
            t0 = time.monotonic()
            meta = self.snapshotter.pool_meta(rpc, self.chains_cfg[chain]["dex"], addr)
            snap = self.snapshotter.full_snapshot(rpc, meta)
            _atomic_write(path, json.dumps(_snap_to_json(meta, snap)))
            timings[k] = round(time.monotonic() - t0, 2)

        def one_chain(chain: str) -> None:
            t_chain = time.monotonic()
            with ThreadPoolExecutor(max_workers=self.max_workers) as ex:     # pools of a chain in parallel
                list(ex.map(one_pool, [k for k in self.pool_keys if _split(k)[0] == chain]))
            timings[f"chain:{chain}"] = round(time.monotonic() - t_chain, 2)

        with ThreadPoolExecutor(max_workers=max(1, len(self.chains))) as ex:
            list(ex.map(one_chain, self.chains))
        self.store = None
        self._open()
        self.state["init_timings"] = timings
        self.state.setdefault("created", int(self.clock()))
        self._save_state()
        return timings

    def ensure_init(self) -> dict | None:
        return None if self.initialised else self.init()

    # ------------------------------------------------------------------ alerts
    def _alert(self, kind: str, **data) -> dict:
        rec = {"ts": int(self.clock()), "iso": _iso(self.clock()), "kind": kind, **data}
        self.dir.mkdir(parents=True, exist_ok=True)
        with self._alert_lock:
            path = self.dir / "alerts.log"
            if self._owner_records and path.exists() and path.stat().st_size:
                with path.open("rb") as handle:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        owner_ops.recover_alert_tail(path, self.dir / "owner_requests" / "recovery")
            with path.open("a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
        self.alerts_tail.append(rec)
        if self.notify:
            self._notify("lpbot " + kind, json.dumps({k: v for k, v in data.items() if k != "detail"}, default=str)[:180])
        return rec

    @staticmethod
    def _notify(title: str, msg: str) -> None:
        if sys.platform != "darwin":
            return
        esc = lambda s: s.replace("\\", "\\\\").replace('"', '\\"')  # noqa: E731
        try:
            subprocess.run(["osascript", "-e", f'display notification "{esc(msg)}" with title "{esc(title)}"'],
                           timeout=10, capture_output=True)
        except Exception:  # noqa: BLE001 - notification is best effort
            pass

    def _rpc_error(self, chain: str, what: str, exc: Exception, now: float) -> None:
        msg = (f"{what}: {exc.reason}" if isinstance(exc, LogsUnavailable)
               else secrets.redact(f"{what}: {type(exc).__name__}: {exc}")[:300])
        e = self.state["errors"][chain]
        e["total"] += 1
        e["consecutive"] += 1
        e["last"], e["last_ts"] = msg, int(now)
        dq = self._err_times[chain]
        dq.append(now)
        while dq and dq[0] < now - self.burst_window_s:
            dq.popleft()
        if len(dq) >= self.burst_n and now - self._last_burst[chain] >= 3 * self.burst_window_s:
            self._last_burst[chain] = now
            self._alert("rpc_error_burst", chain=chain, errors_in_window=len(dq), window_s=self.burst_window_s, last=msg)

    # ------------------------------------------------------------------ polling
    def _poll_chain(self, chain: str, now: float) -> None:
        rpc = self._rpc(chain)
        if chain == "bsc" and self._logs_fallback is None:
            self._logs_fallback = LogsFallback(rpc, self.clock, self._alert,
                                               source_factory=make_logs_source, prefer_hyper=self.use_hyperrpc)
        pools = [_split(k)[1] for k in self._live_keys() if _split(k)[0] == chain]
        ok = True
        if now >= self._next_state[chain]:
            try:
                StatePoller(rpc, self.store, chain, pools).step()
                self._last_state_ok[chain] = now
                self._next_state[chain] = now + self.state_every_s
            except Exception as e:  # noqa: BLE001 - RPC/network errors are counted, never fatal
                ok = False
                self._rpc_error(chain, "state_poll", e, now)
        try:
            head = rpc.head()
        except Exception as e:  # noqa: BLE001
            if chain != "bsc":
                self._rpc_error(chain, "head", e, now)
                ok = False
            head = None
        logs_round = None
        if chain == "bsc" and self._logs_fallback is not None:
            try:
                # Never pass an event poller a source behind stored cursors: a lagging provider is not a reorg.
                poller = self._ev_pollers[chain]
                cursors = [self.store.cursor(chain, p) for p in pools]
                minimum = max((c or 0 for c in cursors), default=0)
                starts = [max(0, c - poller.reorg_depth + 1) for c in cursors if c is not None]
                min_from = min(starts) if starts else None
                logs_round = self._logs_fallback.begin_poll(
                    now, pools, minimum, head_failed=head is None, min_from_block=min_from)
                head = logs_round.head()
            except Exception as error:  # noqa: BLE001 - no covered head means no cursor movement
                self._rpc_error(chain, "logs_head", LogsUnavailable(coarse_reason(error)), now)
                head, ok = None, False
        if head is not None:
            poller = self._ev_pollers[chain]
            poller.rpc = logs_round if logs_round is not None else rpc

            def one(p):
                try:
                    poller.step_pool(p, head)
                    return True
                except Exception as e:  # noqa: BLE001
                    if logs_round is not None:
                        logs_round.fail(coarse_reason(e))
                    self._rpc_error(chain, f"logs {p[:10]}", LogsUnavailable(logs_round.reason) if logs_round else e, now)
                    return False
            with ThreadPoolExecutor(max_workers=min(self.max_workers, len(pools))) as ex:
                ok = all(list(ex.map(one, pools))) and ok
        if logs_round is not None:
            self._logs_fallback.finish_poll(logs_round, now)
        self.state["polls"][chain] += 1
        if ok:
            self.state["errors"][chain]["consecutive"] = 0
            self._backoff_k[chain] = 0
            self._next_poll[chain] = now + float(self.chains_cfg[chain].get("poll_seconds", 3))
        else:
            self._backoff_k[chain] = min(self._backoff_k[chain] + 1, 6)
            self._next_poll[chain] = now + min(60.0, float(self.chains_cfg[chain].get("poll_seconds", 3))
                                               * 2 ** self._backoff_k[chain])

    def _poll(self, now: float) -> list[str]:
        due = [c for c in self.chains if now >= self._next_poll[c]]
        if due:
            with ThreadPoolExecutor(max_workers=len(due)) as ex:
                list(ex.map(lambda c: self._poll_chain(c, now), due))
        return due

    # ------------------------------------------------------------------ engine
    def _safe_target(self) -> int | None:
        """Chain time up to which every stored event is final (see module docstring); None if no data yet."""
        best = None
        for chain in self.chains:
            with self.store.lock:
                row = self.store.db.execute("SELECT MAX(block) FROM states WHERE chain=?", (chain,)).fetchone()
            if row[0] is None:
                return None
            curs = [self.store.cursor(chain, _split(k)[1]) for k in self._live_keys() if _split(k)[0] == chain]
            safe_block = min([row[0]] + [c for c in curs if c is not None])
            t = self.store.block_ts(chain, safe_block)
            best = t if best is None else min(best, t)
        return None if best is None else int(best - self.lag_s)

    def _live_keys(self) -> list[str]:
        """Pools still polled and waited for (retired dynamic pools keep their snapshot + stored events for rebuilds)."""
        return [k for k in self.pool_keys if k not in self._retired]

    def _journal_path(self) -> Path:
        return self.dir / "journal.jsonl"

    def _journal(self) -> list[dict]:
        p = self._journal_path()
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()] if p.exists() else []

    def _initial_barrier_checkpoint(self, journal: list[dict]) -> dict | None:
        path = self.dir / "owner_requests" / "initial_barrier.json"
        if not path.exists():
            return None  # old states retain their existing replay semantics
        try:
            checkpoint = json.loads(path.read_text())
            if (not isinstance(checkpoint, dict) or type(checkpoint.get("version")) is not int or checkpoint["version"] != 1 or
                    "prefix" not in checkpoint or type(checkpoint.get("start_ts")) is not int or
                    checkpoint.get("start_ts") != self.state["start_ts"] or
                    checkpoint.get("status") not in ("pending", "drained")):
                raise ValueError("invalid initial barrier checkpoint schema or start_ts")
            prefix = checkpoint.get("prefix")
            if checkpoint["status"] == "pending":
                if prefix is not None or any(row["t"] != self.state["start_ts"] or row.get("kind") == "owner" for row in journal):
                    raise ValueError("pending initial barrier checkpoint conflicts with journal")
                if (self.state.get("engine_now") or self.state["start_ts"]) > self.state["start_ts"]:
                    raise ValueError("pending initial barrier checkpoint conflicts with saved engine time")
            elif (type(prefix) is not int or not 0 <= prefix <= len(journal) or
                  any(row["t"] != self.state["start_ts"] or row.get("kind") == "owner" for row in journal[:prefix])):
                raise ValueError("drained initial barrier checkpoint conflicts with journal")
            recorded = [row.get("initial_journal_prefix", 0) for row in journal if row.get("kind") == "owner"]
            if recorded and (checkpoint["status"] != "drained" or any(type(value) is not int or value != prefix for value in recorded)):
                raise ValueError("initial barrier checkpoint conflicts with owner journal")
            return checkpoint
        except (ValueError, TypeError, KeyError) as exc:
            raise ValueError(f"invalid initial barrier checkpoint: {exc}") from exc

    def _publish_initial_barrier(self, checkpoint: dict) -> None:
        # The checkpoint must never outlive its dependency: append+close alone does not make a journal durable.
        journal = self._journal_path()
        sidecar = self.dir / "owner_requests" / "initial_barrier.json"
        sidecar.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if journal.exists():
            with journal.open("rb") as handle:
                os.fsync(handle.fileno())
        owner_ops._sync_dir(journal.parent)  # persist the journal and owner_requests directory entries, if newly created
        owner_ops.write_json(sidecar, checkpoint)

    def _checkpoint_initial_barrier(self) -> None:
        checkpoint = self._initial_barrier_checkpoint(self._journal())
        prefix = getattr(self.engine, "_owner_initial_prefix", None)
        if checkpoint is None and prefix is not None:
            return  # a legacy engine has already replayed past the initial barrier; no sidecar is needed
        current = {"version": 1, "start_ts": self.engine.start_ts,
                   "status": "pending" if prefix is None else "drained", "prefix": prefix}
        if current != checkpoint:
            self._publish_initial_barrier(current)

    def build_engine(self, until: int | None = None, *, restore_owner_barrier: bool | None = None) -> PaperEngine:
        """Deterministic (re)build: snapshots + stored events + journal; then run to `until` (default: saved engine_now)."""
        self._open()
        src = StoreSource(self.store, lambda k: self.snaps[k], self.chains_cfg, self.metas)
        eng = PaperEngine(self.cfg_dir, src, start_ts=self.state["start_ts"], **self.engine_kwargs)
        journal = self._journal()
        checkpoint = self._initial_barrier_checkpoint(journal)
        prefix = next((row["initial_journal_prefix"] for row in journal
                       if row.get("kind") == "owner" and "initial_journal_prefix" in row), 0)
        has_owner = any(row.get("kind") == "owner" for row in journal)
        if restore_owner_barrier is None:
            restore_owner_barrier = any((self.dir / "owner_requests" / "pending").glob("*.json"))
        restored = checkpoint if restore_owner_barrier and not has_owner else None
        if restored is not None:
            prefix = len(journal) if restored["status"] == "pending" else restored["prefix"]
        if type(prefix) is not int or not 0 <= prefix <= len(journal):
            raise ValueError("invalid owner initial journal barrier")
        owner_seen: dict[str, dict] = {}
        for index, j in enumerate(journal):
            if index < prefix:
                if j["t"] != eng.start_ts or j.get("kind") == "owner":
                    raise ValueError("owner initial journal prefix crosses an engine-time barrier")
            else:
                advance_with_daily(eng, j["t"])
                eng._owner_initial_prefix = prefix
            if j.get("kind") == "owner":
                previous = owner_seen.get(j["id"])
                if previous is not None:
                    if not owner_ops.same_request(previous, j):
                        raise ValueError("conflicting owner request id in journal")
                    continue
                if j["outcome"] == "applied":
                    owner_ops.apply_owner(eng, j)
                elif j["outcome"] != "rejected":
                    raise ValueError("unknown owner journal outcome")
                owner_seen[j["id"]] = j
            elif j.get("kind") == "add_pool":
                eng.add_pool(j["pool"], j["slot"], j["t"], sigma_seed=j.get("sigma"))
            elif j.get("kind") == "retire_pool":
                eng.retire_pool(j["pool"], j["t"])
            elif j.get("kind") == "extend_cov":
                eng.extend_coverage(j["pool"], j["block"], {int(w): v for w, v in j["bitmap"].items()},
                                    {int(t): TickInfo(**v) for t, v in j["ticks"].items()})
            else:
                self._apply_obs(eng, j["pool"], j["t"], j["fields"])
        target = until if until is not None else self.state.get("engine_now")
        if restored is not None and restored["status"] == "drained" and not hasattr(eng, "_owner_initial_prefix"):
            advance_with_daily(eng, eng.start_ts)  # a durable drained intent can precede the in-memory timer execution
            eng._owner_initial_prefix = prefix
        if target and target > eng.now:
            advance_with_daily(eng, target)
            eng._owner_initial_prefix = prefix
        if owner_seen:
            eng._owner_request_ids = set(owner_seen)
        return eng

    def _run_engine_until(self, target: int) -> None:
        if not hasattr(self.engine, "_owner_initial_prefix"):
            # Remember where initial timers really ran. Legacy start-time injections can precede those timers;
            # checkpoint the barrier BEFORE timers, leaving the legacy journal/state files byte-identical.
            prefix = len(self._journal())
            self._initial_barrier_checkpoint(self._journal())
            self._publish_initial_barrier(
                {"version": 1, "start_ts": self.engine.start_ts, "status": "drained", "prefix": prefix})
            self.engine._owner_initial_prefix = prefix
        advance_with_daily(self.engine, target)

    # ------------------------------------------------------------------ durable owner operations
    def _commit_owner(self, record: dict) -> None:
        owner_ops.append_journal(self._journal_path(), record)
        self._owner_records[record["id"]] = record

    def _durable_owner_alert(self, record: dict, event_id: str | None = None) -> None:
        event_id = record["id"] if event_id is None else event_id
        path = self.dir / "alerts.log"
        recovery = self.dir / "owner_requests" / "recovery"
        with self._alert_lock:
            def present(rows):
                return any(row.get("kind") == "owner_action" and
                           row.get("owner_event_id", row.get("request_id")) == event_id for row in rows)
            if not present(owner_ops.recover_alert_tail(path, recovery)):
                self._alert("owner_action", request_id=record["id"], owner_event_id=event_id, engine_ts=record["t"],
                            action=record.get("action"), target=record.get("target"), by=record.get("by"),
                            note=record.get("note"), outcome=record["outcome"], reason=record.get("reason"))
            if not present(owner_ops.recover_alert_tail(path, recovery)):
                raise OSError("owner alert has no complete independent JSON row")
            # Finding an id is NOT proof of durability: every completion must cross this barrier, also on retry.
            with path.open("rb") as handle:
                os.fsync(handle.fileno())
            owner_ops._sync_dir(self.dir)

    def _complete_owner(self, path: Path, request: dict, record: dict) -> dict:
        self._durable_owner_alert(record)
        result = {"id": record["id"], "outcome": record["outcome"], "t": record["t"], "request": request}
        if "reason" in record:
            result["reason"] = record["reason"]
        receipt = self.dir / "owner_requests" / "results" / path.name
        try:
            owner_ops.write_json(receipt, result, exclusive=True)
        except FileExistsError:
            previous = json.loads(receipt.read_text())
            if not owner_ops.same_request(previous["request"], record) or previous["outcome"] != record["outcome"]:
                raise ValueError("owner result conflicts with its committed journal entry")
            result = previous
        with receipt.open("rb") as handle:
            os.fsync(handle.fileno())
        owner_ops._sync_dir(receipt.parent)
        path.unlink(missing_ok=True)
        owner_ops._sync_dir(path.parent)
        return result

    def _reject_owner_conflict(self, path: Path, request: dict, committed: dict, now: float) -> dict:
        digest = hashlib.sha256(json.dumps(request, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        rejected = self.dir / "owner_requests" / "rejected" / f"{path.stem}-{digest}.json"
        result = {"id": path.stem, "outcome": "rejected", "t": int(self.engine.now), "wall": now,
                  "reason": "owner request id already belongs to a different committed request", "request": request,
                  "committed": {key: committed.get(key) for key in ("id", "t", "action", "target", "by", "note")}}
        try:
            owner_ops.write_json(rejected, result, exclusive=True)
        except FileExistsError:
            result = json.loads(rejected.read_text())
        alert = {**request, **{key: result[key] for key in ("id", "outcome", "t", "reason")}}
        self._durable_owner_alert(alert, event_id=f"conflict:{path.stem}:{digest}")
        path.unlink(missing_ok=True)
        owner_ops._sync_dir(path.parent)
        return result

    def _owner_snapshot(self) -> tuple:
        pending = self.dir / "owner_requests" / "pending"
        rows = []
        for path in sorted(pending.glob("*.json")):
            error = None
            request = {}
            try:
                request = json.loads(path.read_text())
                owner_ops.validate_request(request, path.stem)
            except FileNotFoundError:
                continue
            except (ValueError, TypeError, OverflowError) as exc:
                error = str(exc)
                request = request if isinstance(request, dict) else {}
            order = float(request["wall"]) if error is None else 0.0
            rows.append((order, path.name, path, request, error))
        return tuple(sorted(rows, key=lambda row: row[:2]))

    def _owner_tick(self, now: float, rows: tuple) -> list[dict]:
        if not rows:
            return []
        results = []
        for _, _, path, request, error in rows:
            record = self._owner_records.get(path.stem)
            if record is not None and not owner_ops.same_request(record, request):
                results.append(self._reject_owner_conflict(path, request, record, now))
                continue
            if record is None:
                error = error or owner_ops.target_error(self.engine, request)
                record = {key: request.get(key) for key in ("action", "target", "by", "note")}
                record.update(kind="owner", id=path.stem, t=int(self.engine.now), wall=now,
                              requested_wall=request.get("wall"), outcome="rejected" if error else "applied",
                              initial_journal_prefix=self.engine._owner_initial_prefix)
                if error:
                    record["reason"] = error
                try:
                    self._commit_owner(record)  # persist intent BEFORE releasing any latch
                    if not error:
                        owner_ops.apply_owner(self.engine, record)
                    self.engine._owner_request_ids = getattr(self.engine, "_owner_request_ids", set()) | {record["id"]}
                except Exception:
                    self.engine = None  # retry by rebuilding committed intent, never by acting again at a later time
                    self._owner_records = {row["id"]: row for row in self._journal() if row.get("kind") == "owner"}
                    raise
            elif record["id"] not in getattr(self.engine, "_owner_request_ids", set()):
                self.engine = self.build_engine(until=self.engine.now)
            self.state["engine_now"] = int(self.engine.now)
            results.append(self._complete_owner(path, request, record))
        return results

    @staticmethod
    def _apply_obs(eng, pool: str, t: int, fields: dict) -> None:
        if hasattr(eng, "set_external_observations"):
            eng.set_external_observations(pool, t, **fields)
        # TODO(WP6): older engines lack the hook; observations are then journaled but not applied.

    def _inject(self, pool: str, **fields) -> None:
        eng = self.engine
        rec = {"t": int(eng.now), "pool": pool, "fields": fields}
        with open(self._journal_path(), "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        self._apply_obs(eng, pool, rec["t"], fields)

    def _advance(self, *, owner_pending: bool = False) -> int | None:
        target = self._safe_target()
        if target is None:
            return None
        if self.engine is None:
            if target < self.state["start_ts"] and not self.state.get("engine_now"):
                return None
            self.engine = self.build_engine(restore_owner_barrier=owner_pending)
            self._checkpoint_initial_barrier()
            # alert cursors count engine history; a rebuild under changed code/config can replay a SHORTER history
            # (C4 removed E4/E5) and a stale cursor would then swallow the next real kills/switches
            self.state["kill_alerted"] = min(self.state["kill_alerted"], len(self.engine.kill_log))
            self.state["switch_alerted"] = min(self.state["switch_alerted"], len(self.engine.slot_active_history))
        if target > self.engine.now:
            self._run_engine_until(target)
            self.state["engine_now"] = self.engine.now
        return target

    # ------------------------------------------------------------------ observations
    def _price_disagreement(self, chain: str) -> float | None:
        """Max |P_state / P_lastSwap - 1| over the chain's slot pools where the newest state block holds a Swap
        (eth_call node vs getLogs node cross-check). None when no pool offers a same-block sample."""
        worst = None
        for k in self.engine.slot_pools:
            ch, addr = _split(k)
            if ch != chain:
                continue
            st = self.store.state_at(chain, addr, 2 ** 40)
            if st is None:
                continue
            swaps = [e for e in (abi.decode_pool_log(lg) for lg in self.store.raw_logs(chain, addr, st.block, st.block))
                     if isinstance(e, SwapEvent)]
            if not swaps or st.sqrt_price_x96 <= 0:
                continue
            d = abs((swaps[-1].sqrt_price_x96 / st.sqrt_price_x96) ** 2 - 1.0)
            worst = d if worst is None else max(worst, d)
        return worst

    def _inject_feed_obs(self) -> None:
        eng = self.engine
        for chain in self.chains:
            last = self._last_obs[chain]
            if last is not None and eng.now - last < self.feed_obs_every_s:
                continue
            pool = next((k for k in eng.slot_pools if _split(k)[0] == chain), None)
            if pool is None:
                continue
            st = self.store.state_at(chain, _split(pool)[1], 2 ** 40)
            if st is None:
                continue
            d = self._price_disagreement(chain)
            if d is not None:
                self._disagree[chain] = d
            # chain-level fields: one call per chain reaches every slot pool of the chain
            self._inject(pool, feed_last_update=int(st.ts), rpc_price_disagreement=float(self._disagree[chain]))
            self._last_obs[chain] = eng.now
            self.state.setdefault("last_obs", {})[chain] = eng.now

    def _baseline(self, chain: str, token: str) -> dict | None:
        if (chain, token.lower()) in self._dyn_baselines:
            return self._dyn_baselines[(chain, token.lower())]
        if self._baselines is None:
            self._baselines = {}
            if self.review_path.exists():
                for t in json.loads(self.review_path.read_text()).get("tokens", []):
                    if t.get("baseline"):
                        self._baselines[(t["chain"], t["address"].lower())] = t["baseline"]
        return self._baselines.get((chain, token.lower()))

    def _risky_amount(self, pk: str) -> tuple[int, bool, object]:
        """(risky token raw amount held by the primary risk-scale book, risky is token0, token meta)."""
        eng = self.engine
        ctx = eng.ctx[pk]
        ri = 1 if ctx.quote_idx in (None, 0) else 0
        tok = (ctx.meta.token0, ctx.meta.token1)[ri]
        b = eng.ledger.books.get(BookKey(eng.pool_slot[pk], pk, "primary", eng.risk_scale))
        amt = 0
        if b is not None and b.state == "open" and b.pos_id:
            a = ctx.rp.position_amounts(b.pos_id)
            amt = a[ri] + (b.loose0, b.loose1)[ri]
        return amt, ri == 0, tok

    def _risky_share(self, pk: str, u0: float, u1: float) -> float:
        """USD share of the risky leg in the primary risk-scale book's holdings (position + loose), 0..1.
        The QuoterV2 gate returns bp of the swapped amount; architecture spec §5.2 / Ledger.exit_cost_bps measure bp of the
        WHOLE holdings, so the gate value is scaled by this share (M4a amendment A1: a book fully in the quote token
        quoted 1 wei of NVDA -> 'exit cost 10000bp')."""
        eng = self.engine
        ctx = eng.ctx[pk]
        ri = 1 if ctx.quote_idx in (None, 0) else 0
        b = eng.ledger.books.get(BookKey(eng.pool_slot[pk], pk, "primary", eng.risk_scale))
        if b is None or b.state != "open" or not b.pos_id:
            return 0.0
        a = ctx.rp.position_amounts(b.pos_id)
        h = (a[0] + b.loose0, a[1] + b.loose1)
        total = h[0] * u0 + h[1] * u1
        return 0.0 if total <= 0 else (h[ri] * (u0, u1)[ri]) / total

    def refresh_risk(self) -> dict:
        """Online risk refresh (token status, exit quote of the current position, daily sell tax of meme tokens).
        Gate calls run in parallel per pool (public RPCs are latency bound); injection stays sequential."""
        eng, now = self.engine, self.clock()
        done = {"pools": 0, "errors": 0}
        jobs = []
        for pk in eng.slot_pools:
            u = eng.u_pair(pk, eng.now)
            jobs.append((pk, *self._risky_amount(pk), u, self._risky_share(pk, *u)))

        def one(job):
            pk, amt, z, tok, (u0, u1), share = job
            chain, addr = _split(pk)
            rpc = self._rpc(chain)
            fields: dict = {}
            errs = 0
            balances = getattr(self.gates, "pool_balances", None)
            if balances is not None:   # pool TVL (USD) -> tvl_drop_24h rule (M3 review §5.2)
                try:
                    b0, b1 = balances(rpc, eng.ctx[pk].meta)
                    fields["tvl"] = float(b0 * u0 + b1 * u1)
                except Exception as e:  # noqa: BLE001
                    errs += 1
                    self._rpc_error(chain, f"tvl {pk}", e, now)
            try:
                st = self.gates.token_status(rpc, tok.address, self._baseline(chain, tok.address))
                fields["paused"] = bool(st.get("paused"))
                fields["implementation_changed"] = bool(st.get("implementation_changed"))
            except Exception as e:  # noqa: BLE001
                errs += 1
                self._rpc_error(chain, f"token_status {tok.symbol}", e, now)
            if amt > 0:
                try:
                    fields["exit_cost_bps"] = share * float(
                        self.gates.exit_quote_cost_bps(rpc, self.chains_cfg, eng.ctx[pk].meta, amt, z))
                except Exception as e:  # noqa: BLE001 - quoter revert is a signal too, but count and keep going
                    errs += 1
                    self._rpc_error(chain, f"exit_quote {tok.symbol}", e, now)
            if eng.slot_by_name[eng.pool_slot[pk]].klass == "meme" and now - self._last_selltax.get(pk, -1e18) >= DAY:
                try:
                    tax, _ = self.gates.sell_tax_estimate(rpc, tok.address, addr, 10 ** tok.decimals)
                    if tax is not None:
                        fields["sell_tax"] = float(tax)
                    fields["_selltax_done"] = True
                except Exception as e:  # noqa: BLE001
                    errs += 1
                    self._rpc_error(chain, f"sell_tax {tok.symbol}", e, now)
            return pk, fields, errs

        with ThreadPoolExecutor(max_workers=self.max_workers * 2) as ex:
            results = list(ex.map(one, jobs))                  # input order -> deterministic journal order
        for pk, fields, errs in results:
            done["errors"] += errs
            if fields.pop("_selltax_done", False):
                self._last_selltax[pk] = now
                self.state.setdefault("last_selltax", {})[pk] = now
            if fields:
                self._inject(pk, **fields)
                done["pools"] += 1
        self.state["last_risk_wall"] = now
        self.state["risk_refreshes"] += 1
        return done

    def _refresh_soft_exit_quotes(self) -> dict:
        """One prompt exit-quote re-read for each newly R1-alerted pool.

        This deliberately does not turn a soft alert into an all-pool risk
        refresh.  The persisted queue is removed after its one attempt, even
        when a provider fails, so an episode cannot create a retry storm.
        """
        eng, now = self.engine, self.clock()
        pending = list(self.state.get("soft_alert_quote_pending") or ())
        done = {"pools": 0, "errors": 0}
        for pk in pending:
            if pk not in eng.slot_pools:
                continue
            amt, zero_for_one, tok = self._risky_amount(pk)
            if amt <= 0:
                continue
            chain, _ = _split(pk)
            try:
                quoted = self.gates.exit_quote_cost_bps(self._rpc(chain), self.chains_cfg, eng.ctx[pk].meta,
                                                        amt, zero_for_one)
                share = self._risky_share(pk, *eng.u_pair(pk, eng.now))
                self._inject(pk, exit_cost_bps=share * float(quoted))
                done["pools"] += 1
            except Exception as error:  # noqa: BLE001 - ordinary scheduled risk refresh remains the next fallback
                done["errors"] += 1
                self._rpc_error(chain, f"soft_alert_exit_quote {tok.symbol}", error, now)
        self.state.pop("soft_alert_quote_pending", None)
        return done

    # ------------------------------------------------------------------ rotation universe (addendum v2)
    @staticmethod
    def _rotation_status(eng) -> dict:
        """Per rotating slot: every member's trailing net/fee and gate state, and the best gated net per chain (the
        evidence for where the satellite float should live; main-session ruling 2026-10-15: higher-scoring chain,
        BSC on ties)."""
        out = {}
        for slot, rot in getattr(eng, "rotation", {}).items():
            w = int(rot["window_h"] * 3600)
            # a non-"net" rotation score (C63, package A) decides on a number the net columns do not show: carry the
            # decision score next to them, from the same function the decision reads (score_since included, C88)
            scs = eng._rotation_scores(slot, eng.now) if rot.get("score", "net") != "net" else None
            rows = {}
            for p in eng.members[slot]:
                sc = eng._trailing(slot, p, eng.now, w)
                b = eng.ledger.books.get(BookKey(slot, p, "primary", eng.risk_scale))
                ok = bool(eng.can_be_active(p) and eng.ks.can_enter(p, eng.now) and b is not None and b.state == "open")
                m = eng.ctx[p].meta
                rows[p] = {"chain": m.chain, "pair": f"{m.token0.symbol}/{m.token1.symbol}", "net": sc and sc["net"],
                           "net_w": sc and sc.get("net_w"), "fee": sc and sc["fee"], "gate_ok": ok,
                           "active": p == eng.active_pool(slot)}
                if scs is not None:
                    rows[p]["score"] = (scs.get(p) or {}).get("net")
            chains = sorted({r["chain"] for r in rows.values()})
            best = {k: {c: max((r[k] for r in rows.values() if r["chain"] == c and r["gate_ok"] and r[k] is not None),
                               default=None) for c in chains} for k in ("net", "net_w")}
            # net_w (vs the tokens held at the window start) next to the scoring basis: the inception basis credits a
            # price return toward the entry basket as net (C19), which made AGT lead the by-chain evidence on ~0 fees (C27)
            out[slot] = {"window_h": rot["window_h"], "score": rot.get("score", "net") if scs is not None else "net",
                         "score_since": rot.get("score_since") if scs is not None else None,
                         "pools": rows, "best_net_by_chain": best["net"],
                         "best_net_w_by_chain": best["net_w"],
                         "retired": sorted(p for p, _ in eng.retired.items() if eng.pool_slot.get(p) == slot),
                         "last_eval": eng.rotation_log[-1] if eng.rotation_log else None}
        return out

    def _universe_tick(self, now: float) -> None:
        """Start a scan when due (background), register finished candidates, activate registered pools whose event
        feed has caught up with the engine (so live and rebuilt engines add them at the same time with the same events)."""
        u = self.ucfg
        if not u.get("enabled"):
            return
        busy = self._uni_thread is not None and self._uni_thread.is_alive()
        if not busy and now - self.state["last_universe_wall"] >= float(u["scan_every_s"]):
            self.state["last_universe_wall"] = now
            exclude = set(self.engine.pool_slot) | set(self._awaiting)
            exclude |= {k for k, t in self.state["universe_rejects"].items() if now - t < float(u["reject_ttl_s"])}
            # C87: places for this scan = the free ones, topped up to `retire.keep_room` by pools that MAY be retired;
            # a pool is only retired when a gated candidate actually needs its place (`_make_room`), so a scan that
            # finds nothing retires nothing (10-21 21:21Z: CHUMP, 24h net +1.25 %, retired for a scan that added 0)
            free = self._free_room()
            r = u.get("retire")
            room = max(free, min(int(r["keep_room"]), free + len(self._retirable()))) if r else free
            if room > 0 and self.universe_sync:
                self._universe_run(exclude, room, now)
            elif room > 0:
                self._uni_thread = threading.Thread(target=self._universe_run, args=(exclude, room, now), daemon=True)
                self._uni_thread.start()
            else:                                   # C87: a skipped scan says so (01:24 -> 21:21Z 10-21 was silent)
                self._alert("universe_full", max_dynamic=int(u["max_dynamic"]), live=self._n_live_dynamic(),
                            awaiting=len(self._awaiting), retirable=0)
        with self._pending_lock:
            items, self._pending = self._pending, []
        for it in items:
            if it.get("rejects"):
                self.state["universe_rejects"].update(it["rejects"])
            if it.get("error"):
                self._alert("universe_error", error=it["error"])
            if it.get("summary"):
                self._alert("universe_scan", **it["summary"])
            if it.get("add") and it["add"]["key"] not in self.engine.pool_slot and it["add"]["key"] not in self._awaiting:
                if self._make_room():
                    self._register(it["add"])
                else:
                    self._alert("universe_full", max_dynamic=int(u["max_dynamic"]), live=self._n_live_dynamic(),
                                awaiting=len(self._awaiting), retirable=0, skipped=it["add"]["key"])
        self._activate_registered()

    def _n_live_dynamic(self) -> int:
        return sum(1 for d in self.engine.dynamic_pools if d["pool"] not in self.engine.retired)

    def _free_room(self) -> int:
        return int(self.ucfg["max_dynamic"]) - self._n_live_dynamic() - len(self._awaiting)

    def _retirable(self) -> list[dict]:
        """Dynamic members that may be retired to make room (C6): tracked >= `retire.min_age_h`, not active, worst
        trailing `retire.window_h` net first (unscored first)."""
        r, eng = self.ucfg.get("retire"), self.engine
        if not r:
            return []
        t = int(eng.now)

        def net(d: dict) -> float:
            sc = eng._trailing(d["slot"], d["pool"], t, int(float(r["window_h"]) * 3600))
            return float("-inf") if sc is None or sc["net"] is None else sc["net"]
        old = [d for d in eng.dynamic_pools if d["pool"] not in eng.retired and t - d["ts"] >= float(r["min_age_h"]) * 3600
               and eng.active_pool(d["slot"]) != d["pool"]]
        return [{**d, "net": net(d)} for d in sorted(old, key=net)]

    def _make_room(self) -> bool:
        """A place for one gated candidate: a free one, else retire the worst retirable member (journaled
        kind=retire_pool, replayed by rebuilds). False when neither exists."""
        if self._free_room() > 0:
            return True
        cand = self._retirable()
        if not cand:
            return False
        d, eng = cand[0], self.engine
        t = int(eng.now)
        n = None if d["net"] == float("-inf") else d["net"]
        rec = {"t": t, "kind": "retire_pool", "pool": d["pool"], "slot": d["slot"], "net_pct": n}
        with open(self._journal_path(), "a") as f:
            f.write(json.dumps(rec) + "\n")
        eng.retire_pool(d["pool"], t)
        self._retired.add(d["pool"])
        self._alert("pool_retired", pool=d["pool"], slot=d["slot"], engine_ts=t, net_pct=n,
                    window_h=self.ucfg["retire"]["window_h"])
        return True

    def _universe_run(self, exclude: set[str], room: int, now: float) -> None:
        try:
            for item in self.universe_job(exclude, room, now):
                with self._pending_lock:
                    self._pending.append(item)
        except Exception as e:  # noqa: BLE001 - never kill the runner; reported as an alert
            with self._pending_lock:
                self._pending.append({"error": secrets.redact(f"{type(e).__name__}: {e}")[:300]})

    def _universe_job(self, exclude: set[str], room: int, now: float):
        """Default job (network): candidates (universe.source "onchain": the shadow scanner's output, GT fallback; else
        GeckoTerminal / DexScreener) -> entry gate -> snapshot + sigma seed. Yields
        {"add": ...} per accepted pool, {"rejects": {key: ts}} per rejected one, and a final {"summary": ...}."""
        from lpbot.rotation import entry_gate as EG
        from lpbot.rotation import universe as UV
        u = self.ucfg
        chains = list(u["chains"])
        try:                                         # C35: probes from the slot capital, resolved once per scan
            ecfg = EG.sized_entry(self.targets_cfg, u.get("slot", "satellite"))
        except ValueError as e:                      # a config error is not the pools' fault: gate / reject nothing
            yield {"error": f"entry probe sizing: {e}"[:300]}
            return
        cands, src, gt_err = None, None, None
        if u.get("source", "geckoterminal") == "onchain":          # C29: shadow scanner's measured candidates first
            cands, err = self._onchain_candidates(chains, exclude, now)
            if cands is not None:
                src = "onchain"
            else:
                gt_err = f"onchain unusable ({err}); fell back to geckoterminal"
        if cands is None:
            cands, src, gt_err = self._gt_candidates(chains, exclude, now, gt_err)
        verdicts, added = {}, 0
        cache = self.dir / "holders"
        snaps_cache: dict = {}
        for c in cands:
            if added >= room:
                break
            chain = c["chain"]
            rpc = self.rpc_factory(chain, use_hyperrpc=False)
            try:
                meta = self.snapshotter.pool_meta(rpc, self.chains_cfg[chain]["dex"], c["pool"])
                g = EG.entry_gate(rpc, self.hyper_rpc_factory(chain), self.chains_cfg, self.targets_cfg, c, meta,
                                  ecfg, cache)
            except Exception as e:  # noqa: BLE001 - an unreviewable pool is excluded
                g = {"ok": False, "checks": {"error": ["FAIL", secrets.redact(str(e))[:200]]}}
            verdicts[c["key"]] = {"name": c["name"], "adv_apr": round(c["adv_apr"], 2), "estimated": c["estimated"],
                                  "ok": g["ok"], "checks": g["checks"]}
            if not g["ok"]:
                yield {"rejects": {c["key"]: now}}
                continue
            snap = self.snapshotter.full_snapshot(rpc, meta)
            try:
                sig, sig_src = UV.sigma_seed(chain, c["pool"], int(snap.state.ts)), "geckoterminal"
            except Exception:  # noqa: BLE001 - GT down: the scanner's own snapshots, else the strategy waits 24 h
                sig, sig_src = None, None
            if sig is None:
                sig = self._snapshot_sigma(chain, c["pool"], float(snap.state.ts), snaps_cache)
                sig_src = "onchain_snapshots" if sig is not None else None
            added += 1
            yield {"add": {"key": c["key"], "slot": u["slot"], "meta": meta, "snap": snap, "sigma": sig,
                           "sigma_src": sig_src,
                           "baseline": g.get("baseline"), "risky": g.get("risky"), "name": c["name"]}}
        _atomic_write(self.dir / "universe.json", json.dumps({"ts": int(now), "iso": _iso(now), "source": src,
                                                              "gt_error": gt_err, "rows": self._uni_rows,
                                                              "candidates": verdicts}, indent=1, default=str))
        yield {"summary": {"source": src, "gt_error": gt_err, "rows": self._uni_rows, "candidates": len(cands),
                           "gated": len(verdicts), "added": added}}

    def _snapshot_sigma(self, chain: str, pool: str, now: float, cache: dict) -> float | None:
        """C39: sigma seed from the shadow scanner's ~2 h snapshots of this pool (onchain_universe.sigma_from_snapshots)
        when GeckoTerminal's candles are unavailable; None if the file or the pool's history is missing / too short.
        The value is journaled with the add, so a replay does not re-read the file."""
        from lpbot.rotation import onchain_universe as OU
        if chain not in cache:
            p = Path(self.ucfg.get("onchain_file") or self.dir.parent / "onchain_universe" / "universe_onchain.json")
            try:
                cache[chain] = json.loads((p.parent / f"snapshots_{chain}.json").read_text())
            except Exception:  # noqa: BLE001
                cache[chain] = {}
        h = cache[chain].get(pool.lower()) or cache[chain].get(pool) or {}
        try:
            return OU.sigma_from_snapshots(h.get("hist") or [], now, max_age_s=self.ONCHAIN_MAX_AGE_S)
        except Exception:  # noqa: BLE001 - a malformed snapshot is no seed, not a failed scan
            return None

    ONCHAIN_MAX_AGE_S = 3 * 3600          # the shadow scan runs every 2 h; older output -> GT fallback

    def _onchain_candidates(self, chains: list[str], exclude: set[str], now: float) -> tuple[list[dict] | None, str]:
        """Candidates from the shadow on-chain scanner's latest output (`<state>/../onchain_universe/universe_onchain.json`,
        written by its own LaunchAgent): measured eff_apr ranking, on-chain fee tier, every field entry_gate reads. None
        (-> GeckoTerminal fallback) when the file is missing, older than ONCHAIN_MAX_AGE_S, or a chain errored."""
        p = Path(self.ucfg.get("onchain_file") or self.dir.parent / "onchain_universe" / "universe_onchain.json")
        try:
            d = json.loads(p.read_text())
        except Exception as e:  # noqa: BLE001
            return None, f"unreadable: {type(e).__name__}"
        age = now - float(d.get("ts", 0))
        if age > self.ONCHAIN_MAX_AGE_S:
            return None, f"stale {age / 3600:.1f} h"
        out = []
        for ch in chains:
            v = (d.get("chains") or {}).get(ch) or {}
            if v.get("error") or "cands" not in v:
                return None, f"{ch}: {v.get('error') or 'no candidates field'}"[:120]
            out += [c for c in v["cands"] if c.get("key") not in exclude]
        out.sort(key=lambda c: -c["eff_apr"])
        self._uni_rows = sum(int((d["chains"][ch]).get("measured") or 0) for ch in chains)
        return out[: int(self.ucfg["top_n"])], "ok"

    def _gt_candidates(self, chains: list[str], exclude: set[str], now: float, note: str | None):
        """GeckoTerminal scan (DexScreener fallback) -> candidates, source, error note."""
        from lpbot.rotation import universe as UV
        u = self.ucfg
        try:
            rows, src, gt_err = UV.scan(chains, int(u["gt_pages"]), now), "geckoterminal", note
            self._save_seeds(UV.seed_tokens_from_rows(rows, self.chains_cfg), now)
            UV.fill_onchain_fees(rows, u, self._pool_fee)          # fee from the pool, not GT's name (C28)
        except Exception as e:  # noqa: BLE001 - GeckoTerminal down -> DexScreener fallback (M4a C7)
            gt_err = secrets.redact(f"{type(e).__name__}: {e}")[:200]
            seeds = self._load_seeds()
            for k, m in self.metas.items():
                if _split(k)[0] in chains:
                    seeds.setdefault(_split(k)[0], set()).update({m.token0.address.lower(), m.token1.address.lower()})
            for ch, toks in UV.ds_attention_tokens(chains).items():
                seeds.setdefault(ch, set()).update(toks)
            for ch in chains:                       # the quote tokens themselves only list majors
                c = self.chains_cfg[ch]
                seeds.get(ch, set()).difference_update({c["wrapped_native"].lower(), *(x.lower() for x in c.get("stables", []))})
            rows, src = UV.scan_ds(chains, seeds, u, now, self._pool_fee), "dexscreener"
        self._uni_rows = len(rows)
        return UV.select_candidates(rows, self.chains_cfg, u, exclude), src, gt_err

    SEEDS_MAX_PER_CHAIN, SEEDS_TTL_S = 300, 14 * 86400

    def _load_seeds(self) -> dict[str, set[str]]:
        p = self.dir / "universe_seeds.json"
        d = json.loads(p.read_text()) if p.exists() else {}
        return {ch: set(toks) for ch, toks in d.items()}

    def _save_seeds(self, seeds: dict[str, set[str]], now: float) -> None:
        """Tokens seen by GeckoTerminal scans (last-seen ts), pruned by age and count: the DexScreener fallback's seeds."""
        p = self.dir / "universe_seeds.json"
        d = json.loads(p.read_text()) if p.exists() else {}
        for ch, toks in seeds.items():
            cur = d.setdefault(ch, {})
            cur.update({t: int(now) for t in toks})
            keep = sorted(((t, ts) for t, ts in cur.items() if now - ts <= self.SEEDS_TTL_S), key=lambda x: -x[1])
            d[ch] = dict(keep[: self.SEEDS_MAX_PER_CHAIN])
        _atomic_write(p, json.dumps(d, indent=1))

    def _pool_fee(self, chain: str, pool: str) -> float:
        rpc = self.rpc_factory(chain, use_hyperrpc=False)
        return int(rpc.eth_call(pool, "0xddca3f43"), 16) / 1e6          # fee() -> hundredths of a bip

    def _register(self, a: dict) -> None:
        k = a["key"]
        chain, addr = _split(k)
        (self.dir / "snapshots").mkdir(parents=True, exist_ok=True)
        _atomic_write(self.dir / "snapshots" / f"{k.replace(':', '_')}.json", json.dumps(_snap_to_json(a["meta"], a["snap"])))
        self.metas[k], self.snaps[k] = a["meta"], a["snap"]
        if k not in self.pool_keys:
            self.pool_keys.append(k)
        self.store.insert_state(chain, addr, a["snap"].state)
        if self.store.cursor(chain, addr) is None:
            self.store.set_cursor(chain, addr, a["snap"].state.block)
        self._awaiting[k] = a
        self._alert("universe_register", pool=k, name=a.get("name"), slot=a["slot"], sigma=a.get("sigma"),
                    sigma_src=a.get("sigma_src"))

    def _activate_registered(self) -> None:
        eng = self.engine
        for k, a in list(self._awaiting.items()):
            chain, addr = _split(k)
            cur = self.store.cursor(chain, addr)
            if cur is None or eng.now < a["snap"].state.ts or self.store.block_ts(chain, cur) < eng.now:
                continue
            rec = {"t": int(eng.now), "kind": "add_pool", "pool": k, "slot": a["slot"], "sigma": a.get("sigma"),
                   "risky": a.get("risky"), "baseline": a.get("baseline")}
            with open(self._journal_path(), "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")
            if a.get("baseline") and a.get("risky"):
                self._dyn_baselines[(chain, a["risky"])] = a["baseline"]
            eng.add_pool(k, a["slot"], int(eng.now), sigma_seed=a.get("sigma"))
            del self._awaiting[k]
            self._alert("pool_added", pool=k, name=a.get("name"), slot=a["slot"], engine_ts=int(eng.now))

    # ------------------------------------------------------------------ tick-map coverage
    COV_MARGIN_TICKS, COV_RETRY_S = 3000, 600.0

    def _coverage_tick(self, now: float) -> None:
        """A pool whose price nears the edge of its covered bitmap words (registration snapshot: +-9200 ticks) gets the
        missing words of a fresh +-9200 window read from chain at one block, journaled (kind=extend_cov) and merged by
        the replayer once it is past that block, so rebuilds stay deterministic. Without it, swaps through uncovered
        ticks replay unmatched (M4a C17: AGT +97%, 25 unmatched)."""
        read = getattr(self.snapshotter, "coverage_snapshot", None)
        if read is None:
            return
        eng = self.engine
        for k, words in eng.coverage_needs(self.COV_MARGIN_TICKS).items():
            if now - self._cov_wall.get(k, -1e18) < self.COV_RETRY_S:
                continue
            self._cov_wall[k] = now
            chain = _split(k)[0]
            try:
                st, bm, tk = read(self._rpc(chain), self.metas.get(k) or eng.ctx[k].meta, words)
            except Exception as e:  # noqa: BLE001 - retried after COV_RETRY_S; counted like any RPC error
                self._rpc_error(chain, f"coverage {k}", e, now)
                continue
            if not eng.extend_coverage(k, st.block, bm, tk):
                continue                               # replay already past the read block (cannot happen live)
            rec = {"t": int(eng.now), "kind": "extend_cov", "pool": k, "block": st.block,
                   "bitmap": {str(w): v for w, v in bm.items()},
                   "ticks": {str(t): dataclasses.asdict(v) for t, v in tk.items()}}
            with open(self._journal_path(), "a") as f:
                f.write(json.dumps(rec) + "\n")
            self._alert("coverage_extended", pool=k, block=st.block, tick=eng.ctx[k].rp.tick, words=len(bm),
                        initialized_ticks=len(tk))

    # ------------------------------------------------------------------ live target (owner decision 2026-10-17)
    LIVE_BOOK = ("main", "primary", "dust")
    _LIVE_KINDS = ("open", "remint", "reenter", "exit")

    def live_target(self) -> dict:
        """Latest open / remint / reenter / exit of the main slot's primary dust-scale book of the slot's ACTIVE pool, as the
        target the live follower reconciles the real position to (backups keep primary books too, for scoring: their
        actions are never targets). `wall` lets the follower refuse to act on a silent runner."""
        eng = self.engine
        slot, arm, scale = self.LIVE_BOOK
        active = eng._active.get(slot)
        last = next((e for e in reversed(eng.ledger.entries) if e.kind in self._LIVE_KINDS and
                     (e.key.slot, e.key.pool, e.key.arm, e.key.scale) == (slot, active, arm, scale)), None)
        out = {"engine_now": int(eng.now), "wall": int(self.clock()), "halted": bool(getattr(eng.ks, "halted", False)),
               "active": active, "paper": None, "switch": None}
        # the slot's last pool switch and its cause (C82 review round 2): a kill can move the slot to a backup that is
        # already open, so the target is an ordinary open there (flat False) - the follower must still exit the pool it
        # holds as a kill exit
        sw = next((h for h in reversed(eng.slot_active_history) if h["slot"] == slot and h.get("prev")), None)
        if sw is not None:
            out["switch"] = {"ts": int(sw["ts"]), "prev": sw["prev"], "pool": sw["pool"], "reason": sw["reason"]}
        key = BookKey(slot, active, arm, scale)
        mk = eng.book_mark(key) if key in eng.ledger.books else None
        if mk is not None:      # cumulative paper book mark: the live reconciliation diffs two of these (window basis)
            out["paper"] = {"pool": active, "ts": int(mk.ts), "equity": mk.equity, "hodl": mk.hodl, "fees": mk.fees,
                            "costs": mk.costs, "a0": mk.a0, "a1": mk.a1, "u0": mk.u0, "u1": mk.u1}
        if last is None:
            return {**out, "id": None, "ts": None, "kind": None, "pool": None, "tick_lower": None, "tick_upper": None,
                    "flat": True}
        tl, tu = last.data.get("tick_lower"), last.data.get("tick_upper")
        return {**out, "id": f"{last.ts}:{last.kind}:{last.key.pool}:{tl}:{tu}", "ts": int(last.ts), "kind": last.kind,
                "pool": last.key.pool, "tick_lower": tl, "tick_upper": tu,
                "flat": last.kind == "exit" or last.key.pool != out["active"]}

    # ------------------------------------------------------------------ alerts from the engine
    def _engine_alerts(self) -> None:
        eng = self.engine
        for i in range(self.state["kill_alerted"], len(eng.kill_log)):
            e = eng.kill_log[i]
            self._alert("kill_event", engine_ts=e.ts, pool=e.slot, trigger=e.trigger, level=e.level.value,
                        value=e.value, threshold=e.threshold, detail=e.detail)
            if (e.level.value == "none" and e.slot and e.trigger in ("liquidity_drop", "tvl_drop_24h")
                    and str(e.detail).startswith("ALERT: pool_drop_soft ")):
                # Persist the one-shot request before the next step.  A restart keeps
                # it, while the kill_alerted cursor prevents replaying old episodes.
                pending = self.state.setdefault("soft_alert_quote_pending", [])
                if e.slot not in pending:
                    pending.append(e.slot)
        self.state["kill_alerted"] = len(eng.kill_log)
        hist = eng.slot_active_history
        for i in range(self.state["switch_alerted"], len(hist)):
            h = hist[i]
            if h["reason"] != "T0":
                self._alert("slot_switch", engine_ts=h["ts"], slot=h["slot"], prev=h["prev"], pool=h["pool"],
                            reason=h["reason"])
        self.state["switch_alerted"] = len(hist)
        # unmatched swaps = the replayed pool diverged from chain (fees misattributed inside those swaps): alert at
        # 1, 2, 4, 8, ... per pool so a persistent divergence is visible without flooding
        seen = self.state.setdefault("unmatched_alerted", {})
        for k, c in eng.ctx.items():
            n = c.rp.n_unmatched
            if n < seen.get(k, 0):
                seen[k] = n                            # rebuilt under new code: shorter history
            if n and n >= 2 * seen.get(k, 0) and n > seen.get(k, 0):
                self._alert("replay_unmatched", pool=k, unmatched=n, untracked_tick_updates=c.rp.ticks.untracked_updates,
                            last=(c.rp.discrepancies[-1] if c.rp.discrepancies else "")[:300])
                seen[k] = n
        if getattr(eng.ks, "halted", False) and not self.state.get("halt_alerted"):
            self._alert("halt_all", engine_ts=eng.now)
            self.state["halt_alerted"] = True
        elif not getattr(eng.ks, "halted", False):
            self.state["halt_alerted"] = False

    def _feed_alerts(self, now: float) -> None:
        stale_s = float(self.risk_cfg["kill"]["feed_stale_s"])
        for c in self.chains:
            age = now - self._last_state_ok.get(c, now)
            stale = age > stale_s
            if stale and not self._stale[c]:
                self._alert("feed_stale", chain=c, age_s=round(age), threshold_s=stale_s)
            elif not stale and self._stale[c]:
                self._alert("feed_recovered", chain=c)
            self._stale[c] = stale

    # ------------------------------------------------------------------ status
    def _owner_status(self) -> dict:
        eng = self.engine
        prefix = f"python -m lpbot.ops.cli --state-dir {shlex.quote(str(self.dir))} owner "
        suffix = " --note '<owner reason>'"
        slots, pools = {}, {}
        for name in eng.slot_by_name:
            line = eng._management.lines.get(name) if eng._management is not None else None
            if eng.ks.is_held(name) or (line is not None and line.held):
                slots[name] = {"held": True, "ledger_line_armed": None if line is None else line.armed,
                               "release": prefix + "resume-slot " + shlex.quote(name) + suffix}
        for pool in eng.slot_pools:
            if eng.ks.is_held(pool):
                pools[pool] = {"held": True, "kill_level": eng.ks.level(pool, eng.now).value,
                               "cooldown_until": eng.ks.cooldown_until(pool),
                               "release": prefix + "resume-pool " + shlex.quote(pool) + suffix}
        result = {"halted": eng.ks.halted, "held_slots": slots, "held_pools": pools,
                  "release_halt": prefix + "reset-halt" + suffix if eng.ks.halted else None}
        if eng.ks.layers_active(eng.now):
            alert = eng.ks.drawdown_alert
            # Advisory constraints on manual approvals; normal main-slot trading/following is unaffected (R2).
            result["portfolio_drawdown_alert"] = (None if alert is None else
                {**alert, "no_live_increase": True, "no_new_live_slot": True,
                 "acknowledge": prefix + "reset-halt" + suffix})
            result["live_slot_risk"] = {"slot": eng.live_slot, "scale": eng.risk_scale, "arm": "primary",
                "peak_usd": eng.ks._live_peak, "equity_usd": eng.ks._live_equity,
                "drawdown": (None if not eng.ks._live_peak or eng.ks._live_equity is None else
                             1 - eng.ks._live_equity / eng.ks._live_peak),
                "threshold": eng.ks.k.get("live_slot_drawdown_exit", .12),
                "release": prefix + "resume-slot " + shlex.quote(eng.live_slot) + suffix}
        return result

    def status(self) -> dict:
        eng, now = self.engine, self.clock()
        out: dict = {"generated_at": int(now), "generated_iso": _iso(now), "paper_mode": True}
        if self.state.get("management_activation_warnings"):
            out["management_activation_warnings"] = self.state["management_activation_warnings"]
        if eng is None:
            out["engine"] = None
        else:
            ws = week_start_of(eng.now)
            a, b = max(ws, eng.start_ts), eng.now
            out.update(engine={"ts": eng.now, "iso": _iso(eng.now), "start_ts": eng.start_ts, "week_start": _iso(ws),
                               "events_applied": eng.n_events, "halted": bool(getattr(eng.ks, "halted", False))})
            owner = self._owner_status()
            if owner["halted"] or owner["held_slots"] or owner["held_pools"] or self._owner_records or eng.ks.layers_active(eng.now):
                out["owner_controls"] = owner
            slots = {}
            for s in eng.slots:
                act = eng.active_pool(s.name)
                ctx = eng.ctx[act]
                info: dict = {"class": s.klass, "active_pool": act,
                              "pair": f"{ctx.meta.token0.symbol}/{ctx.meta.token1.symbol}", "tick": ctx.rp.tick,
                              "scales": {}, "kill_level": eng.slot_level(s.name, act, eng.now).value,
                              "kill_levels": {p: eng.slot_level(s.name, p, eng.now).value for p in
                                              eng.members[s.name]}}
                bk = eng.ledger.books.get(BookKey(s.name, act, "primary", eng.risk_scale))
                info["book_state"] = None if bk is None else bk.state
                if bk is not None and bk.position is not None:
                    tl, tu = bk.position.tick_lower, bk.position.tick_upper
                    d = ctx.meta.token0.decimals - ctx.meta.token1.decimals
                    info["position"] = {"tick_lower": tl, "tick_upper": tu, "liquidity": bk.position.liquidity,
                                        "price_lower": 1.0001 ** tl * 10.0 ** d, "price_upper": 1.0001 ** tu * 10.0 ** d}
                    info["in_range"] = tl <= ctx.rp.tick < tu
                else:
                    info["position"], info["in_range"] = None, None
                for sc in eng.scales:
                    key = BookKey(s.name, act, "primary", sc)
                    if key not in eng.ledger.books:
                        continue
                    book = eng.ledger.books[key]
                    if book.position is not None:
                        tl, tu = book.position.tick_lower, book.position.tick_upper
                        d = ctx.meta.token0.decimals - ctx.meta.token1.decimals
                        position = {"tick_lower": tl, "tick_upper": tu, "liquidity": book.position.liquidity,
                                    "price_lower": 1.0001 ** tl * 10.0 ** d, "price_upper": 1.0001 ** tu * 10.0 ** d}
                        in_range = tl <= ctx.rp.tick < tu
                    else:
                        position, in_range = None, None
                    # Management coalesces unchanged checks; the last receipt can precede the current week.
                    last_decision = next((d for d in reversed(eng.decisions) if tuple(d["key"]) == key), None)
                    mk = eng.book_mark(key)
                    w = eng.slot_window(s.name, "primary", sc, a, b)
                    # equity = the ACTIVE POOL's shadow book (its own $1000 start); slot_equity adds the engine's switch
                    # offset (risk scale only), i.e. the slot's continuous equity across switches (C66, E14)
                    off = eng._slot_off.get(s.name) if sc == eng.risk_scale else None
                    info["scales"][sc] = {
                        "equity": None if mk is None else mk.equity,
                        "slot_equity": None if mk is None or off is None else mk.equity + off,
                        "wtd_net_pct": None if w is None else w["net_pct"], "wtd_fee_pct": None if w is None else w["fee_pct"],
                        "wtd_cost_pct": None if w is None else w["cost_pct"], "wtd_hodl_pct": None if w is None else w["hodl_pct"],
                        "wtd_net_usd": None if w is None else w["net"], "wtd_fees_usd": None if w is None else w["fees"],
                        "wtd_costs_usd": None if w is None else w["costs"],
                        "position": position, "in_range": in_range, "last_decision": last_decision}
                ld = next((d for d in reversed(eng.decisions) if d["key"][1] == act and d["key"][2] == "primary"
                           and d["key"][3] == eng.risk_scale), None)
                info["last_decision"] = ld
                slots[s.name] = info
            out["slots"] = slots
            out["portfolio"] = {}
            for sc in eng.scales:
                w = eng.portfolio_window("primary", sc, a, b)
                out["portfolio"][sc] = None if w is None else {k: w.get(k) for k in (
                    "equity_a", "net", "fees", "costs", "hodl", "total", "net_pct", "fee_pct", "cost_pct", "hodl_pct",
                    "total_pct")}
            out["lifetime"] = lifetime(eng)
            p1 = pa1(eng, b)
            out["pa1"] = {"pass": p1["pass"], "gate_scale": p1["gate_scale"]}
            out["rotation"] = self._rotation_status(eng)
            wide = eng.wide_shadow_metadata()
            if wide:
                out["wide_shadow"] = wide
            out["replay_health"] = {"unmatched": sum(v["unmatched"] for v in eng.replay_health().values()),
                                    "discrepancies": sum(v["discrepancies"] for v in eng.replay_health().values())}
        feeds = {}
        stale_s = float(self.risk_cfg["kill"]["feed_stale_s"])
        for c in self.chains:
            st = None
            if self.store is not None:
                with self.store.lock:
                    r = self.store.db.execute("SELECT MAX(ts), MAX(block) FROM states WHERE chain=?", (c,)).fetchone()
                st = r
            ok = self._last_state_ok.get(c)
            feeds[c] = {"last_state_ts": None if st is None else st[0], "last_state_block": None if st is None else st[1],
                        "last_poll_ok_age_s": None if ok is None else round(self.clock() - ok, 1),
                        "stale": bool(ok is not None and self.clock() - ok > stale_s),
                        "polls": self.state["polls"].get(c), "errors": dict(self.state["errors"].get(c, {})),
                        "reorgs": len(self._ev_pollers[c].reorgs) if c in self._ev_pollers else 0,
                        "rpc_price_disagreement": self._disagree.get(c)}
            if c == "bsc":
                feeds[c].update(self._logs_fallback.status() if self._logs_fallback is not None else {
                    "logs_source": "hyperrpc" if self.use_hyperrpc else "publicnode",
                    "logs_source_since": self._logs_started, "hyper_calls": 0})
        out["feeds"] = feeds
        out["counters"] = {k: self.state.get(k) for k in ("steps", "step_errors", "risk_refreshes", "kill_alerted",
                                                           "switch_alerted")}
        out["recent_alerts"] = list(self.alerts_tail)[-10:]
        return out

    @staticmethod
    def render_status_md(s: dict) -> str:
        f = lambda v, nd=2: "n/a" if v is None else f"{v:+.{nd}f}"  # noqa: E731
        L = [f"# lpbot paper status ({s['generated_iso']})", "", "PAPER MODE: no transaction is ever sent.", ""]
        for warning in s.get("management_activation_warnings",[]):
            L += [f"CONFIG WARNING: management slot {warning['slot']} was enabled with since={warning['since']}; "
                  "historical decisions may be rewritten. Set the deployment UTC together with enabled:true.", ""]
        e = s.get("engine")
        if not e:
            return "\n".join(L + ["Engine not started yet (waiting for the first safe time)."]) + "\n"
        L.append(f"Engine time {e['iso']} (started {_iso(e['start_ts'])}); week-to-date from {e['week_start']}; "
                 f"{e['events_applied']} events replayed; halted: {e['halted']}.")
        owner = s.get("owner_controls")
        if owner is not None:
            L += ["", "## Owner holds", f"HALT_ALL: {owner['halted']}."]
            if owner["release_halt"]:
                L.append(f"Release halt: `{owner['release_halt']}`")
            alert = owner.get("portfolio_drawdown_alert")
            if alert is not None:
                L.append(f"Portfolio drawdown ALERT: {alert['drawdown']:.2%}; advisory: do not approve capital "
                         "increases or new live slots; existing live slot follows normally. "
                         f"Acknowledge: `{alert['acknowledge']}`")
            for kind, holds in (("slot", owner["held_slots"]), ("pool", owner["held_pools"])):
                for name, info in holds.items():
                    L.append(f"- Held {kind} {name}: `{info['release']}`")
            if owner["held_slots"] or owner["held_pools"]:
                L.append("Owner release keeps existing cooldowns and active risk conditions in force.")
        L += ["", "## Slots", "| slot | active pool | range / in range | slot equity | pool book equity | wtd net % | fees USD | costs USD | hodl % | kill | last decision |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
        for name, i in s["slots"].items():
            for sc, v in i["scales"].items():
                pos = v["position"]
                rng = "none" if pos is None else f"[{pos['tick_lower']},{pos['tick_upper']}) {'IN' if v['in_range'] else 'OUT'}"
                ld = v["last_decision"]
                lds = "n/a" if ld is None else f"{_iso(ld['ts'])} {ld['action']} ({ld.get('reason', '')})"
                L.append(f"| {name}/{sc} | {i['pair']} {i['active_pool'].split(':')[1][:10]} | {rng} | "
                         f"{'n/a' if v.get('slot_equity') is None else format(v['slot_equity'], '.2f')} | "
                         f"{'n/a' if v['equity'] is None else format(v['equity'], '.2f')} | {f(v['wtd_net_pct'])} | "
                         f"{f(v['wtd_fees_usd'])} | {f(v['wtd_costs_usd'])} | {f(v['wtd_hodl_pct'])} | "
                         f"{i['kill_level']} | {lds} |")
        L += ["", "## Portfolio (week-to-date, primary arm)", "| scale | net % | fee % | cost % | hodl % | net USD |", "|---|---|---|---|---|---|"]
        for sc, v in s["portfolio"].items():
            L.append(f"| {sc} | " + (" | ".join(["n/a"] * 5) if v is None else
                                     f"{f(v['net_pct'])} | {f(v['fee_pct'])} | {f(v['cost_pct'])} | {f(v['hodl_pct'])} | {f(v['net'])}") + " |")
        L.append(f"\nPA1 (informational): {s['pa1']['pass']} at scale {s['pa1']['gate_scale']}.")
        for arm, meta in s.get("wide_shadow", {}).items():
            L.append(f"{arm}: enabled_at={meta['enabled_at'] or 'not recorded'}; history before deployment is replay backfill "
                     f"(calculation starts {_iso(meta['calculation_start_ts'])}).")
        if s.get("lifetime"):
            L += ["", "## Lifetime (primary arm, USD)",
                  "| scale / slot | start UTC | days | principal | equity | P&L | P&L % | fees | costs | net vs hodl | price effect |",
                  "|---|---|---|---|---|---|---|---|---|---|---|"]
            for scale, data in s["lifetime"].items():
                for name, v in [("portfolio", data["portfolio"]), *data["slots"].items()]:
                    L.append(f"| {scale}/{name} | {v['start_iso'] or 'n/a'} | "
                             + " | ".join(f(v[k]) for k in ("days", "principal_usd", "equity_usd", "pnl_usd", "pnl_pct",
                                                            "fees_usd", "costs_usd", "net_usd", "hodl_usd")) + " |")
        for slot, rv in (s.get("rotation") or {}).items():
            L += ["", f"## Rotation: {slot} (trailing {rv['window_h']} h, primary arm, risk scale)",
                  "best gated net by chain: " + ", ".join(f"{c} {f(v)}" for c, v in rv["best_net_by_chain"].items())
                  + "; net_w (window basis, C27): " + ", ".join(f"{c} {f(v)}" for c, v in (rv.get("best_net_w_by_chain") or {}).items())
                  + f"; retired dynamic pools: {len(rv.get('retired') or [])}",
                  ""]
            sk = "score" if rv.get("score", "net") != "net" else "net"
            if sk == "score":
                L += [f"decision score: {rv['score']} (since {rv.get('score_since') or 'start'}); rows sorted by it", ""]
            L += ["| pool | chain | net % | net_w % | fee % |" + (" score % |" if sk == "score" else "") + " gates ok | active |",
                  "|---|---|---|---|---|" + ("---|" if sk == "score" else "") + "---|---|"]
            for pk, r in sorted(rv["pools"].items(), key=lambda kv: -(kv[1].get(sk) if kv[1].get(sk) is not None else -1e9)):
                L.append(f"| {r['pair']} {pk.split(':')[1][:10]} | {r['chain']} | {f(r['net'], 3)} | {f(r.get('net_w'), 3)} | {f(r['fee'], 3)} | "
                         + (f"{f(r.get('score'), 3)} | " if sk == "score" else "")
                         + f"{r['gate_ok']} | {'**yes**' if r['active'] else ''} |")
        L += ["", "## Feed health"]
        for c, v in s["feeds"].items():
            L.append(f"- {c}: last state {_iso(v['last_state_ts'])} (block {v['last_state_block']}), last ok poll "
                     f"{v['last_poll_ok_age_s']} s ago, stale={v['stale']}, polls {v['polls']}, errors "
                     f"{v['errors'].get('total')} (consecutive {v['errors'].get('consecutive')}), reorgs {v['reorgs']}")
        if s["recent_alerts"]:
            L += ["", "## Recent alerts"] + [f"- {a['iso']} {a['kind']} " + json.dumps({k: v for k, v in a.items()
                                                                                    if k not in ("ts", "iso", "kind")}, default=str)[:200]
                                           for a in s["recent_alerts"]]
        return "\n".join(L) + "\n"

    def write_status(self) -> dict:
        s = self.status()
        self.write_portfolio_daily()
        _atomic_write(self.dir / "status.json", json.dumps(s, indent=1, default=str))
        _atomic_write(self.dir / "status.md", self.render_status_md(s))
        self.state["last_status_wall"] = self.clock()
        return s

    def write_portfolio_daily(self) -> None:
        if self.engine is None:
            return
        # The replay cache is authoritative. Publish every changed snapshot atomically, including growth:
        # appending in place could expose a partial row to readers. Compare bytes so invalid encoding in a
        # damaged file cannot prevent repair or the following status publication.
        text = "".join(json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
                       for row in getattr(self.engine, "_portfolio_daily", ()))
        path = self.dir / "portfolio_daily.jsonl"
        previous = path.read_bytes() if path.exists() else None
        if previous == text.encode("utf-8"):
            return
        _atomic_write(path, text)

    # ------------------------------------------------------------------ weekly
    @staticmethod
    def week_label(ws: int) -> str:
        y, w, _ = datetime.fromtimestamp(ws, timezone.utc).isocalendar()
        return f"{y}-W{w:02d}"

    def write_weekly(self, engine=None, ts: int | None = None) -> Path:
        """Write the report of the week containing `ts` (default: the current engine week; partial -> `.partial`)."""
        eng = engine or self.engine
        ws = week_start_of(eng.now if ts is None else ts)
        rep = weekly_report(eng, ws)
        name = self.week_label(ws) + (".partial" if rep["partial"] else "")
        (self.dir / "weekly").mkdir(parents=True, exist_ok=True)
        md = render_markdown(rep)
        _atomic_write(self.dir / "weekly" / f"{name}.md", md)
        _atomic_write(self.dir / "weekly" / f"{name}.json", json.dumps(rep, indent=1, default=str))
        if self.store is not None and not rep["partial"]:
            with self.store.lock:
                self.store.db.execute("INSERT OR REPLACE INTO weekly(week_start, json) VALUES(?,?)",
                                      (_iso(ws), json.dumps(rep, default=str)))
        return self.dir / "weekly" / f"{name}.md"

    def _weekly_check(self) -> list[Path]:
        eng = self.engine
        cur = week_start_of(eng.now)
        last = self.state["last_weekly_ws"]
        first = max(week_start_of(eng.start_ts), (last + WEEK) if last is not None else 0)
        out = []
        ws = first
        while ws < cur:                      # every completed week not yet reported (engine caught up over a boundary)
            out.append(self.write_weekly(ts=ws))
            self._alert("weekly_report", week=self.week_label(ws), path=str(out[-1]))
            self.state["last_weekly_ws"] = ws
            ws += WEEK
        return out

    # ------------------------------------------------------------------ main step
    def step(self) -> dict:
        """One iteration: poll feeds (per cadence/backoff), advance the engine to the safe time, inject observations,
        raise alerts, write status/weekly outputs. Never raises on RPC errors."""
        self._open()
        requests = self._owner_snapshot()  # one immutable batch; mid-step arrivals wait for the next step
        now = self.clock()
        polled = self._poll(now)
        target = self._advance(owner_pending=bool(requests))
        owner_results = []
        if requests:
            if self.engine is None:
                self.engine = self.build_engine(restore_owner_barrier=True)
                self._checkpoint_initial_barrier()
            self._initial_barrier_checkpoint(self._journal())
            self._run_engine_until(self.engine.now)  # fixed live/replay barrier BEFORE any same-step injection
        res: dict = {"polled": polled, "target": target, "engine_now": None, "risk": None, "weekly": []}
        if self.engine is not None:
            self._universe_tick(now)
            self._coverage_tick(now)
            self._inject_feed_obs()
            if now - self.state["last_risk_wall"] >= self.risk_refresh_s:
                res["risk"] = self.refresh_risk()
                # The regular round already re-quoted the pool.  Do not retain a
                # newly queued soft-alert request merely to quote every pool twice.
                self.state.pop("soft_alert_quote_pending", None)
            elif self.state.get("soft_alert_quote_pending"):
                res["soft_exit_quote"] = self._refresh_soft_exit_quotes()
            owner_results += self._owner_tick(now, requests)
            if owner_results:
                res["owner"] = owner_results
            self._engine_alerts()
            _atomic_write(self.dir / "live_target.json", json.dumps(self.live_target(), indent=1))
            res["weekly"] = [str(p) for p in self._weekly_check()]
            res["engine_now"] = self.engine.now
        self._feed_alerts(now)
        self.state["steps"] += 1
        if now - self.state["last_status_wall"] >= self.status_every_s or res["weekly"] or owner_results:
            self.write_status()
        self._save_state()
        return res

    # ------------------------------------------------------------------ loop
    def close(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = None

    def stop(self) -> None:
        self.stop_event.set()

    def _wait_poll(self, seconds: float) -> None:
        deadline = time.monotonic() + max(0.2, seconds)
        while not getattr(self, "_signal_stop", False) and not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.stop_event.wait(min(0.5, remaining))
        if getattr(self, "_signal_stop", False):
            self.stop_event.set()

    def run(self, hours: float | None = None, install_signals: bool = True) -> None:
        """Loop `step()` until `hours` elapsed (clock time) or stop(); SIGINT/SIGTERM finish the current step first."""
        self.ensure_init()
        self._signal_stop = False
        if install_signals and threading.current_thread() is threading.main_thread():
            def _on_signal(*_):
                # Never call threading.Event.set() from a signal handler: it can self-deadlock on Event._cond._lock
                # when the signal interrupts stop_event.wait() on the main thread.
                self._signal_stop = True
            for sg in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sg, _on_signal)
        t_end = None if hours is None else self.clock() + hours * 3600
        self._alert("runner_start", state_dir=str(self.dir), hyperrpc=self.use_hyperrpc)
        try:
            while not self._signal_stop and not self.stop_event.is_set() and (t_end is None or self.clock() < t_end):
                t0 = time.monotonic()
                try:
                    self.step()
                except Exception as e:  # noqa: BLE001 - keep the loop alive, count and alert
                    self.state["step_errors"] = self.state.get("step_errors", 0) + 1
                    self._alert("step_error", error=secrets.redact(f"{type(e).__name__}: {e}")[:300])
                if self._signal_stop or self.stop_event.is_set():
                    break
                period = min(float(self.chains_cfg[c].get("poll_seconds", 3)) for c in self.chains)
                self._wait_poll(period - (time.monotonic() - t0))
        finally:
            if self._signal_stop:
                self.stop_event.set()
            try:
                if self.engine is not None:
                    self.write_status()
                self._save_state()
            finally:
                self._alert("runner_stop", reason="signal/stop" if self.stop_event.is_set() else "deadline")
                self.close()
