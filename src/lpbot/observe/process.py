"""Standalone observation process: owns every store, snapshot, journal, risk state and output it uses.

No PaperRunner instance, production-store reader, signer, notifier or live target is constructed here.
"""
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import signal
import threading
import time

from lpbot import config
from lpbot.chain import abi, snapshot
from lpbot.chain.rpc import Rpc
from lpbot.feeds import StatePoller, Store
from lpbot.observe.logs import BatchLogs
from lpbot.observe import config as settings
from lpbot.observe.selection import Selection
from lpbot.observe.state import append, atomic_json, atomic_text, ensure_directory, read_lines
from lpbot.ops.runner import _snap_from_json, _snap_to_json
from lpbot.paper import StoreSource
from lpbot.paper.observation import ObservationEngine
from lpbot.paper.ledger import pcts
from lpbot.paper.weekly import week_start_of
from lpbot.risk import gates
from lpbot.rotation.onchain_universe import deployments
from lpbot.types import TickInfo
from lpbot.v4.codec import V4_DEPLOYMENTS, is_v4_dex, is_v4_pool_id
from lpbot.v4.snapshot import v4_checkpoint, v4_coverage_snapshot, v4_full_snapshot, v4_pool_meta


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


class ObservationJournalError(BaseException):
    """Do not continue observing after an ambiguous durable write; a fresh process replays the journal."""


