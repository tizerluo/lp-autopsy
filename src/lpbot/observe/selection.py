"""Deterministic successful-scan membership; callers journal scans before applying them."""
import hashlib


from lpbot.observe import config as obs_config


class Selection:
    def __init__(self, cfg):
        self.cfg = cfg
        self.seen = {}
        self.latest = {}
        self.pools = {}
        self.meme_pools = {}
        self.v4_pools = {}
        self.episodes = {}
        self.failed_scans = {}

    def scan(self, record):
        if not self.validate(record):
            return False
        chain, ts = record["chain"], record["scan_ts"]
        identity = chain, ts
        self.seen[identity] = record
        self.latest[chain] = ts
        if not record["success"]:
            self.failed_scans[chain] = self.failed_scans.get(chain, 0) + 1
            return True
        self._successful_scan(record)
        return True

    def validate(self, record):
        chain, ts = record["chain"], record["scan_ts"]
        if not isinstance(chain, str) or type(ts) is not int or type(record.get("success")) is not bool:
            raise ValueError("invalid discovery scan header")
        identity = chain, ts
        if identity in self.seen:
            if self.seen[identity] != record:
                raise ValueError("conflicting observation scan identity")
            return False
        if ts < (self.cfg["since_ts"] or 0):
            return False
        if chain in self.latest and ts <= self.latest[chain]:
            raise ValueError("nonmonotone observation scans")
        for kind in ("steady", "wash"):
            if not isinstance(record.get(kind), list) or any(not isinstance(row, dict)
                    or not isinstance(row.get("key"), str) or not row["key"].startswith(chain + ":") for row in record[kind]):
                raise ValueError("invalid discovery scan rows")
        for extra in ("meme", "v4"):
            if extra in record:
                if not isinstance(record[extra], list) or any(not isinstance(row, dict)
                        or not isinstance(row.get("key"), str) or not row["key"].startswith(chain + ":") for row in record[extra]):
                    raise ValueError("invalid discovery scan rows")
        return True

    def _update_track(self, store, chain, ts, present):
        for key in set(present) | {k for k in store if k.startswith(chain + ":")}:
            value = store.setdefault(key, {"streak": 0, "missing": 0, "qualified_ts": None, "row": None,
                                           "drop_qualified_ts": None, "invalidated_ts": None})
            row = present.get(key)
            if row is None:
                value.update(streak=0, missing=value["missing"] + 1, qualified_ts=None)
                if value["missing"] >= self.cfg["drop_streak"] and value["drop_qualified_ts"] is None:
                    value["drop_qualified_ts"] = ts
                continue
            suspect = row.get("identity_suspect") is True or row.get("invalidated") is True
            count = row.get("valid_sample_count")
            eligible = type(count) is int and count >= self.cfg["min_valid_samples"] and not suspect
            value.update(row=row, missing=0, streak=value["streak"] + 1 if eligible else 0, drop_qualified_ts=None)
            value["invalidated_ts"] = (value["invalidated_ts"] or ts) if suspect else None
            if not eligible:
                value["qualified_ts"] = None
            elif value["streak"] >= self.cfg["min_streak"] and value["qualified_ts"] is None:
                value["qualified_ts"] = ts

    def _successful_scan(self, record):
        chain, ts = record["chain"], record["scan_ts"]
        present = {row["key"]: row for row in record["steady"] + record["wash"]}
        self._update_track(self.pools, chain, ts, present)
        if obs_config.meme_active(self.cfg, ts):
            meme_present = {row["key"]: row for row in (record.get("meme") or []) if row["key"] not in present}
            self._update_track(self.meme_pools, chain, ts, meme_present)
        if obs_config.v4_active(self.cfg, ts):
            v4_present = {row["key"]: row for row in (record.get("v4") or []) if row["key"] not in present}
            self._update_track(self.v4_pools, chain, ts, v4_present)

    def active(self):
        return {episode["pool"]: episode for episode in self.episodes.values() if episode.get("retired_ts") is None}

    def admissions(self, exclude=frozenset()):
        current = self.active()
        counts, meme_counts, v4_counts = {}, {}, {}
        default_active, meme_active_n, v4_active_n = 0, 0, 0
        for pool, ep in current.items():
            chain = pool.split(":")[0]
            track = ep.get("track")
            if track == "meme":
                meme_counts[chain] = meme_counts.get(chain, 0) + 1
                meme_active_n += 1
            elif track == "v4":
                v4_counts[chain] = v4_counts.get(chain, 0) + 1
                v4_active_n += 1
            else:
                counts[chain] = counts.get(chain, 0) + 1
                default_active += 1
        result = []
        chosen = set()
        for key, value in sorted(self.pools.items(), key=lambda item: (item[1]["qualified_ts"] or float("inf"), item[0])):
            if value["qualified_ts"] is None or key in current or key in exclude:
                continue
            if self.episode_id(key, value["qualified_ts"]) in self.episodes:
                continue
            chain = key.split(":")[0]
            if counts.get(chain, 0) >= self.cfg["max_pools_per_chain"] or default_active + len(result) >= self.cfg["max_pools_total"]:
                continue
            result.append({"pool": key, "qualified_ts": value["qualified_ts"], "row": value["row"]})
            chosen.add(key)
            counts[chain] = counts.get(chain, 0) + 1
        meme_added = 0
        max_mp_chain = self.cfg.get("max_meme_pools_per_chain", 3)
        max_mp_total = self.cfg.get("max_meme_pools_total", 6)
        for key, value in sorted(self.meme_pools.items(), key=lambda item: (item[1]["qualified_ts"] or float("inf"), item[0])):
            if value["qualified_ts"] is None or key in current or key in exclude or key in chosen:
                continue
            if self.episode_id(key, value["qualified_ts"]) in self.episodes:
                continue
            chain = key.split(":")[0]
            if meme_counts.get(chain, 0) >= max_mp_chain or meme_active_n + meme_added >= max_mp_total:
                continue
            result.append({"pool": key, "qualified_ts": value["qualified_ts"], "row": value["row"], "track": "meme"})
            chosen.add(key)
            meme_counts[chain] = meme_counts.get(chain, 0) + 1
            meme_added += 1
        v4_added = 0
        max_v4_chain = self.cfg.get("max_v4_pools_per_chain", 3)
        max_v4_total = self.cfg.get("max_v4_pools_total", 6)
        for key, value in sorted(self.v4_pools.items(), key=lambda item: (item[1]["qualified_ts"] or float("inf"), item[0])):
            if value["qualified_ts"] is None or key in current or key in exclude or key in chosen:
                continue
            if self.episode_id(key, value["qualified_ts"]) in self.episodes:
                continue
            chain = key.split(":")[0]
            if v4_counts.get(chain, 0) >= max_v4_chain or v4_active_n + v4_added >= max_v4_total:
                continue
            result.append({"pool": key, "qualified_ts": value["qualified_ts"], "row": value["row"], "track": "v4"})
            chosen.add(key)
            v4_counts[chain] = v4_counts.get(chain, 0) + 1
            v4_added += 1
        return result

    def retirements(self):
        result = []
        for key, episode in self.active().items():
            track = episode.get("track")
            store = self.meme_pools if track == "meme" else (self.v4_pools if track == "v4" else self.pools)
            value = store.get(key)
            row = value.get("row") if value else None
            if row and (row.get("identity_suspect") is True or row.get("invalidated") is True):
                result.append((episode["id"], value["invalidated_ts"], "invalidated"))
            elif value and value["drop_qualified_ts"] is not None:
                result.append((episode["id"], value["drop_qualified_ts"], "dropped"))
        return result

    @staticmethod
    def episode_id(pool, qualified_ts):
        return hashlib.sha256(f"{pool}:{qualified_ts}".encode()).hexdigest()[:24]
