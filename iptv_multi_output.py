"""Opt-in shared-link routing; the default registry remains unchanged."""
from __future__ import annotations

import json
import hmac
import secrets
import threading
import time
from dataclasses import dataclass

from iptv_profile_gateway import (
    ProfileRegistry, Tuning, ManifestCheckpoint, ManifestSelection,
    FailoverMux, SESSION_IDLE_SECONDS, MAX_GUESTS_PER_SOURCE,
)


@dataclass
class MultiOutputTuning(Tuning):
    player_limit: int = 2

    def note_player(self, player, now):
        if player is not None:
            self.players.pop(player, None)
            self.players[player] = now
            if len(self.players) > self.player_limit:
                del self.players[next(iter(self.players))]


class MultiOutputProfileRegistry(ProfileRegistry):
    """Separate experimental registry selected only at gateway startup."""

    def __init__(self, *args, **kwargs):
        self.multi_output = True
        self.multi_devices = {}
        super().__init__(*args, **kwargs)

    def _session_key(self, home, cid):
        return (home, cid) if self.multi_output and home == 1 else home

    def _checkpoint_path(self, key):
        suffix = f"{key[0]}-{key[1]}" if isinstance(key, tuple) else str(key)
        return self.store.directory / f"manifest-session-{suffix}.json"

    def _checkpoint_for(self, key):
        if key not in self.checkpoints:
            self.checkpoints[key] = ManifestCheckpoint.load(self._checkpoint_path(key))
        return self.checkpoints[key]

    def _end_cabin(self, home):
        for key, tuning in list(self.tunings.items()):
            if tuning.mux.home_slot == home:
                self._end_tuning(key)
        if home == 1:
            self.multi_devices.clear()

    def _note_multi_device(self, key, player, now):
        # Legacy clients may share IP/UA, so only explicit device IDs can
        # authoritatively identify a TV changing channel.
        if not isinstance(key, tuple) or not isinstance(player, str):
            return
        self.multi_devices.pop(player, None)
        self.multi_devices[player] = key[1]
        if len(self.multi_devices) > 256:
            self.multi_devices.pop(next(iter(self.multi_devices)))
        for old_key, old in list(self.tunings.items()):
            if old_key == key or old.mux.home_slot != key[0]:
                continue
            if player in old.players:
                old.players.pop(player, None)
                if not any(now - seen < SESSION_IDLE_SECONDS for seen in old.players.values()):
                    self._end_tuning(old_key)

    def _reload_routes(self):
        from iptv_multi import MultiGateway, channels_from_text

        # The writer replaces the snapshot and profiles.json under this lock.
        with self.store._locked():
            rows = self.store.all()
            self._prepare_capacities(rows)
            routes = {}
            live_slots = set()
            for row in rows:
                slot, token = row["slot"], row["token"]
                worker_limit, slots, sessions = self._capacity(row)
                if slot == 1 and not row["source_url"]:
                    self.legacy_manager.max_streams = worker_limit
                    self.legacy_manager.owner_reserved = "max_streams" in row and slot not in self.shared_subscriptions
                    routes[token] = (self.legacy_manager, token, self.legacy_epg)
                    continue
                if not self.store.configured(row):
                    continue
                snapshot = self.store.media_path(row)
                channels = channels_from_text(snapshot.read_text(encoding="utf-8-sig"))
                if not channels:
                    continue
                live_slots.add(slot)
                if slot == 1 and not self.legacy_detached:
                    # The original manager may be pinned/prewarmed. Release it
                    # when the original token moves to the new source.
                    self.legacy_manager.close()
                    self.legacy_detached = True
                cached = self.managers.get(slot)
                if cached and cached[0] == row["revision"] and cached[1].upstream_slots is slots:
                    manager = cached[1]
                    # A scheduled refresh may rotate URLs without changing
                    # channel IDs. New workers use the updated catalog.
                    with manager.lock:
                        manager.set_channels(channels)
                        manager.max_streams = worker_limit
                else:
                    opts = dict(self.options)
                    # Keep original primary capacity after switching its M3U
                    # from the local file to a provider URL. A one-stream cap
                    # can block channel changes until the old stream expires.
                    opts["max_streams"] = worker_limit
                    opts["upstream_slots"] = slots
                    opts["session_slots"] = sessions
                    opts["telemetry"] = self.options.get("telemetry")
                    opts["profile_slot"] = slot
                    opts["prefer_owner_tuning"] = True  # Dedicated TV per Edem cabinet.
                    manager = MultiGateway(channels, snapshot, row["source_url"], **opts)
                    self.managers[slot] = (row["revision"], manager)
                    thread = threading.Thread(target=manager.cleanup_loop,
                                              daemon=True, name=f"profile-{slot}-sweep")
                    thread.start()
                    if cached:
                        cached[1].close()
                    self._end_cabin(slot)
                with manager.lock:
                    manager.owner_reserved = "max_streams" in row and slot not in self.shared_subscriptions
                guide = self.store.guide_path(row)
                if not self.store.guide_source(row):
                    guide = None
                routes[token] = (manager, token, guide)
            for slot in list(self.managers):
                if slot not in live_slots:
                    self.managers.pop(slot)[1].close()
                    self._end_cabin(slot)
            self.routes = routes

    def _selected_guest_workers(self, home):
        return {tuning.mux.source_stream for tuning in self.tunings.values()
                if tuning.mux.home_slot != home and tuning.mux.source_slot == home}

    def begin_manifest(self, token: str, cid: str, player: str | tuple[str, str], *, session=None, denial=None):
        """Select and first publish atomically with respect to other tunings."""
        with self.lock:
            if session is not None:
                home = self._slot_for_token(token)
                key = self._session_key(home, cid)
                saved = self._checkpoint_for(key) if home is not None else None
                if (isinstance(key, tuple) and isinstance(player, str)
                        and self.multi_devices.get(player, cid) != cid):
                    return ManifestSelection(superseded=True)
                if (saved is None or saved.channel_id != cid or not isinstance(player, str)
                        or not hmac.compare_digest(saved.manifest_id(player), session)):
                    return ManifestSelection(superseded=True)
            selection = self.failover_for(token, cid, player=player, denial=denial)
            if selection is None:
                return None  # Native HLS mode.
            mux, candidates = selection
            if mux is None:
                return ManifestSelection(superseded=candidates is None)
            tuning = self.tunings[self._session_key(mux.home_slot, mux.channel_id)]
            worker = dict(candidates).get(mux.home_slot)
            playlist = self.publish_failover(mux, token, request=tuning, player=player)
            if self.adaptive_pool is not None:
                return self._adaptive_manifest_selection(tuning, playlist)
            if worker is not None:
                with tuning.manager.lock:
                    worker.pending_requests += 1
            return ManifestSelection(tuning, worker, playlist)

    def failover_for(self, token: str, cid: str, *, player=None, denial=None):
        """Use every channel's HOME Edem subscription with optional backups.

        Standby streams are started on demand for the *same* channel only;
        they never evict an active viewer of a different channel. A channel
        missing in a backup stays playable from its owner's own source.
        """
        with self.lock:
            if not self._failover_enabled():
                for slot in list(self.tunings):
                    self._end_tuning(slot)
                return None
            home = self._slot_for_token(token)
            owner = self.routes.get(token)
            if home is None or owner is None or cid not in owner[0].channels:
                return None
            manager = owner[0]
            wanted = manager.channels[cid]
            now = time.monotonic()
            self._prune_failovers(now)
            session_key = self._session_key(home, cid)
            if self.adaptive_pool is not None:
                return self.adaptive_pool.select(home, manager, wanted, session_key, player, now,
                                                 MultiOutputTuning, ManifestCheckpoint, denial)
            multi = isinstance(session_key, tuple)
            tuning = self.tunings.get(session_key)
            retuning = tuning is not None and tuning.mux.channel_id != cid
            new_selection = tuning is None or retuning
            if not new_selection and self._keep_guest_selection(tuning, now):
                tuning.note_player(player, now)
                self._note_multi_device(session_key, player, now)
                return tuning.mux, tuning.candidates()
            dedicated = player is not None and manager.prefer_owner_tuning and (
                manager.max_streams == 1 or (self.uniform_capacity and home != 1))
            superseded = None
            protected = ()
            if dedicated:
                if retuning and any(other != player and now - seen < SESSION_IDLE_SECONDS
                                    for other, seen in tuning.players.items()):
                    manager.record_capacity_denial(denial)
                    return None, []
                # IP and User-Agent can distinguish some legacy viewers, but
                # matching signatures do not prove the same device.
                if (retuning and player in tuning.players and home in tuning.sources
                        and (isinstance(player, str) or
                             (manager.owner_reserved and manager.max_streams == 1))):
                    superseded = tuning.sources[home][1]
                protected = self._selected_guest_workers(home)
            if multi:
                # Never reclaim a live primary-channel worker merely because
                # another TV requested a different channel.
                protected = {worker for other in self.tunings.values()
                             for source_manager, worker in other.sources.values()
                             if source_manager is manager and not worker.standby}
                # A known device may reclaim its own previous channel when
                # capacity is full, but only if no other active viewer or
                # cabinet relies on that worker. Anonymous devices never
                # evict each other based on an ambiguous IP/UA signature.
                previous_cid = self.multi_devices.get(player) if isinstance(player, str) else None
                previous = self.tunings.get((home, previous_cid)) if previous_cid != cid else None
                if previous is not None and player in previous.players:
                    other_viewers = any(other != player and now - seen < SESSION_IDLE_SECONDS
                                        for other, seen in previous.players.items())
                    old_source = previous.sources.get(home)
                    if old_source is not None and old_source[0] is manager and not other_viewers:
                        old_worker = old_source[1]
                        shared = any(other is not previous and any(
                            source_worker is old_worker for _, source_worker in other.sources.values())
                            for other in self.tunings.values())
                        if not shared:
                            superseded = old_worker
                            protected.discard(old_worker)
                # A one-channel cabinet has one playback allocation. Its next
                # selection replaces that allocation even for legacy clients
                # that do not send a device ID.
                if manager.max_streams == 1 and tuning is None and manager.owner_reserved:
                    previous = next((other for other in self.tunings.values()
                                     if other.mux.home_slot == home and other.mux.channel_id != cid), None)
                    if previous is not None:
                        old_source = previous.sources.get(home)
                        if old_source is not None and old_source[0] is manager:
                            superseded = old_source[1]
                            protected.discard(superseded)
            worker = self.start_home(manager, cid, denial=denial, superseded=superseded,
                                     protected=protected, count_denial=False)
            # A new selection can bypass a busy home source with an already
            # playable reserve. Keep the existing tuning if there is none.
            require_ready = worker is None and (tuning is None or retuning or not tuning.mux.history)
            key = (home, cid)
            mux = self.failovers.get(key)
            new_mux = mux is None
            checkpoint = self._checkpoint_for(session_key)
            resuming = checkpoint is not None and checkpoint.channel_id == cid
            if new_mux:
                first_sequence = self.next_sequences.get(key, 1)
                if resuming:
                    first_sequence = max(first_sequence, checkpoint.sequence_limit)
                mux = FailoverMux(home_slot=home, channel_id=cid, channel_name=wanted.name,
                                  first_sequence=first_sequence)
                if resuming:
                    mux.discontinuity_sequence = checkpoint.sequence_limit
                history = self.history[home].get(cid)
                if history:
                    mux.switches = history.switches
                    mux.switch_events = history.events.copy()
            if (require_ready and tuning is not None and not retuning
                    and manager.owner_reserved and tuning.mux.source_slot is None
                    and any(slot != home and not pair[1].gateway.stop.is_set()
                            for slot, pair in tuning.sources.items())):
                tuning.note_player(player, now)
                return tuning.mux, tuning.candidates()
            if require_ready:
                # A previous borrowed slot belongs to this departing
                # selection only if no other tuning still references it.
                # Ending it makes that allocation available for retune.
                if manager.owner_reserved and manager.max_streams == 1:
                    for old_key, old in list(self.tunings.items()):
                        if (old.mux.home_slot == home and old.mux.channel_id != cid
                                and old.mux.source_slot not in (None, home)
                                and not any(other != player and now - seen < SESSION_IDLE_SECONDS
                                            for other, seen in old.players.items())):
                            self._end_tuning(old_key)
                reserves, unavailable, admitted = self._start_available_guest(
                    home, manager, wanted, mux, now)
                if not admitted:
                    manager.record_capacity_denial(None)
                    return None, []
            if tuning is None or retuning:
                if not resuming:
                    checkpoint = ManifestCheckpoint(cid, secrets.token_bytes(32))
                checkpoint.reserve(self._checkpoint_path(session_key), mux.next_sequence)
                self.checkpoints[session_key] = checkpoint
                self._end_tuning(session_key, reserves.values() if require_ready else ())
                if new_mux:
                    self.next_sequences.pop(key, None)
                    self.history[home].pop(cid, None)
                    self.failovers[key] = mux
                elif not require_ready:
                    mux.restart_session(time.monotonic())
                tuning = self.tunings[session_key] = MultiOutputTuning(mux, manager, checkpoint, player_limit=32 if multi else 2)
            if multi and manager.max_streams == 1 and new_selection:
                for old_key, old in list(self.tunings.items()):
                    if old_key != session_key and old.mux.home_slot == home:
                        self._end_tuning(old_key, reserves.values() if require_ready else ())
            tuning.note_player(player, now)
            self._note_multi_device(session_key, player, now)
            if not require_ready:
                if manager.owner_reserved and worker is None:
                    reserves, unavailable = self._single_reserve(home, manager, wanted)
                else:
                    reserves, unavailable = self._reserves(home, manager, wanted)
            sources = {home: (manager, worker)} if worker is not None else {}
            if worker is None:
                unavailable[home] = {"state": "STREAM_LIMIT", **(denial or {})}
            sources.update(reserves)
            dropped = set(tuning.sources.values()) - set(sources.values())
            if self.single_reserve:
                prior_reserve = {slot: pair for slot, pair in tuning.sources.items() if slot != home}
                if prior_reserve != reserves:
                    tuning.reserve_since = now
                    tuning.reserve_bad_since = None
            tuning.sources = sources
            tuning.unavailable = unavailable
            self._release_unused(dropped)
            return tuning.mux, tuning.candidates()

    def _reserves(self, home, owner, wanted, *, ready_only=False):
        if self.single_reserve:
            return self._single_reserve(home, owner, wanted, ready_only=ready_only)
        sources = {}
        unavailable = {}
        usage = self._guest_usage(home, time.monotonic(), exclude_channel=wanted.id) if ready_only else {}
        for profile in self.store.all():
            slot = profile["slot"]
            if slot == home:
                continue
            route = self.routes.get(profile["token"])
            if not route:
                unavailable[slot] = {"state": "NOT_CONFIGURED"}
                continue
            # Cabinet 4 is deliberately isolated during the playback trial.
            # Never use its subscription as a mirror for the existing TVs.
            if home in (4, 5) or slot in (4, 5):
                unavailable[slot] = {"state": "ISOLATED_CABINET"}
                continue
            manager = route[0]
            if self._same_subscription(owner, manager):
                unavailable[slot] = {"state": "SAME_SUBSCRIPTION"}
                continue
            matching_id = self._matching_channel_id(owner, manager, wanted)
            if matching_id is None:
                unavailable[slot] = {"state": "NO_UNIQUE_CHANNEL_MATCH"}
                continue
            if ready_only:
                with manager.lock:
                    worker = manager.active.get(matching_id)
                    if worker is not None and usage.get(slot, 0) < MAX_GUESTS_PER_SOURCE:
                        sources[slot] = (manager, worker)
            else:
                capacity = {} if owner.telemetry is not None else None
                worker = manager.start(matching_id, standby=True, denial=capacity, count_denial=False)
                if worker is not None:
                    sources[slot] = (manager, worker)
                else:
                    unavailable[slot] = {"state": "STREAM_LIMIT", **(capacity or {})}
        return sources, unavailable

    def publish_failover(self, mux: FailoverMux, token: str, *, request=None, player=None) -> bytes | None:
        """Serialize CDN placement decisions across users for stable capacity.

        The usage snapshot never counts inactive TV sessions. A healthy
        home CDN always takes priority; each source may carry only one
        guest TV, preserving space for its owner's own playback.
        """
        with self.lock:
            now = time.monotonic()
            key = self._session_key(mux.home_slot, mux.channel_id)
            current = self.tunings.get(key)
            if current is None or current.mux is not mux or (request is not None and current is not request):
                return None  # An earlier manifest request finished warming after a retune.
            if (isinstance(key, tuple) and isinstance(player, str)
                    and self.multi_devices.get(player, mux.channel_id) != mux.channel_id):
                return None
            current.note_player(player, now)
            usage = self._guest_usage(mux.home_slot, now, exclude_channel=mux.channel_id)
            previous = mux.source_stream
            if self.adaptive_pool is not None:
                playlist = self.adaptive_pool.playlist(current, token, now)
            else:
                playlist = mux.playlist(token, self._playback_candidates(current, now), now=now, usage=usage)
            if playlist:
                if self.adaptive_pool is None:
                    self._release_replaced_guest(current, previous)
                current.checkpoint.reserve(self._checkpoint_path(key), mux.next_sequence)
            if playlist and mux.source_slot != mux.home_slot:
                selected = current.sources.get(mux.source_slot)
                if selected is not None:
                    source_manager, worker = selected
                    with source_manager.lock:
                        if (worker is mux.source_stream
                                and source_manager.active.get(worker.channel.id) is worker):
                            worker.accessed = now
            manager = current.manager
            if manager.telemetry is not None:
                current.record_decision(manager.telemetry, manager.telemetry_channel_id(mux.channel_id),
                                        usage, now)
            return playlist

    def finish_manifest(self, tuning, *, timed_out):
        """Decide cancellation and timeout diagnostics against the same tuning."""
        with self.lock:
            home = tuning.mux.home_slot
            if self.tunings.get(self._session_key(home, tuning.mux.channel_id)) is not tuning:
                return True, {}
            if timed_out and self.adaptive_pool is not None:
                context = self.adaptive_pool.admission_timeout(tuning)
                if context:
                    return False, context
            if timed_out and tuning.manager.telemetry is not None:
                now = time.monotonic()
                context = tuning.diagnostics(self._guest_usage(home, now, exclude_channel=tuning.mux.channel_id), now)
                if self.adaptive_pool is not None:
                    context.update(self.adaptive_pool.snapshot(home, tuning.manager,
                                   tuning.manager.channels[tuning.mux.channel_id], tuning))
                return False, context
            return False, {}

    def _guest_usage(self, home, now, *, exclude_channel=None):
        usage = {}
        for tuning in self.tunings.values():
            other = tuning.mux
            slot = other.source_slot
            same_session = other.home_slot == home and (
                not isinstance(self._session_key(home, other.channel_id), tuple)
                or exclude_channel is None or other.channel_id == exclude_channel)
            if (not same_session and other.history and slot not in (None, other.home_slot)
                    and now - other.last_request < SESSION_IDLE_SECONDS):
                usage[slot] = usage.get(slot, 0) + 1
        return usage

    def _reports_for_cabin(self, home, name):
        result = []
        for (owner_slot, cid), mux in self.failovers.items():
            if owner_slot != home:
                continue
            tuning = self.tunings.get(self._session_key(home, cid))
            status = mux.status()
            status["tuned"] = tuning is not None and tuning.mux is mux
            if status["tuned"]:
                status["viewer_count"] = max(1, sum(time.monotonic() - seen < SESSION_IDLE_SECONDS
                                                     for seen in tuning.players.values()))
            status["home_name"] = name
            for source in status["sources"]:
                if source["cabinet"] == home:
                    source["name"] = name
            result.append(status)
        return result

    def monitor_snapshot(self):
        """Read all cabinets under the same routing lock. Requires the admin credential."""
        with self.lock:
            now = time.monotonic()
            self._prune_failovers(now)
            enabled = not (self.store.directory / "multicdn.disabled").exists()
            viewers = {}
            load = {slot: 0 for slot in (1, 2, 3, 4, 5)}
            for tuning in self.tunings.values():
                mux = tuning.mux
                home = mux.home_slot
                if enabled and mux.history and mux.source_slot is not None:
                    load[mux.source_slot] += 1
                    viewers.setdefault(mux.source_stream, []).append(home)

            result = {}
            health = {}
            profiles = self.store.all()
            for profile in profiles:
                home, token = profile["slot"], profile["token"]
                route = self.routes.get(token)
                if route is None:
                    continue
                manager = route[0]
                with manager.lock:
                    status = json.loads(manager.status(include_standby=True))
                    for stream in status["streams"]:
                        stream["viewers"] = sorted(viewers.get(manager.active[stream["id"]], []))
                reports = self._reports_for_cabin(home, profile["name"])
                for report in reports:
                    tuning = self.tunings.get(self._session_key(home, report["channel_id"]))
                    report["tuned"] = enabled and report["tuned"]
                    report["source_viewer_load"] = load
                    if report["tuned"]:
                        report["viewer_devices"] = self._monitor_viewers(tuning, now)
                        if self._preview_available(tuning, now):
                            report["preview_id"] = tuning.preview_id
                        usage = self._guest_usage(tuning.mux.home_slot, now, exclude_channel=tuning.mux.channel_id)
                        sources = []
                        for slot, worker in tuning.candidates():
                            if worker not in health:
                                health[worker] = FailoverMux._health(worker)
                            sources.append(dict(health[worker], cabinet=slot, guest_full=(
                                slot != home and usage.get(slot, 0) >= MAX_GUESTS_PER_SOURCE)))
                        report["sources"] = sources
                for cid, old in self.history[home].items():
                    reports.append({
                        "home_cabinet": home, "channel_id": cid, "channel": old.name,
                        "tuned": False, "switches": old.switches, "switch_history": old.events[::-1],
                        "seconds_since_last_probe": round(now - old.last_request, 1), "sources": [],
                    })
                status["multi_cdn"] = reports
                diagnostic = self._diagnostics(token, home, profiles, enabled)
                if enabled:
                    for cabin in diagnostic["cabins"]:
                        if cabin["slot"] == home:
                            cabin["playing"] = any(t.mux.home_slot == home for t in self.tunings.values())
                status["multi_cdn_diagnostics"] = diagnostic
                result[home] = status
            return result
