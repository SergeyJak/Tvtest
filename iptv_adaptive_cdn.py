"""Opt-in bounded CDN race with exclusive worker leases per HLS timeline.

All operations are under the registry lock. MultiGateway still owns the
subscription permits; workers are never opened outside its admission gate.
"""
from __future__ import annotations

import secrets
import time

from iptv_cdn_failover import FailoverMux, PUBLISH_STALL_SECONDS, SESSION_IDLE_SECONDS

PROBE_LIMIT = 3
STEADY_LIMIT = 2
PROBE_SECONDS = 12.0
STARTUP_NO_PROGRESS_SECONDS = 10.0
BAD_RESERVE_SECONDS = 25.0
RETRY_SECONDS = 120.0
WARM_CAPACITY_RETRY_SECONDS = 5.0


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
            _, worker = pair
            # This applies to every pruning path (lost/unhealthy probes,
            # reclaims and rotations). A stop signal doesn't end upstream I/O.
            if (worker.gateway.stop.is_set() and not worker.finished.is_set()
                    and worker not in tuning.adaptive_startup_draining):
                tuning.adaptive_startup_draining.append(worker)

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

    def snapshot(self, home, owner, wanted, tuning=None):
        """Explain admission across every configured allocation, not only home.

        Shared subscription counters are counted once. Never expose source
        URLs, tokens, viewer identifiers, or provider channel IDs.
        """
        reg = self.registry
        rows = reg.store.all()
        managers = {row["slot"]: reg.routes[row["token"]][0] for row in rows
                    if row["token"] in reg.routes}
        leased = {w for other in reg.tunings.values() if other is not tuning
                  for _, w in other.sources.values()}
        groups = {}
        local = {}
        for slot, manager in managers.items():
            with manager.lock:
                gate = manager.session_slots
                draining = sum(w.owns_session for w in manager.draining_reserves)
                local[slot] = (len(manager.active), manager.max_streams, draining)
                key = gate if gate is not None else manager
                if key not in groups:
                    if gate is not None:
                        with gate.condition:
                            used, limit = gate.in_use, gate.limit
                    else:
                        used, limit = len(manager.active), manager.max_streams
                    groups[key] = {"used": used, "limit": limit, "draining": 0, "slots": []}
                groups[key]["draining"] += draining
                groups[key]["slots"].append(slot)
        slots = {}
        for row in rows:
            slot = row["slot"]
            manager = managers.get(slot)
            if manager is None:
                slots[str(slot)] = {"state": "NOT_CONFIGURED"}
                continue
            active, local_limit, draining = local[slot]
            group = groups[manager.session_slots if manager.session_slots is not None else manager]
            info = {"active_count": active, "max_streams": local_limit,
                    "subscription_active": group["used"],
                    "subscription_limit": group["limit"],
                    "subscription_draining": group["draining"],
                    "subscription_slots": group["slots"]}
            cid = wanted.id if manager is owner else reg._matching_channel_id(owner, manager, wanted)
            if cid is None:
                state = "NO_UNIQUE_CHANNEL_MATCH"
            elif tuning is not None and slot in tuning.sources:
                state = "LEASED_FOR_REQUEST"
            elif tuning is not None and any(reg._same_subscription(manager, other)
                                           for other, _ in tuning.sources.values()):
                state = "SAME_SUBSCRIPTION"
            elif manager.stop.is_set():
                state = "MANAGER_STOPPED"
            elif tuning is not None and tuning.reserve_retry_after.get(slot, 0) > time.monotonic():
                state = "RESERVE_COOLDOWN"
            else:
                with manager.lock:
                    worker = manager.active.get(cid)
                    if worker is not None and (worker in leased or not worker.standby
                                               or worker.pinned or worker.pending_requests):
                        state = "CHANNEL_IN_USE"
                    elif worker is not None and not worker.gateway.stop.is_set() and not worker.finished.is_set():
                        state = "AVAILABLE"
                    elif worker is not None:
                        state = "DRAINING"
                    elif active >= local_limit:
                        state = "LOCAL_STREAM_LIMIT"
                    elif group["used"] < group["limit"]:
                        state = "AVAILABLE"
                    elif group["used"] == group["limit"] and group["draining"]:
                        state = "DRAINING"
                    else:
                        state = "SUBSCRIPTION_STREAM_LIMIT"
            slots[str(slot)] = {**info, "state": state}
        return {"pool_capacity": sum(g["limit"] for g in groups.values()),
                "pool_active_permits": sum(g["used"] for g in groups.values()),
                "pool_draining": sum(g["draining"] for g in groups.values()),
                "pool_slots": slots}

    def _denial(self, owner, wanted, denial, reason, tuning=None):
        owner.record_capacity_denial(denial)
        if denial is not None:
            denial.update(admission_reason=reason,
                          **self.snapshot(owner.profile_slot, owner, wanted, tuning))

    def admission_timeout(self, tuning):
        workers = [worker for _, worker in tuning.sources.values()]
        handoff_pending = (bool(workers) and tuning.adaptive_first_upstream_at is None
                           and all(w.wait_for is not None and w.upstream_started_at is None
                                   for w in workers))
        if not (tuning.adaptive_waiting or handoff_pending):
            return None
        owner = tuning.manager
        context = {"admission_reason": "POOL_ADMISSION_TIMEOUT"}
        owner.record_capacity_denial(context if owner.telemetry else None)
        if owner.telemetry:
            context.update(self.snapshot(tuning.mux.home_slot, owner,
                                         owner.channels[tuning.mux.channel_id], tuning))
        return context

    @staticmethod
    def _can_retire(other, owner, player, now):
        others = [p for p, seen in other.players.items()
                  if p != player and now - seen < SESSION_IDLE_SECONDS]
        if not others:
            return True
        # A one-output cabinet has a single anonymous playback allocation.
        # Legacy IP/UA signatures can change during retune; never interpret
        # that as a second logical TV. Distinct explicit IDs stay protected.
        return (owner.max_streams == 1 and isinstance(player, tuple)
                and all(isinstance(p, tuple) for p in others))

    def _open(self, tuning, slot, manager, cid):
        reg = self.registry
        # A worker cannot be leased by two independent viewer timelines.
        # Distinct channels in a multi-stream subscription remain allowed.
        leased = {w for other in reg.tunings.values()
                  for _, w in other.sources.values()}
        with manager.lock:
            manager.sweep_locked()
            existing = manager.active.get(cid)
            if existing is not None:
                if existing in leased or not existing.standby or existing.pinned or existing.pending_requests:
                    return False
                if existing.gateway.stop.is_set() or existing.finished.is_set():
                    # A dead unleased standby is not an occupied logical TV.
                    # Preserve its permit until the last upstream read drains.
                    manager.draining_reserves.add(existing)
                    existing.close()
                    del manager.active[cid]
            worker = manager.start(cid, standby=True, count_denial=False, verify_sequence_restarts=True)
            if worker is None:
                return False
            tuning.sources[slot] = (manager, worker)
            tuning.unavailable.pop(slot, None)
            return True

    def _fill(self, tuning, limit, now, waiting_subscriptions):
        for slot, manager, cid in self._options(tuning, now):
            if len(tuning.sources) >= limit:
                break
            if tuning.sources and manager.upstream_slots in waiting_subscriptions:
                continue
            self._open(tuning, slot, manager, cid)

    def _startup_limit(self, tuning, limit):
        # A stopped worker may still be inside a provider request. Its
        # physical permit stays occupied until it finishes. Count it against
        # the race budget too, even when the replacement uses another account.
        tuning.adaptive_startup_draining = [
            worker for worker in tuning.adaptive_startup_draining
            if not worker.finished.is_set()]
        return max(0, limit - len(tuning.adaptive_startup_draining))

    @staticmethod
    def _empty_manifest_rejection(worker):
        """Two consecutive 401/404 responses, with no downloaded video to preserve."""
        gateway = worker.gateway
        with gateway.lock:
            label = gateway.last_error
            failures = gateway.recent_upstream_failures
            if (label in ("MANIFEST_HTTP_401", "MANIFEST_HTTP_404")
                    and gateway.manifest_failure_streak >= 2
                    and len(failures) >= 2
                    and failures[-1]["type"] == failures[-2]["type"] == label
                    and not gateway.cache and gateway.last_segment_download is None):
                return label
        return None

    def _drop_rejected_probe(self, tuning, slot, *, prefix=""):
        """Recheck and stop under the same lock used to publish recovered media."""
        manager, worker = tuning.sources[slot]
        # Match the manager -> gateway order used by ordinary viewer admission.
        # The registry lock is already held, so the tuning cannot change here.
        with manager.lock, worker.gateway.lock:
            if (worker is tuning.mux.source_stream
                    or manager.active.get(worker.channel.id) is not worker
                    or not worker.standby or worker.pinned or worker.pending_requests
                    or worker.gateway.stop.is_set()):
                return None
            rejection = self._empty_manifest_rejection(worker)
            if not rejection:
                return None
            reason = prefix + rejection
            self._drop(tuning, slot, reason)
            return reason

    def _cooldown_subscription(self, tuning, failed_manager, now):
        # Per tuning/channel, not a global ban on a provider or another TV.
        reg = self.registry
        for row in reg.store.all():
            route = reg.routes.get(row["token"])
            if route is not None and reg._same_subscription(failed_manager, route[0]):
                tuning.reserve_retry_after[row["slot"]] = now + RETRY_SECONDS

    def _rotate_cold_probe(self, tuning, now, waiting_subscriptions):
        """Replace only a failed, unpublished probe when an alternative is free."""
        mux = tuning.mux
        if mux.source_stream is not None or mux.history or mux.source_slot is not None:
            return
        if len(tuning.sources) < PROBE_LIMIT or tuning.adaptive_startup_draining:
            return
        health = {slot: FailoverMux._health(worker)
                  for slot, (_, worker) in tuning.sources.items()}
        # A playable stable source must start immediately, not be delayed by
        # evaluating or replacing the losers of the initial race.
        if any(h["stable"] for h in health.values()):
            return
        stalled = []
        for slot, (_, worker) in tuning.sources.items():
            h = health[slot]
            started = worker.upstream_started_at
            if (started is None or worker.pinned or worker.pending_requests
                    or not worker.standby or h["fresh"]):
                continue
            # Long HLS segments can legitimately take more than ten seconds.
            # Count from actual provider admission, not time in a permit queue;
            # only completed video downloads reset the no-progress clock.
            age = max(0.0, now - started)
            if h["age_seconds"] is not None:
                age = min(age, max(0.0, h["age_seconds"]))
            rejection = self._empty_manifest_rejection(worker)
            if rejection or age >= max(STARTUP_NO_PROGRESS_SECONDS, h["target_seconds"]):
                stalled.append((age, self._quality(slot, worker, mux.home_slot), slot, rejection))
        if not stalled:
            return
        owner = tuning.manager
        snapshot = self.snapshot(mux.home_slot, owner, owner.channels[mux.channel_id], tuning)
        alternatives = [(slot, manager, cid) for slot, manager, cid in self._options(tuning, now)
                        if manager.upstream_slots not in waiting_subscriptions
                        and snapshot["pool_slots"].get(str(slot), {}).get("state") == "AVAILABLE"]
        if not alternatives:
            return  # Keep the existing probes; never discard the only chance.
        # Oldest lack of video progress first; ties prefer sacrificing the
        # lower-quality candidate rather than the one with more usable data.
        age, _, slot, rejection = min(stalled, key=lambda row: (not row[3], -row[0], row[1]))
        failed_manager, worker = tuning.sources[slot]
        # All aliases of the failed subscription share the same cooldown.
        # Otherwise dropping cabinet 1 would immediately admit cabinet 4
        # on the very same provider key instead of trying an independent CDN.
        if rejection:
            reason = self._drop_rejected_probe(tuning, slot, prefix="STARTUP_")
            if reason is None:
                return  # The worker recovered or was claimed during availability checks.
            self._cooldown_subscription(tuning, failed_manager, now)
        else:
            reason = "STARTUP_NO_VIDEO_PROGRESS"
            self._cooldown_subscription(tuning, failed_manager, now)
            self._drop(tuning, slot, reason)
        tuning.adaptive_startup_rotations += 1
        tuning.adaptive_last_rotation_at = now
        tuning.adaptive_rotation_delayed = not worker.finished.is_set()
        tuning.adaptive_rotation_upstream_at = None
        tuning.adaptive_rotation_old_slots = frozenset(tuning.sources)
        event = {"from_cabinet": slot, "available_replacements": [s for s, _, _ in alternatives],
                 "no_video_progress_seconds": round(age, 1)}
        tuning.adaptive_startup_events.append(event)
        if owner.telemetry is not None:
            owner.telemetry.incident(owner.telemetry_channel_id(mux.channel_id),
                                     "cdn_probe_rotated", reason,
                                     diagnostics=event)
        # Do not open the fourth physical source while the old request drains.
        self._fill(tuning, self._startup_limit(tuning, PROBE_LIMIT),
                   now, waiting_subscriptions)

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
        # Give a waiting primary admission precedence over replenishing
        # someone else's optional reserve. No sleep under the registry lock.
        waiting_subscriptions = {
            manager.upstream_slots
            for other in self.registry.tunings.values()
            if other is not tuning and other.adaptive_waiting and not other.sources
            for _, manager, _ in self._options(other, now)
        }
        limit = self._startup_limit(tuning, limit)
        self._fill(tuning, limit, now, waiting_subscriptions)
        if not tuning.sources and (admitting or tuning.adaptive_waiting or tuning.mux.history):
            if limit and self._reclaim_one(tuning, now):
                self._fill(tuning, limit, now, waiting_subscriptions)
        self._rotate_cold_probe(tuning, now, waiting_subscriptions)
        if tuning.sources:
            tuning.adaptive_waiting = False
            started = [w.upstream_started_at for _, w in tuning.sources.values()
                       if w.upstream_started_at is not None]
            if started and tuning.adaptive_first_upstream_at is None:
                tuning.adaptive_first_upstream_at = min(started)
            rotation_at = tuning.adaptive_last_rotation_at
            if (tuning.adaptive_rotation_delayed and rotation_at is not None
                    and tuning.adaptive_rotation_upstream_at is None):
                admitted = [worker.upstream_started_at
                            for slot, (_, worker) in tuning.sources.items()
                            if slot not in tuning.adaptive_rotation_old_slots
                            and worker.upstream_started_at is not None
                            and worker.upstream_started_at >= rotation_at]
                if admitted:
                    tuning.adaptive_rotation_upstream_at = min(admitted)

    def _settle(self, tuning, now):
        mux = tuning.mux
        if mux.source_stream is None:
            return
        if tuning.adaptive_probe_until is None:
            tuning.adaptive_probe_until = now + PROBE_SECONDS
        others = [(slot, worker) for slot, (_, worker) in tuning.sources.items()
                  if worker is not mux.source_stream]
        # If the selected worker vanished, keep two real recovery candidates,
        # not a single candidate plus an occupied slot for a dead worker.
        reserve_count = STEADY_LIMIT - int(len(others) < len(tuning.sources))
        if len(others) > reserve_count:
            all_measured = all((FailoverMux._health(worker)["transfer_samples"] or 0) >= 3
                               for _, worker in others)
            if all_measured or now >= tuning.adaptive_probe_until:
                def reserve_rank(item):
                    quality = self._quality(*item, mux.home_slot)
                    # A fast but unrelated live edge cannot safely recover a
                    # stalled TV. Prefer a ready standby that can actually join.
                    return quality[1] and mux.has_aligned_reserve(item[1]), quality

                keep = {slot for slot, _ in sorted(others, key=reserve_rank, reverse=True)[:reserve_count]}
                for slot, _ in others:
                    if slot not in keep:
                        self._drop(tuning, slot, "PROBE_LOST")
                tuning.adaptive_probe_until = now
        # Rotate only a persistently unhealthy unused backup. Keep a working
        # selected source even if the latest measurements favor another CDN.
        if now >= tuning.adaptive_probe_until:
            for slot, worker in others:
                if slot not in tuning.sources:
                    continue
                health = FailoverMux._health(worker)
                if health["switch_ready"] or (health["stable"] and mux.has_aligned_reserve(worker)):
                    tuning.adaptive_bad_since.pop(slot, None)
                elif now - tuning.adaptive_bad_since.setdefault(slot, now) >= BAD_RESERVE_SECONDS:
                    tuning.reserve_retry_after[slot] = now + RETRY_SECONDS
                    tuning.adaptive_bad_since.pop(slot, None)
                    self._drop(tuning, slot, "UNSTABLE_RESERVE")

    def _rotate_rejected_reserve(self, tuning, now):
        """Replace an empty rejected standby only after admitting a free alternative."""
        mux = tuning.mux
        owner = tuning.manager
        if mux.source_stream is None:
            return False
        for slot, (failed_manager, worker) in list(tuning.sources.items()):
            if (worker is mux.source_stream or not worker.standby
                    or worker.pinned or worker.pending_requests
                    or worker.upstream_started_at is None):
                continue
            rejection = self._empty_manifest_rejection(worker)
            if not rejection:
                continue
            availability = self.snapshot(mux.home_slot, owner, owner.channels[mux.channel_id], tuning)
            for replacement, manager, cid in self._options(tuning, now):
                if (availability["pool_slots"].get(str(replacement), {}).get("state") != "AVAILABLE"
                        or not self._open(tuning, replacement, manager, cid)):
                    continue
                # A manifest can recover during admission; keep it if it did.
                reason = self._drop_rejected_probe(tuning, slot)
                if reason is None:
                    self._drop(tuning, replacement, "PROBE_LOST")
                    return True
                self._cooldown_subscription(tuning, failed_manager, now)
                tuning.adaptive_bad_since.pop(slot, None)
                tuning.adaptive_unaligned_reserve = None
                if owner.telemetry is not None:
                    owner.telemetry.incident(
                        owner.telemetry_channel_id(mux.channel_id),
                        "cdn_probe_rotated", reason,
                        diagnostics={"from_cabinet": slot, "available_replacements": [replacement]})
                return True
        return False

    def _probe_continuity_recovery(self, tuning, now):
        """Replace an unused incompatible reserve, not the selected timeline."""
        mux = tuning.mux
        reg = self.registry
        if (tuning.adaptive_probe_until is None or now < tuning.adaptive_probe_until
                or len(tuning.sources) != STEADY_LIMIT
                or self._startup_limit(tuning, PROBE_LIMIT) <= len(tuning.sources)
                or any(other.adaptive_waiting and not other.sources
                       for other in reg.tunings.values() if other is not tuning)):
            tuning.adaptive_unaligned_reserve = None
            return
        if self._rotate_rejected_reserve(tuning, now):
            return
        selected = tuning.sources.get(mux.source_slot)
        targets = [health["target_seconds"] for health in mux.source_health.values()]
        target = (mux.source_health[mux.source_slot]["target_seconds"]
                  if selected is not None and selected[1] is mux.source_stream
                  else max(targets, default=6))
        # Score bad downloads separately; here the viewer's output has
        # stopped. Start checking a spare slot as soon as the mux considers
        # the timeline stalled, not after a second, longer reserve timeout.
        wait = max(PUBLISH_STALL_SECONDS, 2 * target)
        age = now - mux.last_progress
        stalled = (age >= wait and mux.backup_blocker in (
            "UNVERIFIED_CDN_BOUNDARY", "UNVERIFIED_SOURCE_GAP", "REPEATED_SOURCE_SEGMENT"))
        warm = (not stalled and mux.last_progress > 0
                and 0 <= age < min(wait, max(6, 1.5 * target))
                and selected is not None and selected[1] is mux.source_stream
                and mux.source_health[mux.source_slot]["fresh"])
        if not (stalled or warm):
            tuning.adaptive_unaligned_reserve = None
            return
        unaligned = [(slot, worker) for slot, (_, worker) in tuning.sources.items()
                     if worker is not mux.source_stream and worker.standby
                     and not worker.pinned and not worker.pending_requests
                     and worker.upstream_started_at is not None
                     and now - worker.upstream_started_at >= wait
                     and FailoverMux._health(worker)["stable"]
                     and (warm or not mux.has_aligned_reserve(worker))]
        if not unaligned:
            tuning.adaptive_unaligned_reserve = None
            return
        slot, worker = min(unaligned, key=lambda item: self._quality(*item, mux.home_slot))
        threshold = wait
        if warm:
            # Retain advancing overlap from a normally lagging reserve.
            # Seeing the same stale match repeatedly must not hold it forever.
            threshold = max(BAD_RESERVE_SECONDS, wait)
            overlap = mux.reserve_recent_overlap(worker)
            previous = tuning.adaptive_unaligned_reserve
            if (previous is None or previous[0] is not worker
                    or (overlap is not None and (previous[2] is None or overlap > previous[2]))):
                tuning.adaptive_unaligned_reserve = (worker, now, overlap)
                return
            if now - previous[1] < threshold or now < tuning.adaptive_warm_probe_after:
                return
            # Failed capacity checks still do work under the registry lock.
            # Rate-limit the background path only, never outage recovery.
            tuning.adaptive_warm_probe_after = now + WARM_CAPACITY_RETRY_SECONDS
        owner = tuning.manager
        availability = self.snapshot(mux.home_slot, owner, owner.channels[mux.channel_id], tuning)
        for replacement, manager, cid in self._options(tuning, now):
            if (availability["pool_slots"].get(str(replacement), {}).get("state") == "AVAILABLE"
                    and self._open(tuning, replacement, manager, cid)):
                # Admit independently first: if there is no capacity, retain
                # the existing standby. Count any draining request in budget.
                if warm:
                    observed = mux.reserve_recent_overlap(worker)
                    if observed is not None and (previous[2] is None or observed > previous[2]):
                        # The downloader can catch up while we admit a replacement.
                        self._drop(tuning, replacement, "PROBE_LOST")
                        tuning.adaptive_unaligned_reserve = (worker, now, observed)
                        return
                tuning.reserve_retry_after[slot] = now + RETRY_SECONDS
                tuning.adaptive_bad_since.pop(slot, None)
                self._drop(tuning, slot, "UNALIGNED_RESERVE")
                tuning.adaptive_unaligned_reserve = None
                if warm:
                    tuning.adaptive_warm_probe_after = now + RETRY_SECONDS
                if owner.telemetry is not None:
                    owner.telemetry.incident(
                        owner.telemetry_channel_id(mux.channel_id),
                        "cdn_probe_rotated", "WARM_RESERVE_PROBE" if warm else "UNALIGNED_RESERVE_PROBE",
                        diagnostics={"from_cabinet": slot, "available_replacements": [replacement],
                                     "publish_age_seconds": round(age, 1),
                                     "threshold_seconds": round(threshold, 1)})
                return

    def playlist(self, tuning, token, now):
        self.refresh(tuning, now)
        mux = tuning.mux
        candidates = tuning.candidates()
        # Prefer the first *proven* playable candidate. Do not delay a ready
        # stable reserve just to finish a race. If the startup budget is
        # exhausted, a playable but unproven source may be better than 503.
        if mux.source_stream is None and not mux.history:
            # Keep diagnostics current even while waiting for the first
            # playable segment window (mux.playlist has not been called yet).
            mux.source_health = {slot: FailoverMux._health(worker) for slot, worker in candidates}
            health = list(mux.source_health.values())
            budget = max(0, tuning.manager.startup_wait - 0.5)
            if (not any(h["stable"] for h in health)
                    and len(candidates) > 1 and now - tuning.adaptive_started < budget):
                return None
        raw = mux.playlist(token, candidates, now=now, usage={}, allow_fresh_start=True,
                           align_switch=True)
        if raw:
            # Keep the latest issued boundary in each retained reserve before
            # the downloader's rolling time window can evict it. Never assume
            # sequence equality across providers or allocate another cache.
            with mux.lock:
                if mux.history:
                    anchor = mux.history[-1]
                    for _, worker in tuning.sources.values():
                        if worker is not mux.source_stream:
                            worker.gateway.note_reserve_anchor(anchor.duration, anchor.content)
            self._settle(tuning, now)
            self._probe_continuity_recovery(tuning, now)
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
            if not self._can_retire(current, owner, player, now):
                self._denial(owner, wanted, denial, "LOGICAL_OUTPUT_LIMIT")
                return None, []
            retiring.append(key)
        if isinstance(key, tuple):
            cabin = [(k, other) for k, other in reg.tunings.items()
                     if other.mux.home_slot == home and k != key]
            for k, other in cabin:
                if ((isinstance(player, str) and player in other.players)
                        or owner.max_streams == 1):
                    if self._can_retire(other, owner, player, now):
                        retiring.append(k)
            if sum(k not in retiring for k, _ in cabin) >= owner.max_streams:
                self._denial(owner, wanted, denial, "LOGICAL_OUTPUT_LIMIT")
                return None, []
        retired = {}
        if owner.max_streams == 1 and isinstance(player, tuple):
            for old_key in retiring:
                old = reg.tunings[old_key]
                retired.update((pair, expiry) for pair, expiry in old.retired_anonymous.items()
                               if expiry > now)
                if (wanted.id, player) in retired:
                    return None, None  # Late manifest for a superseded anonymous selection.
                for signature, seen in old.players.items():
                    if isinstance(signature, tuple) and signature != player and now - seen < SESSION_IDLE_SECONDS:
                        retired[old.mux.channel_id, signature] = now + owner.switch_grace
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
        tuning.retired_anonymous = retired
        tuning.adaptive_started = now
        tuning.note_player(player, now)
        reg.tunings[key] = tuning
        self.refresh(tuning, now, admitting=True)
        if not tuning.sources:
            state = self.snapshot(home, owner, wanted, tuning)
            # If a compatible permit is draining (or became free between
            # the scan and the snapshot), keep this selection alive. The
            # manifest polling loop retries admission without blocking
            # other cabinets or exceeding the provider's permit limit.
            tuning.adaptive_waiting = any(item["state"] in ("DRAINING", "AVAILABLE")
                                          for item in state["pool_slots"].values())
            if not tuning.adaptive_waiting:
                reg.tunings.pop(key, None)
                self._denial(owner, wanted, denial, "POOL_EXHAUSTED", tuning)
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