class ObservationProcess:
    def __init__(self, state_dir, cfg_dir=None, *, history_path=None, rpc_factory=Rpc,
                 snapshotter=snapshot, risk_reader=gates, clock=time.time, use_hyperrpc=False):
        self.dir = Path(state_dir)
        self.cfg_dir = Path(cfg_dir) if cfg_dir else config.CONFIG_DIR
        self.cfg = settings.load(self.cfg_dir)
        history = Path(history_path) if history_path else Path(self.cfg["history_path"])
        self.history_path = history if history.is_absolute() else config.ROOT / history
        self.rpc_factory, self.snapshotter, self.risk_reader = rpc_factory, snapshotter, risk_reader
        self.clock, self.use_hyperrpc = clock, use_hyperrpc
        self.store = None
        self.lock = None
        self.journal = []
        self.selection = Selection(self.cfg)
        self.engines, self.packets = {}, {}
        self.metas, self.snaps, self.rpcs, self.pollers = {}, {}, {}, {}
        self.next_poll, self.next_state, self.last_risk, self.last_coverage = {}, {}, {}, {}
        self.errors, self.attempts = {}, {}
        self.history_offset = 0
        self.future_scans = []
        self.last_week = None
        self.last_report_wall = -1e30
        self.stop_event = threading.Event()
        self.last_step_seconds = 0.0
        self.emitted_kills = set()
        self.journal_failed = False
        self.data_gaps, self.backfill_last, self.last_checkpoint = {}, {}, {}
        self.progress = {}
        self.reports_dirty = False

    @property
    def enabled(self):
        return settings.active(self.cfg, self.clock())

    def _record(self, value):
        if self.journal_failed:
            raise ObservationJournalError("observation journal requires process restart")
        try:
            append(self.dir / "journal.jsonl", value)
        except Exception as error:
            self.journal_failed = True
            raise ObservationJournalError("observation journal durability failed; stopping") from error
        self.journal.append(value)
        self._apply_selection(value)

    def _apply_selection(self, value):
        kind = value["kind"]
        if kind == "settings":
            self.selection.cfg = value["config"]
        elif kind == "scan":
            self.selection.scan(value["scan"])
        elif kind == "admit":
            self.selection.episodes[value["id"]] = dict(value)
        elif kind == "retire_requested":
            self.selection.episodes[value["id"]]["retire_requested"] = value
            if value["reason"] == "factory_mismatch":
                pool = self.selection.episodes[value["id"]]["pool"]
                member = self.selection.pools[pool]
                member.update(streak=0, qualified_ts=None, invalidated_ts=value["t"])
                member["row"] = {**member["row"], "invalidated": True}
        elif kind == "retire":
            self.selection.episodes[value["id"]].update(retired_ts=value["t"])
        elif kind == "advance":
            self.last_checkpoint[value["id"]] = value["t"]
        elif kind == "data_gap":
            self.data_gaps[value["pool"]] = value
        elif kind == "gap_filled":
            self.data_gaps.pop(value["pool"], None)
        elif kind == "backfill_post":
            for pool in value["pools"]:
                self.backfill_last[f"{value['chain']}:{pool}"] = value["wall"]
        elif kind == "source_reanchor":
            chain, pool = value["pool"].split(":")
            cursor = self.store.cursor(chain,pool)
            if cursor is None or cursor < value["new_block"]:
                self.store.set_cursor(chain,pool,value["new_block"])

    def _open(self):
        if self.store is not None:
            return
        forbidden = [config.ROOT.parent / "m4/paper_state", config.ROOT.parent / "m4/live_state"]
        target = self.dir.resolve()
        if any(target == p.resolve() or p.resolve() in target.parents for p in forbidden) or (self.dir / "runner_state.json").exists():
            raise ValueError("observe requires its own state directory")
        ensure_directory(self.dir)
        self.lock = (self.dir / ".lock").open("a+")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            self.lock = None
            raise RuntimeError("another observation process owns this state") from None
        self.chains_cfg = config.load("chains", self.cfg_dir)
        self.store = Store(self.dir / "lpbot.sqlite")
        self.store.db.execute("PRAGMA synchronous=FULL")
        self.selection = Selection(self.cfg)
        self.data_gaps, self.backfill_last, self.last_checkpoint = {}, {}, {}
        self.journal = read_lines(self.dir / "journal.jsonl")
        for value in self.journal:
            self._apply_selection(value)
        progress_path = self.dir / "progress.json"
        self.progress = json.loads(progress_path.read_text()) if progress_path.exists() else {}
        if self.progress.get("journal_records", 0) > len(self.journal):
            raise ValueError("observation progress precedes its journal dependency")
        alerts = read_lines(self.dir / "alerts.log")
        self.emitted_kills = {value["event_id"] for value in alerts if value.get("event_id")}
        self.errors = {}
        for value in alerts:
            if value.get("kind") == "observe_error":
                group = f"{value['key']}:{value['stage']}"
                self.errors[group] = self.errors.get(group, 0) + 1
        for path in (self.dir / "snapshots").glob("*.json"):
            meta, snap = _snap_from_json(json.loads(path.read_text()))
            self.metas[f"{meta.chain}:{meta.address}"], self.snaps[f"{meta.chain}:{meta.address}"] = meta, snap
        if not self.journal or self.selection.cfg != self.cfg:
            self._record({"kind": "settings", "t": int(self.clock()), "config": self.cfg})

    def _error(self, key, stage, error):
        group = f"{key}:{stage}"
        self.errors[group] = self.errors.get(group, 0) + 1
        append(self.dir / "alerts.log", {"kind": "observe_error", "ts": int(self.clock()),
               "key": key, "stage": stage, "error_class": type(error).__name__})

    def _rpc(self, chain):
        if chain not in self.rpcs:
            self.rpcs[chain] = self.rpc_factory(chain, use_hyperrpc=False)
        return self.rpcs[chain]

    def _ingest(self):
        if self.history_path.exists():
            if self.history_path.stat().st_size < self.history_offset:
                self.history_offset = 0
            with self.history_path.open("rb") as handle:
                handle.seek(self.history_offset)
                while True:
                    line = handle.readline()
                    if not line or not line.endswith(b"\n"):
                        break
                    self.future_scans.append(json.loads(line))
                    self.history_offset = handle.tell()
        pending = []
        for value in self.future_scans:
            if value["scan_ts"] > self.clock():
                pending.append(value)
                continue
            identity = value["chain"], value["scan_ts"]
            if identity in self.selection.seen:
                if self.selection.seen[identity] != value:
                    raise ValueError("discovery history changed after journaling")
                continue
            if value["scan_ts"] < self.cfg["since_ts"]:
                continue
            if not self.selection.validate(value):
                continue
            self._record({"kind": "scan", "t": value["scan_ts"], "scan": value})
            self._retirement_intents()
        self.future_scans = pending

    def _retirement_intents(self):
        for identity, ts, reason in self.selection.retirements():
            if "retire_requested" not in self.selection.episodes[identity]:
                # A scanner may publish its start timestamp after this engine has already advanced past it.
                effective = max(ts, self.engine(identity).now)
                self._record({"kind": "retire_requested", "id": identity, "t": effective, "reason": reason,
                              "qualifying_scan_ts": ts, "observed_wall": int(self.clock())})

    def _snapshot(self, key, dex, *, fresh=False, init_entry=None):
        needed = self._needed()
        if key in self.snaps and not fresh and key in needed:
            return
        chain, pool = key.split(":")
        rpc = self._rpc(chain)
        if is_v4_dex(dex):
            dep = V4_DEPLOYMENTS.get(chain)
            if dep is None or dep["protocol"] != dex or not is_v4_pool_id(pool):
                raise ValueError("unknown v4 observation deployment or pool_id")
            wrapped = self.chains_cfg[chain]["wrapped_native"].lower()
            meta = v4_pool_meta(rpc, chain, dex, pool, init_entry, wrapped, pool_manager=dep["pool_manager"])
            snap = v4_full_snapshot(rpc, meta, pool_manager=dep["pool_manager"])
        else:
            meta = self.snapshotter.pool_meta(rpc, dex, pool)
            if (meta.chain != chain or meta.address.lower() != pool or meta.dex != dex
                    or type(meta.fee) is not int or not 0 <= meta.fee < 1_000_000
                    or type(meta.tick_spacing) is not int or not 0 < meta.tick_spacing <= 887272
                    or any(type(t.decimals) is not int or not 0 <= t.decimals <= 255 for t in (meta.token0, meta.token1))):
                raise ValueError("invalid observation pool metadata")
            factory = abi.dec_address(rpc.eth_call(pool, abi.enc_call("factory")))
            allowed = {d["factory"] for d in deployments(self.chains_cfg)[chain] if d["dex"] == dex}
            if factory.lower() not in allowed:
                raise ValueError("observation pool factory mismatch")
            snap = self.snapshotter.full_snapshot(rpc, meta)
        cursor = self.store.cursor(chain,pool)
        if cursor is not None and snap.state.block < cursor:
            raise ValueError("observation snapshot source behind stored cursor")
        self.store.insert_state(chain, pool, snap.state)
        if cursor is None:
            self.store.set_cursor(chain, pool, snap.state.block)
        atomic_json(self.dir / "snapshots" / f"{chain}_{pool}.json", _snap_to_json(meta, snap))
        self.metas[key], self.snaps[key] = meta, snap
        if cursor is not None and key not in needed and snap.state.block > cursor:
            # No live episode uses this source during the inactive interval. New capital starts at a fresh genesis.
            self._record({"kind":"source_reanchor","pool":key,"old_cursor":cursor,
                          "new_block":snap.state.block,"t":snap.state.ts})

    def _episode_folder(self, identity):
        return self.dir / "episodes" / identity

    def _admit(self, candidate):
        pool = candidate["pool"]
        chain, _ = pool.split(":")
        row = candidate["row"]
        dex = row.get("dex")
        track = candidate.get("track", "default")
        if is_v4_dex(dex):
            dep = V4_DEPLOYMENTS.get(chain)
            if track != "v4" or dep is None or dep["protocol"] != dex:
                raise ValueError("unknown v4 observation deployment")
        elif dex not in {d["dex"] for d in deployments(self.chains_cfg)[chain]}:
            raise ValueError("unknown observation deployment")
        base = {name: deepcopy(config.load(name, self.cfg_dir)) for name in ("chains", "risk", "strategy", "targets")}
        companions = {f"{chain}:{base['chains'][chain]['usd_ref_pool'].lower()}"}
        sister = (base["risk"].get("anchors") or {}).get(pool)
        if sister:
            companions.add(sister)
        for key in sorted(companions - {pool}):
            self._snapshot(key, self.chains_cfg[key.split(":")[0]]["dex"])
        self._snapshot(pool, dex, fresh=True, init_entry=row.get("v4_init") if is_v4_dex(dex) else None)
        identity = self.selection.episode_id(pool, candidate["qualified_ts"])
        folder = self._episode_folder(identity)
        child_cfg = folder / "config"
        ensure_directory(child_cfg)
        slot_key = "satellite" if track == "meme" else "stock"
        slot_class = "meme" if track == "meme" else "stock"
        slot_ov = deepcopy((base["strategy"].get("slot_primary") or {}).get(slot_key, {}))
        widths = self.cfg["narrow_half_widths"]
        base["strategy"].update(shadow={arm:{} for arm in widths}, slot_primary={"observe": slot_ov}, rotation={}, management={"since": None})
        base["observation"] = {"narrow_half_widths": widths,
                               "max_liq_share": self.cfg["max_liq_share"],
                               "liq_share_cap_since": self.cfg["liq_share_cap_since"]}
        base["risk"]["kill"]["risk_layers_since"] = None
        base["risk"]["kill"]["live_slot"] = "observe"
        base["risk"]["anchors"] = {pool: sister} if sister else {}
        base["targets"] = {"slots": {"observe": {"cap_share": 1., "class": slot_class, "active": pool, "backups": []}}}
        for name, data in base.items():
            atomic_json(child_cfg / f"{name}.yaml", data)  # JSON is YAML; freeze the entire episode configuration.
        packet = {"pool": pool, "entered_at": self.snaps[pool].state.ts, "row": row,
                  "scales": self.cfg["scales"], "half_widths": widths,
                  "snapshots": {key: _snap_to_json(self.metas[key], self.snaps[key]) for key in companions | {pool}}}
        if track in ("meme", "v4"):
            packet["track"] = track
        if packet["entered_at"] < candidate["qualified_ts"]:
            raise ValueError("observation snapshot predates qualification")
        atomic_json(folder / "genesis.json", packet)
        digest = hashlib.sha256((folder / "genesis.json").read_bytes()).hexdigest()
        admit_rec = {"kind": "admit", "id": identity, "pool": pool, "qualified_ts": candidate["qualified_ts"],
                     "t": packet["entered_at"], "genesis_sha256": digest, "retired_ts": None}
        if track in ("meme", "v4"):
            admit_rec["track"] = track
        self._record(admit_rec)

    def _packet(self, identity):
        if identity not in self.packets:
            raw = (self._episode_folder(identity) / "genesis.json").read_bytes()
            if hashlib.sha256(raw).hexdigest() != self.selection.episodes[identity]["genesis_sha256"]:
                raise ValueError("observation genesis checksum mismatch")
            self.packets[identity] = json.loads(raw)
        return self.packets[identity]

    def _apply_engine(self, engine, value):
        kind = value["kind"]
        if kind == "advance":
            engine.run_until(value["t"])
            engine._observe_started = True
        elif kind == "risk":
            engine.run_until(value["t"])
            engine.set_external_observations(value["pool"], value["t"], **value["fields"])
        elif kind == "coverage":
            engine.extend_coverage(value["pool"], value["block"], {int(k): v for k, v in value["bitmap"].items()},
                                   {int(k): TickInfo(**v) for k, v in value["ticks"].items()})
        elif kind == "retire":
            engine.run_until(value["t"])
            engine._exit_pool(engine.observation_pool, value["t"], "observation_retired:" + value["reason"])
            engine._mark_all(value["t"], replace=True)

    def engine(self, identity, *, rebuild=False):
        if identity not in self.engines or rebuild:
            packet = self._packet(identity)
            pairs = {key: _snap_from_json(value) for key, value in packet["snapshots"].items()}
            source = StoreSource(self.store, lambda key: pairs[key][1],
                                 config.load("chains", self._episode_folder(identity) / "config"),
                                 {key: value[0] for key, value in pairs.items()})
            obs_cfg = config.load("observation", self._episode_folder(identity) / "config") if (
                self._episode_folder(identity) / "config" / "observation.yaml").exists() else {}
            max_liq_share = obs_cfg.get("max_liq_share", self.cfg["max_liq_share"])
            liq_cap_since = obs_cfg.get("liq_share_cap_since", self.cfg["liq_share_cap_since_ts"])
            engine = ObservationEngine(self._episode_folder(identity) / "config", source, pool=packet["pool"],
                                       start_ts=packet["entered_at"], scales=packet["scales"],
                                       half_width=packet.get("half_width",.0005), half_widths=packet.get("half_widths"),
                                       sigma=packet["row"].get("sigma"),
                                       max_liq_share=max_liq_share, liq_share_cap_since=liq_cap_since)
            for value in self.journal:
                if value.get("id") == identity:
                    self._apply_engine(engine, value)
            tail = self.progress.get("targets", {}).get(identity)
            if tail is not None and (tail > engine.now or not getattr(engine, "_observe_started", False)):
                engine.run_until(tail)
                engine._observe_started = True
            self.engines[identity] = engine
        return self.engines[identity]

    def _needed(self):
        return {key for episode in self.selection.active().values() for key in self._packet(episode["id"])["snapshots"]}

    def _checkpoint(self, identity, *, force=False):
        engine = self.engine(identity)
        if not getattr(engine, "_observe_started", False):
            return
        previous = self.last_checkpoint.get(identity)
        if previous is None or engine.now > previous and (force or engine.now-previous >= self.cfg["journal_checkpoint_seconds"]):
            self._record({"kind": "advance", "id": identity, "t": engine.now})

    def _save_progress(self):
        value = {"schema": 1, "journal_records": len(self.journal), "targets": {
            identity:engine.now for identity,engine in self.engines.items() if getattr(engine, "_observe_started", False)}}
        if value == self.progress:
            return
        try:
            atomic_json(self.dir / "progress.json", value)
        except Exception as error:
            self.journal_failed = True
            raise ObservationJournalError("observation progress durability failed; stopping") from error
        self.progress = value

    def _gap(self, key, first, last, reason):
        if key in self.data_gaps:
            return
        for episode in self.selection.active().values():
            if key in self._packet(episode["id"])["snapshots"]:
                self._checkpoint(episode["id"], force=True)
        self._record({"kind": "data_gap", "pool": key, "from_block": first, "to_block": last,
                      "reason": reason, "detected_wall": int(self.clock())})

    def _gap_filled(self, key, head):
        if key in self.data_gaps:
            self._record({"kind": "gap_filled", "pool": key, "through_block": head, "wall": int(self.clock())})

    def _paid_post(self, chain, pools, first, last):
        self._record({"kind": "backfill_post", "chain": chain, "pools": pools,
                      "from_block": first, "to_block": last, "wall": int(self.clock())})

    def _gaps(self, identity):
        return [self.data_gaps[key] for key in self._packet(identity)["snapshots"] if key in self.data_gaps]

    def _poll(self, now):
        needed = self._needed()
        for chain in sorted({key.split(":")[0] for key in needed}):
            if now < self.next_poll.get(chain, 0):
                continue
            rpc = self._rpc(chain)
            pools = sorted(key.split(":")[1] for key in needed if key.startswith(chain + ":"))
            try:
                head = rpc.head()
            except Exception as error:
                self._error(chain, "head", error)
                self.next_poll[chain] = now + self.cfg["poll_seconds"]
                continue
            v3_pools = [p for p in pools if not is_v4_pool_id(p)]
            v4_pools = [p for p in pools if is_v4_pool_id(p)]
            if now >= self.next_state.get(chain, 0):
                if v3_pools:
                    try:
                        StatePoller(rpc, self.store, chain, v3_pools).step()
                    except Exception as error:
                        self._error(chain, "state_batch", error)
                        for pool in v3_pools:
                            try:
                                StatePoller(rpc, self.store, chain, [pool]).step()
                            except Exception as pool_error:
                                self._error(f"{chain}:{pool}", "state", pool_error)
                if v4_pools and chain in V4_DEPLOYMENTS:
                    dep = V4_DEPLOYMENTS[chain]
                    try:
                        states = v4_checkpoint(rpc, chain, dep["protocol"], v4_pools, pool_manager=dep["pool_manager"])
                        for pid, st in zip(v4_pools, states):
                            self.store.insert_state(chain, pid, st)
                    except Exception as error:
                        self._error(chain, "state_v4_batch", error)
                        for pid in v4_pools:
                            try:
                                st = v4_checkpoint(rpc, chain, dep["protocol"], [pid], pool_manager=dep["pool_manager"])[0]
                                self.store.insert_state(chain, pid, st)
                            except Exception as pool_error:
                                self._error(f"{chain}:{pid}", "state_v4", pool_error)
                self.next_state[chain] = now + self.cfg["state_seconds"]
            poller = self.pollers.setdefault(chain, BatchLogs(self.store,rpc,chain,self.cfg,
                    gap=self._gap,filled=self._gap_filled,error=self._error,paid_post=self._paid_post,last_paid=self.backfill_last))
            count = poller.reorgs
            if v3_pools:
                poller.poll(head,v3_pools,now)
            if v4_pools and chain in V4_DEPLOYMENTS:
                dep = V4_DEPLOYMENTS[chain]
                poller.poll_v4(head, v4_pools, now, protocol=dep["protocol"], pool_manager=dep["pool_manager"])
            if poller.reorgs != count:
                self.engines.clear()
                for episode in self.selection.episodes.values():
                    episode.pop("final",None)
                self.reports_dirty = True
            self.next_poll[chain] = now + self.cfg["poll_seconds"]

    def _target(self, identity):
        blocks = []
        for key in self._packet(identity)["snapshots"]:
            chain, pool = key.split(":")
            row = self.store.db.execute("SELECT MAX(block) FROM states WHERE chain=? AND pool=?", (chain, pool)).fetchone()
            cursor = self.store.cursor(chain, pool)
            if row[0] is None or cursor is None:
                return None
            blocks.append(self.store.block_ts(chain, min(row[0], cursor)))
        return int(min(blocks) - self.cfg["lag_seconds"])

    def _risk(self, identity, now):
        if now - self.last_risk.get(identity, -1e30) < self.cfg["risk_seconds"]:
            return
        self.last_risk[identity] = now
        engine = self.engine(identity)
        self._checkpoint(identity, force=True)
        pool = engine.observation_pool
        ctx = engine.ctx[pool]
        rpc = self._rpc(ctx.meta.chain)
        index = 1 if ctx.quote_idx == 0 else 0
        token = (ctx.meta.token0, ctx.meta.token1)[index]
        fields = {}
        if not is_v4_dex(ctx.meta.dex):
            try:
                factory = abi.dec_address(rpc.eth_call(ctx.meta.address, abi.enc_call("factory")))
                allowed = {d["factory"] for d in deployments(self.chains_cfg)[ctx.meta.chain] if d["dex"] == ctx.meta.dex}
                if factory.lower() not in allowed and "retire_requested" not in self.selection.episodes[identity]:
                    self._record({"kind": "retire_requested", "id": identity, "t": engine.now, "reason": "factory_mismatch"})
            except Exception as error:
                self._error(pool, "factory_check", error)
        try:
            previous = next((value.get("baseline") for value in reversed(self.journal)
                             if value.get("id") == identity and value["kind"] == "risk" and value.get("baseline")), None)
            status = self.risk_reader.token_status(rpc, token.address, previous)
            fields.update({key: bool(status[key]) for key in ("paused", "implementation_changed") if status.get(key) is not None})
            baseline = status.get("baseline")
        except Exception as error:
            baseline = None
            self._error(pool, "token_status", error)
        balances = getattr(self.risk_reader, "pool_balances", None)
        if balances and not is_v4_dex(ctx.meta.dex):
            try:
                a0, a1 = balances(rpc, ctx.meta)
                u0, u1 = engine.u_pair(pool, engine.now)
                fields["tvl"] = float(a0 * u0 + a1 * u1)
            except Exception as error:
                self._error(pool, "tvl", error)
        if fields:
            value = {"kind": "risk", "id": identity, "pool": pool, "t": engine.now,
                     "observed_wall": int(now), "fields": fields, "baseline": baseline}
            self._record(value)
            self._apply_engine(engine, value)

    def _coverage(self, identity, now):
        read = getattr(self.snapshotter, "coverage_snapshot", None)
        if read is None or now - self.last_coverage.get(identity, -1e30) < 600:
            return
        self.last_coverage[identity] = now
        engine = self.engine(identity)
        for key, words in engine.coverage_needs(3000).items():
            try:
                self._checkpoint(identity, force=True)
                meta = engine.ctx[key].meta
                if is_v4_dex(meta.dex):
                    dep = V4_DEPLOYMENTS[meta.chain]
                    state, bitmap, ticks = v4_coverage_snapshot(self._rpc(meta.chain), meta, words, pool_manager=dep["pool_manager"])
                else:
                    state, bitmap, ticks = read(self._rpc(meta.chain), meta, words)
                if not engine.extend_coverage(key, state.block, bitmap, ticks):
                    continue
                self._record({"kind": "coverage", "id": identity, "t": engine.now, "pool": key, "block": state.block,
                              "bitmap": bitmap, "ticks": {tick: asdict(value) for tick, value in ticks.items()}})
            except Exception as error:
                self._error(key, "coverage", error)

    def _summary(self, identity, engine=None, *, start=None, end=None):
        episode = self.selection.episodes[identity]
        engine = engine or self.engine(identity)
        cutoff = engine.now if end is None else min(end, engine.now)
        books = []
        for key, book in engine.ledger.books.items():
            mark = engine.book_mark(key, cutoff)
            entries = [e for e in engine.ledger.entries if e.key == key and e.ts <= cutoff]
            initial = next((e.data["capital_usd"] for e in entries if e.kind == "open"), None)
            window = None if start is not None and cutoff < start else engine.window(key, engine.start_ts if start is None else start, cutoff)
            if mark is not None and initial is not None and window is not None and (start is None or engine.start_ts >= start):
                # A new episode's cash inflow is the starting capital, before the entry swap/gas are charged.
                window.update(equity_a=initial, equity_b=mark.equity, total=mark.equity-initial,
                              fees=mark.fees, costs=mark.costs, hodl=mark.hodl-initial,
                              net=mark.equity-mark.hodl, net_w=mark.equity-mark.hodl)
                window.update(pcts(window))
                window["net_w_pct"] = window["net_w"] / initial * 100
            last = next((e for e in reversed(entries) if e.kind in ("open", "remint", "reenter", "exit")), None)
            state = "pending" if last is None else "idle" if last.kind == "exit" else "open"
            bounds = None if state != "open" else [last.data["tick_lower"], last.data["tick_upper"]]
            pnl_usd = None if mark is None or initial is None else mark.equity - initial
            base_mark = (book.mark_at(start) or next((m for m in book.marks if start <= m.ts <= cutoff), None)
                         if start is not None else next((m for m in book.marks if m.ts <= cutoff), None))
            hodl_50_50_pct = (None if mark is None or base_mark is None or base_mark.u0 <= 0 or base_mark.u1 <= 0
                              else 0.5 * (mark.u0 / base_mark.u0 - 1.0 + mark.u1 / base_mark.u1 - 1.0) * 100.0)
            tot_pct = (window.get("total_pct") if window is not None and window.get("total_pct") is not None
                       else (None if pnl_usd is None or not initial else pnl_usd / initial * 100.0))
            alpha_50_50_pct = None if tot_pct is None or hodl_50_50_pct is None else tot_pct - hodl_50_50_pct
            pos_liq = None if state != "open" else last.data.get("liquidity")
            liq_share = None if not pos_liq or mark is None or mark.liq <= 0 else pos_liq / mark.liq
            dilution_factor = None if liq_share is None else 1.0 / (1.0 + liq_share)
            dilution_adj_pnl_usd = (None if pnl_usd is None or dilution_factor is None or mark is None
                                    else pnl_usd - mark.fees * (1.0 - dilution_factor))
            books.append({"arm": key.arm, "scale": key.scale, "allocation_usd": book.capital, "deposited_usd": initial,
                          "state": state, "mark": None if mark is None else asdict(mark), "window": window,
                          "pnl_usd": pnl_usd,
                          "fees_usd": None if mark is None else mark.fees, "costs_usd": None if mark is None else mark.costs,
                          "hodl_50_50_pct": hodl_50_50_pct, "alpha_50_50_pct": alpha_50_50_pct,
                          "liq_share": liq_share, "dilution_factor": dilution_factor,
                          "dilution_adj_pnl_usd": dilution_adj_pnl_usd,
                          "n_open": sum(e.kind == "open" for e in entries), "n_remint": sum(e.kind == "remint" for e in entries),
                          "n_exit": sum(e.kind == "exit" for e in entries), "range": bounds})
        self._annotate_same_ranges(books,engine.narrow_half_widths)
        out = {"id": identity, "pool": episode["pool"], "name": self._packet(identity)["row"].get("name"),
               "qualified_ts": episode["qualified_ts"], "entered_at": episode["t"],
               "retired_ts": episode.get("retired_ts"), "engine_now": engine.now, "books": books,
               "retire_reason": (episode.get("retire_requested") or {}).get("reason"),
               "retire_qualifying_scan_ts": (episode.get("retire_requested") or {}).get("qualifying_scan_ts"),
               "data_cutoff": cutoff, "data_complete": not self._gaps(identity) and (end is None or cutoff >= end or episode.get("retired_ts") is not None),
               "data_gap": self._gaps(identity), "accounting_stopped": bool(self._gaps(identity)),
               "replay_health": engine.replay_health(),
               "fee_mismatches": sum(book.fee_mismatch for book in engine.ledger.books.values()),
               "kill_log": [asdict(event) for event in engine.kill_log]}
        if episode.get("track") in ("meme", "v4"):
            out["track"] = episode["track"]
        return out

    @staticmethod
    def _annotate_same_ranges(books,widths):
        order=lambda arm:(-widths[arm],arm)
        reference=min(widths,key=order)
        for book in books:
            arm=book["arm"]
            if arm=="primary" or arm not in widths or arm==reference or book["range"] is None:
                continue
            matches=[other["arm"] for other in books if other["arm"] in widths and other["arm"]!="primary"
                     and other["scale"]==book["scale"] and other["range"]==book["range"]]
            representative=min(matches,key=order)
            book["same_range_as"]=None if representative==arm else representative

    def status(self):
        episodes = []
        for identity, value in sorted(self.selection.episodes.items()):
            if value.get("retired_ts") is not None and "final" not in value:
                value["final"] = self._summary(identity)
            episodes.append(value["final"] if value.get("retired_ts") is not None else self._summary(identity))
        res = {"observation_only": True, "since": self.cfg["since"], "ts": int(self.clock()), "episodes": episodes,
               "selection": self.selection.pools, "failed_scans": self.selection.failed_scans,
               "errors": self.errors, "last_step_seconds": self.last_step_seconds,
               "hyper_backfill_posts": sum(v["kind"] == "backfill_post" for v in self.journal)}
        if self.selection.meme_pools:
            res["meme_selection"] = self.selection.meme_pools
        if self.selection.v4_pools:
            res["v4_selection"] = self.selection.v4_pools
        return res

    @staticmethod
    def render(value):
        weekly = "start" in value
        pnl_label = "期间 P&L USD" if weekly else "累计 P&L USD"
        lines = ["# 观察池（独立纸面进程）", "", "每个 admission episode 独立本金；各臂/档为独立反事实，不合并为组合收益。", "",
                 f"| episode | pool | 达标 UTC | 入选 UTC | 退出 UTC | arm | scale | 实际入金 USD | {pnl_label} | 50/50 超额 % | L占比 | fee USD | cost USD |",
                 "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
        for episode in value["episodes"]:
            for book in episode["books"]:
                period = book.get("window") or {}
                pnl = period.get("total") if weekly else book["pnl_usd"]
                fees = period.get("fees") if weekly else book["fees_usd"]
                costs = period.get("costs") if weekly else book["costs_usd"]
                a50 = book.get("alpha_50_50_pct")
                lsh = book.get("liq_share")
                cells = [episode["id"], episode["pool"], iso(episode["qualified_ts"]), iso(episode["entered_at"]),
                         None if episode["retired_ts"] is None else iso(episode["retired_ts"]),
                         book["arm"] + (f"（取整后与 {book['same_range_as']} 相同）" if book.get("same_range_as") else ""), book["scale"], book["deposited_usd"],
                         pnl, None if a50 is None else f"{a50:+.2f}%", None if lsh is None else f"{lsh*100:.2f}%", fees, costs]
                lines.append("| " + " | ".join(str(cell) if cell is not None else "N/A" for cell in cells) + " |")
        gaps = [(episode,gap) for episode in value["episodes"] for gap in episode.get("data_gap", [])]
        if gaps:
            lines.extend(["", "## data_gap：停止记账"])
            for episode,gap in gaps:
                lines.append(f"- {episode['id']} {gap['pool']} blocks {gap['from_block']}..{gap['to_block']}: {gap['reason']}")
        return "\n".join(lines) + "\n"

    def write_status(self):
        if not self.enabled:
            return {"enabled": False}
        value = self.status()
        for episode in value["episodes"]:
            for index, event in enumerate(episode["kill_log"]):
                identity = f"{episode['id']}:{index}"
                if identity not in self.emitted_kills:
                    append(self.dir / "alerts.log", {"kind": "observe_kill", "event_id": identity,
                           "episode": episode["id"], "ts": event["ts"], "event": event})
                    self.emitted_kills.add(identity)
        atomic_json(self.dir / "status.json", value)
        atomic_text(self.dir / "status.md", self.render(value))
        return value

    def report(self, ts=None):
        if not self.enabled:
            return {"enabled": False}
        self._open()
        stamp = int(self.clock()) if ts is None else ts
        start = week_start_of(stamp)
        value = {"observation_only": True, "start": start, "end": min(stamp, start + 7 * 86400), "episodes": []}
        for identity, episode in self.selection.episodes.items():
            if episode["t"] > value["end"] or episode.get("retired_ts") is not None and episode["retired_ts"] < start:
                continue
            value["episodes"].append(self._summary(identity, start=start, end=value["end"]))
        directory = self.dir / "weekly"
        ensure_directory(directory)
        label = datetime.fromtimestamp(start, timezone.utc).strftime("%G-W%V")
        atomic_json(directory / (label + ".json"), value)
        atomic_text(directory / (label + ".md"), self.render(value))
        return value

    def step(self):
        if not self.enabled:
            return {"enabled": False}
        if self.journal_failed:
            raise ObservationJournalError("observation journal requires process restart")
        began = time.monotonic()
        self._open()
        now = self.clock()
        try:
            self._ingest()
        except Exception as error:
            self._error("history", "ingest", error)
        self._retirement_intents()
        tried = set()
        while True:
            candidates = self.selection.admissions(exclude=tried)
            if not candidates:
                break
            candidate = candidates[0]
            key = candidate["pool"]
            tried.add(key)
            if now - self.attempts.get(key, -1e30) < self.cfg["state_seconds"]:
                continue
            self.attempts[key] = now
            try:
                self._admit(candidate)
            except Exception as error:
                self._error(key, "admit", error)
        self._poll(now)
        for episode in list(self.selection.active().values()):
            identity = episode["id"]
            try:
                if self._gaps(identity):
                    continue
                engine = self.engine(identity)
                target = self._target(identity)
                if target is None or target < engine.now:
                    continue
                requested = episode.get("retire_requested")
                if requested:
                    target = min(target, requested["t"])
                if target > engine.now or not getattr(engine, "_observe_started", False):
                    engine.run_until(target)
                    engine._observe_started = True
                    self._checkpoint(identity)
                if requested and engine.now >= requested["t"]:
                    value = {"kind": "retire", "id": identity, "t": requested["t"], "reason": requested["reason"]}
                    self._checkpoint(identity, force=True)
                    self._record(value)
                    try:
                        self._apply_engine(engine, value)
                    except Exception:
                        self.engines.pop(identity, None)
                        raise
                else:
                    self._risk(identity, now)
                    self._coverage(identity, now)
            except Exception as error:
                self._error(episode["pool"], "advance", error)
        self.last_step_seconds = time.monotonic() - began
        self._save_progress()
        result = self.write_status()
        if self.reports_dirty:
            # A revised Swap can change an already-published hourly decision, including a closed week's report.
            ends = [json.loads(path.read_text())["end"] for path in (self.dir / "weekly").glob("*.json")]
            for end in ends:
                self.report(end)
            self.last_report_wall = -1e30
            self.reports_dirty = False
        week = week_start_of(int(now))
        if self.last_week != week or now - self.last_report_wall >= self.cfg["state_seconds"]:
            if self.last_week is not None and self.last_week != week:
                self.report(week - 1)
            self.report(int(now))
            self.last_week = week
            self.last_report_wall = now
        return result

    def close(self):
        if self.store is not None:
            if not self.journal_failed:
                for identity in list(self.engines):
                    self._checkpoint(identity, force=True)
                self._save_progress()
            self.store.close()
            self.store = None
        if self.lock is not None:
            self.lock.close()
            self.lock = None
        self.engines.clear()
        self.packets.clear()
        self.metas.clear()
        self.snaps.clear()
        self.pollers.clear()
        self.history_offset = 0
        self.future_scans = []

    def _wait_poll(self, seconds: float) -> None:
        deadline = time.monotonic() + max(.2, seconds)
        while not getattr(self, "_signal_stop", False) and not self.stop_event.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            self.stop_event.wait(min(0.5, remaining))
        if getattr(self, "_signal_stop", False):
            self.stop_event.set()

    def run(self, hours=None, install_signals=True):
        if not self.enabled:
            return
        self._signal_stop = False
        if install_signals and threading.current_thread() is threading.main_thread():
            def _on_signal(*_):
                # Never call threading.Event.set() from a signal handler (self-deadlock on Event._cond._lock).
                self._signal_stop = True
            for signum in (signal.SIGINT, signal.SIGTERM):
                signal.signal(signum, _on_signal)
        end = None if hours is None else self.clock() + hours * 3600
        try:
            while not self._signal_stop and not self.stop_event.is_set() and (end is None or self.clock() < end):
                started = time.monotonic()
                try:
                    self.step()
                except Exception as error:
                    if self.store is None:
                        raise
                    self._error("process", "step", error)
                if self._signal_stop or self.stop_event.is_set():
                    break
                self._wait_poll(self.cfg["poll_seconds"] - (time.monotonic() - started))
        finally:
            if self._signal_stop:
                self.stop_event.set()
            self.close()
