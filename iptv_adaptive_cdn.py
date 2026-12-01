"""Opt-in bounded CDN race with exclusive worker leases per HLS timeline.

All operations are under the registry lock. MultiGateway still owns the
subscription permits; workers are never opened outside its admission gate.
"""
from __future__ import annotations

import secrets
import time

from iptv_cdn_failover import FailoverMux, SESSION_IDLE_SECONDS

PROBE_LIMIT = 3
STEADY_LIMIT = 2
PROBE_SECONDS = 12.0
BAD_RESERVE_SECONDS = 25.0
RETRY_SECONDS = 120.0


class AdaptivePool:
    def __init__(self, registry):
        self.registry = registry

    @staticmethod
    def _live(pair):
        manager, worker = pair
        with manager.lock:
            return (manager.active.get(worker.channel.id) is worker
                    and not worker.gateway.stop.is_set()
                    and not worker.finished.is_set())

    def _drop(self, tuning, slot, reason):
        pair = tuning.sources.pop(slot, None)
        if pair:
            tuning.unavailable[slot] = {"state": reason}
            self.registry._release_unused([pair])

    def _options(self, tuning, now):
        reg = self.registry
        home, owner = tuning.mux.home_slot, tuning.manager
        wanted = owner.channels[tuning.mux.channel_id]
        rows = sorted(reg.store.all(), key=lambda row: (row["slot"] != home, row["slot"]))
        for row in rows:
            slot = row["slot"]
            if slot in tuning.sources or tuning.reserve_retry_after.get(slot, 0) > now:
                continue
            route = reg.routes.get(row["token"])
            if not route:
                continue
            manager = route[0]
            if any(reg._same_subscription(manager, other)
                   for other, _ in tuning.sources.values()):
                continue
            cid = wanted.id if manager is owner else reg._matching_channel_id(owner, manager, wanted)
            if cid is not None:
                yield slot, manager, cid

    def _open(self, tuning, slot, manager, cid):
        reg = self.registry
        # A worker cannot be leased by two independent viewer timelines.
        # Distinct channels in a multi-stream subscription remain allowed.
        leased = {w for other in reg.tunings.values()
                  for _, w in other.sources.values()}
        with manager.lock:
            manager.sweep_locked()
            existing = manager.active.get(cid)
            if existing is not None and (existing in leased or not existing.standby
                    or existing.pinned or existing.pending_requests or existing.gateway.stop.is_set()
                    or existing.finished.is_set()):
                return False
            worker = manager.start(cid, standby=True, count_denial=False)
            if worker is None:
                return False
            tuning.sources[slot] = (manager, worker)
            tuning.unavailable.pop(slot, None)
            return True

    def _fill(self, tuning, limit, now):
        for slot, manager, cid in self._options(tuning, now):
            if len(tuning.sources) >= limit:
                break
            self._open(tuning, slot, manager, cid)

    @staticmethod
    def _quality(slot, worker, home):
        h = FailoverMux._health(worker)
        ratio = h["transfer_ratio"]
        return (h["switch_ready"], h["stable"], h["fresh"],
                ratio is not None, -(ratio if ratio is not None else 0),
                h["buffer_seconds"] or 0, slot == home, -slot)

    def _reclaim_one(self, tuning, now):
        """Admission may reclaim a probe/reserve, never selected or sole source."""
        reg = self.registry
        options = list(self._options(tuning, now))
        donors = []
        for other in reg.tunings.values():
            if other is tuning or len(other.sources) <= 1:
                continue
            for slot, (manager, worker) in other.sources.items():
                if worker is other.mux.source_stream or not worker.standby:
                    continue
                if worker.pinned or worker.pending_requests or not self._live((manager, worker)):
                    continue
                if not any(candidate is manager for _, candidate, _ in options):
                    continue
                # A third probe is cheaper to sacrifice than the only backup.
                donors.append((len(other.sources) <= 2,
                               self._quality(slot, worker, other.mux.home_slot),
                               other, slot, manager))
        for _, _, other, old_slot, manager in sorted(donors, key=lambda row: row[:2]):
            if len(other.sources) <= 1:
                continue
            pair = other.sources.get(old_slot)
            if pair is None or pair[1] is other.mux.source_stream:
                continue
            self._drop(other, old_slot, "RECLAIMED_FOR_VIEWER")
            for slot, candidate, cid in options:
                if candidate is manager and self._open(tuning, slot, candidate, cid):
                    return True
        return False

    def refresh(self, tuning, now, *, admitting=False):
        for slot, pair in list(tuning.sources.items()):
            if not self._live(pair):
                self._drop(tuning, slot, "WORKER_STOPPED")
            else:
                manager, worker = pair
                with manager.lock:
                    worker.accessed = now
        limit = PROBE_LIMIT if tuning.adaptive_probe_until is None or now < tuning.adaptive_probe_until else STEADY_LIMIT
        self._fill(tuning, limit, now)
        if not tuning.sources and (admitting or tuning.mux.history):
            if self._reclaim_one(tuning, now):
                self._fill(tuning, limit, now)

    def _settle(self, tuning, now):
        mux = tuning.mux
        if mux.source_stream is None:
            return
        if tuning.adaptive_probe_until is None:
            tuning.adaptive_probe_until = now + PROBE_SECONDS
        others = [(slot, worker) for slot, (_, worker) in tuning.sources.items()
                  if worker is not mux.source_stream]
        if len(others) > 1:
            all_measured = all((FailoverMux._health(worker)["transfer_samples"] or 0) >= 3
                               for _, worker in others)
            if all_measured or now >= tuning.adaptive_probe_until:
                keep = max(others, key=lambda item: self._quality(*item, mux.home_slot))[0]
                for slot, _ in others:
                    if slot != keep:
                        self._drop(tuning, slot, "PROBE_LOST")
                tuning.adaptive_probe_until = now
        # Rotate only a persistently unhealthy unused backup. Keep a working
        # selected source even if the latest measurements favor another CDN.
        if now >= tuning.adaptive_probe_until:
            for slot, worker in others:
                if slot not in tuning.sources:
                    continue
                health = FailoverMux._health(worker)
                if health["switch_ready"]:
                    tuning.adaptive_bad_since.pop(slot, None)
                elif now - tuning.adaptive_bad_since.setdefault(slot, now) >= BAD_RESERVE_SECONDS:
                    tuning.reserve_retry_after[slot] = now + RETRY_SECONDS
                    tuning.adaptive_bad_since.pop(slot, None)
                    self._drop(tuning, slot, "UNSTABLE_RESERVE")

    def playlist(self, tuning, token, now):
        self.refresh(tuning, now)
        mux = tuning.mux
        candidates = tuning.candidates()
        # Prefer the first *proven* playable candidate. Do not delay a ready
        # stable reserve just to finish a race. If the startup budget is
        # exhausted, a playable but unproven source may be better than 503.
        if mux.source_stream is None and not mux.history:
            health = [FailoverMux._health(worker) for _, worker in candidates]
            budget = max(0, tuning.manager.startup_wait - 0.5)
            if (not any(h["stable"] for h in health)
                    and len(candidates) > 1 and now - tuning.adaptive_started < budget):
                return None
        raw = mux.playlist(token, candidates, now=now, usage={}, allow_fresh_start=True)
        if raw:
            self._settle(tuning, now)
        return raw

    def select(self, home, owner, wanted, key, player, now, tuning_type, checkpoint_type, denial):
        reg = self.registry
        current = reg.tunings.get(key)
        if current is not None and current.mux.channel_id == wanted.id:
            current.note_player(player, now)
            if isinstance(key, tuple):
                reg._note_multi_device(key, player, now)
            self.refresh(current, now)
            return current.mux, current.candidates()

        # Preserve existing logical output limits and avoid cancelling another
        # device's viewing session. Only an explicit retune may retire its own.
        retiring = []
        if current is not None:
            if any(p != player and now - seen < SESSION_IDLE_SECONDS
                   for p, seen in current.players.items()):
                owner.record_capacity_denial(denial)
                return None, []
            retiring.append(key)
        if isinstance(key, tuple):
            cabin = [(k, other) for k, other in reg.tunings.items()
                     if other.mux.home_slot == home and k != key]
            for k, other in cabin:
                if ((isinstance(player, str) and player in other.players)
                        or owner.max_streams == 1):
                    if not any(p != player and now - seen < SESSION_IDLE_SECONDS
                               for p, seen in other.players.items()):
                        retiring.append(k)
            if sum(k not in retiring for k, _ in cabin) >= owner.max_streams:
                owner.record_capacity_denial(denial)
                return None, []
        for old_key in retiring:
            reg._end_tuning(old_key)

        cid = wanted.id
        mux_key = (home, cid)
        saved = reg._checkpoint_for(key) if isinstance(key, tuple) else reg.checkpoints.get(key)
        resuming = saved is not None and saved.channel_id == cid
        mux = reg.failovers.get(mux_key)
        new_mux = mux is None
        if new_mux:
            first = reg.next_sequences.get(mux_key, 1)
            if resuming:
                first = max(first, saved.sequence_limit)
            mux = FailoverMux(home_slot=home, channel_id=cid, channel_name=wanted.name,
                              first_sequence=first)
            if resuming:
                mux.discontinuity_sequence = saved.sequence_limit
            history = reg.history[home].get(cid)
            if history:
                mux.switches = history.switches
                mux.switch_events = history.events.copy()
        checkpoint = saved if resuming else checkpoint_type(cid, secrets.token_bytes(32))
        tuning = (tuning_type(mux, owner, checkpoint, player_limit=32)
                  if isinstance(key, tuple) else tuning_type(mux, owner, checkpoint))
        tuning.adaptive_started = now
        tuning.note_player(player, now)
        reg.tunings[key] = tuning
        self.refresh(tuning, now, admitting=True)
        if not tuning.sources:
            reg.tunings.pop(key, None)
            owner.record_capacity_denial(denial)
            return None, []
        if not new_mux:
            mux.restart_session(now)
        checkpoint.reserve(reg._checkpoint_path(key), mux.next_sequence)
        reg.checkpoints[key] = checkpoint
        reg.failovers[mux_key] = mux
        reg.next_sequences.pop(mux_key, None)
        reg.history[home].pop(cid, None)
        if isinstance(key, tuple):
            reg._note_multi_device(key, player, now)
        return mux, tuning.candidates()
