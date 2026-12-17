"""Live profile router sharing the existing IPTV HTTP port and Caddy route.

The legacy slot retains its old token and worker while it uses the local file.
Other profiles are loaded from owner-only snapshots and routed by distinct
random path tokens. Saving a profile swaps only that profile's manager.
"""
from __future__ import annotations

import hmac
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from iptv_profiles import ProfileStore, atomic_private_write
from iptv_cdn_failover import FailoverMux, PUBLISH_STALL_SECONDS, SESSION_IDLE_SECONDS, MAX_GUESTS_PER_SOURCE

if TYPE_CHECKING:
    from iptv_multi import ActiveStream, MultiGateway

ARCHIVED_CHANNELS_PER_CABIN = 32
RESERVE_WARMUP_SECONDS = 45.0
RESERVE_BAD_SECONDS = 25.0
RESERVE_RETRY_SECONDS = 120.0


@dataclass
class ChannelHistory:
    name: str
    last_request: float
    switches: int
    events: list


@dataclass
class ManifestCheckpoint:
    channel_id: str
    key: bytes = field(repr=False)
    sequence_limit: int = 0

    @classmethod
    def load(cls, path: Path) -> ManifestCheckpoint | None:
        try:
            # The writer stores three short fields. Bound even a damaged file before parsing.
            with path.open("rb") as stream:
                raw = stream.read(513)
            if len(raw) > 512:
                raise ValueError("oversized checkpoint")
            data = json.loads(raw.decode("ascii"))
            if not isinstance(data, list) or len(data) != 3:
                raise ValueError("invalid checkpoint layout")
            channel, key, limit = data
            if (not isinstance(channel, str) or not re.fullmatch(r"[0-9a-f]{20}", channel)
                    or not isinstance(key, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", key)
                    or type(limit) is not int or not 0 < limit < 2**64):
                raise ValueError("invalid checkpoint fields")
            return cls(channel, bytes.fromhex(key), limit)
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logging.getLogger(__name__).warning("Ignoring unreadable or invalid manifest checkpoint %s", path.name)
            return None

    def reserve(self, path: Path, next_sequence: int) -> None:
        # Write ahead in blocks so a crash cannot reuse a published sequence.
        if next_sequence < self.sequence_limit:
            return
        limit = next_sequence + 1024
        atomic_private_write(path, json.dumps([self.channel_id, self.key.hex(), limit]))
        self.sequence_limit = limit

    def manifest_id(self, device: str) -> str:
        return hmac.digest(self.key, device.encode("ascii"), "sha256")[:12].hex()


@dataclass
class Tuning:
    mux: FailoverMux
    manager: MultiGateway
    checkpoint: ManifestCheckpoint
    players: dict[str | tuple[str, str], float] = field(default_factory=dict, repr=False)
    ended: threading.Event = field(default_factory=threading.Event)
    sources: dict = field(default_factory=dict)  # slot -> (manager, worker)
    unavailable: dict = field(default_factory=dict)
    blocked_reason: tuple | None = None
    reported_switch: dict | None = None
    reserve_since: float = 0.0
    reserve_bad_since: float | None = None
    reserve_retry_after: dict[int, float] = field(default_factory=dict)
    adaptive_started: float = 0.0
    adaptive_probe_until: float | None = None
    adaptive_bad_since: dict[int, float] = field(default_factory=dict)
    adaptive_unaligned_reserve: tuple[object, float, int | None] | None = field(default=None, repr=False)
    adaptive_warm_probe_after: float = 0.0
    retired_anonymous: dict = field(default_factory=dict, repr=False)
    adaptive_waiting: bool = False
    adaptive_first_upstream_at: float | None = None
    adaptive_startup_draining: list = field(default_factory=list, repr=False)
    adaptive_startup_rotations: int = 0
    adaptive_last_rotation_at: float | None = None
    adaptive_rotation_delayed: bool = False
    adaptive_rotation_upstream_at: float | None = None
    adaptive_rotation_old_slots: frozenset[int] = field(default_factory=frozenset)
    adaptive_startup_events: list = field(default_factory=list)
    preview_id: str = field(default_factory=lambda: secrets.token_hex(12))

    player_limit: int = 2
    viewer_previews: dict = field(default_factory=dict, repr=False)

    def forget_player(self, player):
        self.players.pop(player, None)
        self.viewer_previews.pop(player, None)

    def note_player(self, player, now):
        if player is None:
            return
        seen = self.players.pop(player, None)
        if seen is None or now - seen >= SESSION_IDLE_SECONDS:
            self.viewer_previews[player] = secrets.token_hex(12)
        self.players[player] = now
        if len(self.players) > self.player_limit:
            self.forget_player(next(iter(self.players)))

    def diagnostics(self, usage, now):
        mux = self.mux
        sources = {}
        for slot in (1, 2, 3, 4, 5):
            state = mux.source_health.get(slot)
            if state is None:
                sources[slot] = self.unavailable.get(slot, {"state": "WORKER_STOPPED"})
                continue
            sources[slot] = {key: state[key] for key in (
                "ready", "fresh", "age_seconds", "buffer_seconds",
                "published_age_seconds", "published_sequence", "downloaded_sequence")}
            sources[slot]["other_guests"] = usage.get(slot, 0)
        result = {"selected_slot": mux.source_slot, "sources": sources,
                  "publish_age_seconds": round(now - mux.last_progress, 1) if mux.history else None}
        if self.adaptive_startup_events:
            result["startup_probe_rotations"] = self.adaptive_startup_events[-5:]
        return result

    def record_decision(self, telemetry, channel_key, usage, now):
        mux = self.mux
        selected = mux.source_slot
        if selected is None:
            return  # The manifest timeout records the cold-start snapshot.
        latest = mux.switch_events[-1]
        changed = latest is not self.reported_switch
        if changed:
            self.reported_switch = latest
            reason = latest["reason"]
            self.blocked_reason = None
        elif mux.backup_blocker:
            reason = mux.backup_blocker
            # Buffer ages change every poll. Only log changes in eligibility.
            unavailable = tuple(
                (slot, info["state"], info.get("max_streams"), tuple(
                    (item["channel_id"], item["pinned"], item["standby"], bool(item["pending_requests"]))
                    for item in info.get("active", ())))
                for slot, info in sorted(self.unavailable.items()))
            signature = (reason, selected, unavailable,
                         tuple((slot, s["ready"], s["fresh"], usage.get(slot, 0))
                               for slot, s in sorted(mux.source_health.items())))
            if self.blocked_reason == signature:
                return
            self.blocked_reason = signature
        elif self.blocked_reason is not None:
            reason = "SOURCE_AVAILABLE"
            self.blocked_reason = None
        else:
            return
        context = self.diagnostics(usage, now)
        if changed:
            context["from_slot"] = latest["from_cabinet"]
        telemetry.incident(channel_key, "cdn_decision", reason, diagnostics=context)

    def candidates(self):
        return [(slot, worker) for slot, (_, worker) in self.sources.items()
                if not worker.gateway.stop.is_set()]


@dataclass(frozen=True)
class ManifestSelection:
    tuning: Tuning | None = None
    worker: ActiveStream | None = None
    playlist: bytes | None = None
    superseded: bool = False
    handoff_worker: ActiveStream | None = None
    admission_pending: bool = False


class ProfileRegistry:
    def __init__(self, store: ProfileStore, legacy_manager, legacy_token: str,
                 legacy_epg: Path | None, manager_options: dict):
        self.store = store
        self.upstream_slots = {}
        self.session_slots = {}
        self.capacities = {}
        self.legacy_manager = legacy_manager
        self.legacy_token = legacy_token
        self.legacy_epg = legacy_epg
        self.options = dict(manager_options)
        self.shared_subscriptions = self._load_shared_subscriptions()
        from iptv_multi import UpstreamSlots
        legacy_key = self._subscription_key({"slot": 1, "source_url": legacy_manager.private_url or ""})
        self.upstream_slots[legacy_key] = legacy_manager.upstream_slots
        if legacy_manager.session_slots is None:
            legacy_manager.session_slots = UpstreamSlots(legacy_manager.max_streams)
        self.session_slots[legacy_key] = legacy_manager.session_slots
        self.uniform_capacity = (store.directory / "two-streams-per-cabinet.enabled").exists()
        self.single_reserve = (store.directory / "single-reserve.enabled").is_file()
        from iptv_adaptive_cdn import AdaptivePool
        self.adaptive_pool = AdaptivePool(self) if (store.directory / "adaptive-cdn.enabled").is_file() else None
        self.lock = threading.RLock()
        self.last_mtime = -1
        self.managers = {}  # slot -> (revision, manager)
        self.routes = {}
        self.failovers = {}  # (home cabin, channel ID) => isolated virtual HLS timeline
        self.tunings: dict[int, Tuning] = {}
        self.history = {slot: {} for slot in (1, 2, 3, 4, 5)}
        self.next_sequences = {}  # Resume numbering after the video cache expires.
        self.checkpoints = {slot: ManifestCheckpoint.load(self._checkpoint_path(slot))
                            for slot in (1, 2, 3, 4, 5)}
        self.closed = False
        self.legacy_detached = False
        self._reload()

    def _checkpoint_path(self, home):
        return self.store.directory / f"manifest-session-{home}.json"

    def _reload(self):
        # Check the small config file, not the 2MB channel snapshots or EPG.
        try:
            stat = self.store.path.stat()
            key = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except OSError:
            return
        with self.lock:
            if self.closed or key == self.last_mtime:
                return
            self._reload_routes()
            self.last_mtime = key

    def _load_shared_subscriptions(self):
        # Private operator configuration, read only at startup. Different CDN
        # URLs can belong to the same subscription; never guess from a host.
        path = self.store.directory / "shared-subscriptions.json"
        if not path.exists():
            return {}
        try:
            if path.is_symlink() or path.stat().st_mode & 0o077:
                raise ValueError("unsafe permissions")
            groups = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(groups, list):
                raise ValueError("invalid groups")
            result = {}
            for group in groups:
                if (not isinstance(group, list) or not 2 <= len(group) <= 5
                        or any(type(slot) is not int or slot not in range(1, 6) for slot in group)
                        or len(set(group)) != len(group)
                        or any(slot in result for slot in group)):
                    raise ValueError("invalid group")
                key = ("group", tuple(sorted(group)))
                result.update((slot, key) for slot in group)
            return result
        except (OSError, ValueError, TypeError):
            raise ValueError("Invalid private shared-subscriptions.json") from None

    def _subscription_key(self, row):
        slot = row["slot"]
        if slot in self.shared_subscriptions:
            return self.shared_subscriptions[slot]
        url = row["source_url"] or (self.legacy_manager.private_url if slot == 1 else None)
        if url:
            # Hash in memory only. Do not expose source URL or credentials.
            return ("url", hashlib.sha256(url.encode("utf-8")).digest())
        return ("slot", slot)

    def _prepare_capacities(self, rows):
        from iptv_multi import UpstreamSlots

        groups = {}
        capacities = {}
        for row in rows:
            slot = row["slot"]
            default = 2 if self.uniform_capacity else (
                self.options["max_streams"] if slot == 1 else 1)
            limit = row.get("max_streams", default)
            key = self._subscription_key(row)
            groups.setdefault(key, []).append((row, limit))
            capacities[slot] = (limit if "max_streams" in row and key[0] != "group"
                                else max(default, limit), key)
        for key, members in groups.items():
            configured = [(row, limit) for row, limit in members if self.store.configured(row)] or members
            # Identical playlist URLs represent per-cabinet allocations.
            # Explicit subscription groups retain their shared ceiling.
            duplicated = key[0] == "url" and len(configured) > 1
            combine = sum if duplicated else min
            limit = combine(streams for _, streams in configured)
            requests = combine(row.get("max_requests", streams) for row, streams in configured)
            if duplicated:
                for row, allocation in members:
                    capacities[row["slot"]] = (allocation, key)
            if key not in self.upstream_slots:
                self.upstream_slots[key] = UpstreamSlots(requests)
                self.session_slots[key] = UpstreamSlots(limit)
            else:
                self.upstream_slots[key].resize(requests)
                self.session_slots[key].resize(limit)
        self.capacities = {
            slot: (workers, self.upstream_slots[key], self.session_slots[key])
            for slot, (workers, key) in capacities.items()
        }

    def _capacity(self, row):
        return self.capacities[row["slot"]]

    @staticmethod
    def _same_subscription(owner, candidate):
        return owner.upstream_slots is candidate.upstream_slots

    @staticmethod
    def _subscription_full(manager):
        if manager.session_slots is None:
            return False
        with manager.session_slots.condition:
            slots = manager.session_slots
            draining = any(item.owns_session for item in manager.draining_reserves)
            return slots.in_use > slots.limit or (slots.in_use == slots.limit and not draining)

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
                    self._end_tuning(slot)
                with manager.lock:
                    manager.owner_reserved = "max_streams" in row and slot not in self.shared_subscriptions
                guide = self.store.guide_path(row)
                if not self.store.guide_source(row):
                    guide = None
                routes[token] = (manager, token, guide)
            for slot in list(self.managers):
                if slot not in live_slots:
                    self.managers.pop(slot)[1].close()
            self.routes = routes

    def resolve(self, token: str):
        self._reload()
        with self.lock:
            return self.routes.get(token)

    def _slot_for_token(self, token: str) -> int | None:
        return next((row["slot"] for row in self.store.all()
                     if row["token"] == token), None)

    @staticmethod
    def _canonical_name(name: str) -> str:
        return " ".join(name.casefold().split())

    @classmethod
    def _matching_channel_id(cls, owner, backup, wanted) -> str | None:
        """An ordinal in one provider's playlist cannot identify a duplicate in another."""
        name = cls._canonical_name(wanted.name)
        home = owner.channels_by_name[name]
        matches = backup.channels_by_name.get(name, [])
        group = cls._canonical_name(wanted.group)
        if len(home) == len(matches) == 1:
            other = cls._canonical_name(matches[0].group)
            return matches[0].id if not group or not other or group == other else None
        if group:
            home = [c for c in home if cls._canonical_name(c.group) == group]
            matches = [c for c in matches if cls._canonical_name(c.group) == group]
            if len(home) == len(matches) == 1:
                return matches[0].id
        return None

    def start_home(self, manager, cid, *, denial=None, superseded=None,
                   protected=(), count_denial=True):
        """Give an owner priority over unused reserves of the same subscription.

        Registry lock serializes tuning decisions; manager locks keep cleanup
        and native requests from changing either worker during the handoff.
        An actively selected guest or an owner's worker is never a donor.
        """
        with self.lock:
            # A selected guest stream is real playback even if its worker
            # still has the standby flag. Protect it for every owner entry
            # point, including multi-output and native manifest requests.
            protected = set(protected) | self._selected_guest_workers(manager.profile_slot)
            if manager.owner_reserved and manager.max_streams == 1 and superseded is None:
                # A cabinet may replace its own previous selection, never a
                # worker already serving another cabinet (even a standby).
                with manager.lock:
                    superseded = next((item for item in manager.active.values()
                                       if not item.pinned and item not in protected), None)
            worker = manager.start(cid, denial=denial, superseded=superseded,
                                   protected=protected, count_denial=False)
            if worker is not None:
                return worker
            slots = manager.session_slots
            if slots is not None:
                selected = {t.mux.source_stream for t in self.tunings.values()}
                for donor, _, _ in self.routes.values():
                    if donor is manager or donor.session_slots is not slots:
                        continue
                    with donor.lock, manager.lock:
                        if len(manager.active) >= manager.max_streams:
                            break
                        candidates = sorted(
                            (item for item in donor.active.values()
                             if item.standby and not item.pinned
                             and not item.pending_requests and item not in selected),
                            key=lambda item: item.accessed)
                        for candidate in candidates:
                            worker = manager.start(
                                cid, denial=denial, superseded=superseded,
                                protected=protected, count_denial=False,
                                external_reserve=(donor, candidate))
                            if worker is None:
                                continue
                            if candidate.gateway.stop.is_set():
                                for tuning in self.tunings.values():
                                    for slot, pair in list(tuning.sources.items()):
                                        if pair == (donor, candidate):
                                            del tuning.sources[slot]
                                            tuning.unavailable[slot] = {"state": "STREAM_LIMIT"}
                            if denial is not None:
                                denial.clear()
                            return worker
            manager.record_capacity_denial(denial, count=count_denial)
            return None

    def _release_unused(self, reserves):
        for manager, worker in reserves:
            if any((manager, worker) in tuning.sources.values() for tuning in self.tunings.values()):
                continue
            with manager.lock:
                cid = worker.channel.id
                if (manager.active.get(cid) is worker and worker.standby
                        and not worker.pinned and not worker.pending_requests):
                    manager.draining_reserves.add(worker)
                    worker.close()
                    del manager.active[cid]

    def _end_tuning(self, home, keep=()):
        previous = self.tunings.pop(home, None)
        if previous:
            previous.ended.set()
            self._release_unused(set(previous.sources.values()) - set(keep))
            # Keep already issued segment bytes until expiry, without pinning the upstream cache.
            with previous.mux.lock:
                previous.mux.source_stream = None

    def _selected_guest_workers(self, home):
        return {tuning.mux.source_stream for slot, tuning in self.tunings.items()
                if slot != home and tuning.mux.source_slot == home}

    @staticmethod
    def _start_on_reserve(mux, reserves, now):
        for slot, (manager, worker) in reserves.items():
            with manager.lock:
                if (manager.active.get(worker.channel.id) is worker
                        and mux.start_from_ready(slot, worker, now)):
                    worker.accessed = now
                    return True
        return False

    def _prune_failovers(self, now: float):
        """Release old channel buffers after its TV session ends."""
        for home, tuning in list(self.tunings.items()):
            if now - tuning.mux.last_request >= SESSION_IDLE_SECONDS:
                self._end_tuning(home)
        for key, mux in list(self.failovers.items()):
            if now - mux.last_request > 70:
                if mux.switch_events:
                    archive = self.history[mux.home_slot]
                    archive[mux.channel_id] = ChannelHistory(
                        mux.channel_name, mux.last_request, mux.switches, mux.switch_events)
                    if len(archive) > ARCHIVED_CHANNELS_PER_CABIN:
                        del archive[min(archive, key=lambda cid: archive[cid].last_request)]
                self.next_sequences[key] = mux.next_sequence
                del self.failovers[key]

    def begin_manifest(self, token: str, cid: str, player: str | tuple[str, str], *, session=None, denial=None):
        """Select and first publish atomically with respect to other tunings."""
        with self.lock:
            if session is not None:
                home = self._slot_for_token(token)
                saved = self.checkpoints.get(home)
                if (saved is None or saved.channel_id != cid or not isinstance(player, str)
                        or not hmac.compare_digest(saved.manifest_id(player), session)):
                    return ManifestSelection(superseded=True)
            selection = self.failover_for(token, cid, player=player, denial=denial)
            if selection is None:
                return None  # Native HLS mode.
            mux, candidates = selection
            if mux is None:
                return ManifestSelection(superseded=candidates is None)
            tuning = self.tunings[mux.home_slot]
            worker = dict(candidates).get(mux.home_slot)
            playlist = self.publish_failover(mux, token, request=tuning, player=player)
            if self.adaptive_pool is not None:
                return self._adaptive_manifest_selection(tuning, playlist)
            if worker is not None:
                with tuning.manager.lock:
                    worker.pending_requests += 1
            return ManifestSelection(tuning, worker, playlist)

    @staticmethod
    def _adaptive_manifest_selection(tuning, playlist):
        # The registry, not a pending request on a particular cabinet,
        # protects the candidate leases. Extend HTTP warmup for a draining
        # permit even when the first worker is borrowed from another cabinet.
        candidates = [worker for _, worker in tuning.candidates()]
        handoff = next((w for w in candidates if w.wait_for is not None), None)
        if any(w.upstream_started_at is not None for w in candidates):
            handoff = None
        return ManifestSelection(tuning, None, playlist, handoff_worker=handoff,
                                 admission_pending=tuning.adaptive_waiting)

    def _failover_enabled(self):
        return not self.closed and not (self.store.directory / "multicdn.disabled").exists()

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
            if self.adaptive_pool is not None:
                return self.adaptive_pool.select(home, manager, wanted, home, player, now,
                                                 Tuning, ManifestCheckpoint, denial)
            tuning = self.tunings.get(home)
            retuning = tuning is not None and tuning.mux.channel_id != cid
            if not retuning and self._keep_guest_selection(tuning, now):
                tuning.note_player(player, now)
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
            worker = self.start_home(manager, cid, denial=denial, superseded=superseded,
                                     protected=protected, count_denial=False)
            # A new selection can bypass a busy home source with an already
            # playable reserve. Keep the existing tuning if there is none.
            require_ready = worker is None and (tuning is None or retuning or not tuning.mux.history)
            key = (home, cid)
            mux = self.failovers.get(key)
            new_mux = mux is None
            checkpoint = self.checkpoints[home]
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
                checkpoint.reserve(self._checkpoint_path(home), mux.next_sequence)
                self.checkpoints[home] = checkpoint
                self._end_tuning(home, reserves.values() if require_ready else ())
                if new_mux:
                    self.next_sequences.pop(key, None)
                    self.history[home].pop(cid, None)
                    self.failovers[key] = mux
                elif not require_ready:
                    mux.restart_session(time.monotonic())
                tuning = self.tunings[home] = Tuning(mux, manager, checkpoint)
            tuning.note_player(player, now)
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

    def _single_reserve(self, home, owner, wanted, *, ready_only=False):
        """Select at most one guest source under the registry lock.

        Observe existing workers without opening speculative streams. A warm,
        usable mirror wins over a cold candidate; retain a healthy assignment.
        A failed mirror is released before starting its replacement. Each
        cabinet can host at most one foreign reservation, leaving owner priority
        to MultiGateway.start's existing standby preemption.
        """
        now = time.monotonic()
        tuning = next((t for t in self.tunings.values()
                       if t.mux.home_slot == home and t.mux.channel_id == wanted.id), None)
        foreign = [(slot, manager, worker) for slot, (manager, worker) in tuning.sources.items()
                   if slot != home] if tuning else []
        # A previous serving source takes precedence over an uncommitted
        # replacement, even if both are briefly present in the candidate map.
        previous = next((pair for pair in foreign if pair[2] is tuning.mux.source_stream),
                        foreign[0] if foreign else None)
        serving = {}
        if previous and previous[2] is tuning.mux.source_stream:
            slot, manager, worker = previous
            with manager.lock:
                if manager.active.get(worker.channel.id) is worker and not worker.gateway.stop.is_set():
                    serving[slot] = (manager, worker)
        claimed = {slot for t in self.tunings.values() if t is not tuning
                   for slot, (_, worker) in t.sources.items()
                   if slot != t.mux.home_slot and not worker.gateway.stop.is_set()}
        unavailable = {}
        candidates = {}
        for profile in self.store.all():
            slot = profile["slot"]
            if slot == home:
                continue
            route = self.routes.get(profile["token"])
            if not route:
                unavailable[slot] = {"state": "NOT_CONFIGURED"}
                continue
            if slot in claimed:
                unavailable[slot] = {"state": "GUEST_RESERVED"}
                continue
            manager = route[0]
            if self._same_subscription(owner, manager):
                unavailable[slot] = {"state": "SAME_SUBSCRIPTION"}
                continue
            matching = self._matching_channel_id(owner, manager, wanted)
            if matching is None:
                unavailable[slot] = {"state": "NO_UNIQUE_CHANNEL_MATCH"}
                continue
            with manager.lock:
                manager.sweep_locked()
                worker = manager.active.get(matching)
                if worker is not None and worker.gateway.stop.is_set():
                    unavailable[slot] = {"state": "WORKER_STOPPED"}
                    continue
                health = FailoverMux._health(worker) if worker is not None else None
                occupied = len(manager.active)
                if ready_only and not (health and health["stable"]):
                    unavailable[slot] = {"state": "NOT_READY"}
                    continue
                if worker is None and (occupied >= manager.max_streams or self._subscription_full(manager)):
                    capacity = {}
                    manager.record_capacity_denial(capacity, count=False)
                    unavailable[slot] = {"state": "STREAM_LIMIT", **capacity}
                    continue
                # Prefer existing playable video; among equally ready candidates
                # compare errors, slow downloads, download age, then buffer.
                # Unknown cold sources have no measured channel quality.
                if health is not None:
                    age = health["age_seconds"]
                    ratio = health["transfer_ratio"]
                    rank = (2 if health["stable"] else 0,
                            -(ratio if ratio is not None else health["errors"] or 0),
                            -(health["slow_segments"] or 0),
                            -(age if age is not None else float("inf")),
                            health["contiguous_tail_seconds"] or 0, -occupied, -slot)
                else:
                    rank = (1, 0, 0, 0, 0, -occupied, -((slot - home) % 5))
                candidates[slot] = (rank, manager, matching, worker, health)

        chosen = None
        if previous is not None and previous[0] in candidates:
            slot, manager, worker = previous
            _, current_manager, _, current_worker, health = candidates[slot]
            if manager is current_manager and worker is current_worker:
                mux = tuning.mux
                stalled = bool(mux.history and now - mux.last_progress >= PUBLISH_STALL_SECONDS)
                # A stale download can still feed the TV from cache. Conversely
                # a fresh download may never advance the published HLS window.
                if worker is mux.source_stream:
                    usable = (not stalled or mux.has_unpublished(worker)) and not health["pressured"]
                else:
                    usable = health["stable"] and (not stalled or mux.has_unpublished(worker))
                if usable:
                    tuning.reserve_bad_since = None
                    chosen = slot
                elif not ready_only and slot in serving:
                    # Keep an already admitted, playable replacement while the
                    # mux waits for its switch cooldown. Resetting reserve_since
                    # on admission must not discard that replacement next poll.
                    pending = [s for s, m, w in foreign if s != slot
                               and s in candidates and candidates[s][1] is m
                               and candidates[s][3] is w and candidates[s][4]
                               and candidates[s][4]["switch_ready"]
                               and mux.has_unpublished(w)]
                    if pending:
                        chosen = max(pending, key=lambda s: candidates[s][0])
                if chosen is None and now - tuning.reserve_since < max(RESERVE_WARMUP_SECONDS, manager.startup_reserve + 20):
                    chosen = slot
                if chosen is None:
                    if tuning.reserve_bad_since is None:
                        tuning.reserve_bad_since = now
                    if now - tuning.reserve_bad_since < RESERVE_BAD_SECONDS:
                        chosen = slot
                    else:
                        alternatives = [s for s in candidates if s != slot
                                        and tuning.reserve_retry_after.get(s, 0) <= now
                                        and candidates[s][0][0] > 0
                                        and (candidates[s][3] is None or mux.has_unpublished(candidates[s][3]))
                                        and (worker is not mux.source_stream or
                                             (candidates[s][4] and candidates[s][4]["switch_ready"]))]
                        if alternatives:
                            tuning.reserve_retry_after[slot] = now + RESERVE_RETRY_SECONDS
                            chosen = max(alternatives, key=lambda s: candidates[s][0])
                        else:
                            chosen = slot  # No better eligible source: don't churn.
        if chosen is None:
            eligible = [slot for slot in candidates
                        if not tuning or tuning.reserve_retry_after.get(slot, 0) <= now]
            if eligible:
                chosen = max(eligible, key=lambda slot: candidates[slot][0])

        if previous is not None and not ready_only:
            slot, manager, worker = previous
            if (chosen != slot or candidates[slot][1] is not manager
                    or candidates[slot][3] is not worker):
                if slot not in serving:
                    tuning.sources.pop(slot, None)
                    self._release_unused([(manager, worker)])
                    tuning.reserve_bad_since = None

        for slot in candidates:
            if slot != chosen:
                unavailable[slot] = {"state": "RESERVE_COOLDOWN" if tuning and
                                     tuning.reserve_retry_after.get(slot, 0) > now
                                     else "RESERVE_NOT_SELECTED"}
        if chosen is None:
            return serving if not ready_only else {}, unavailable
        _, manager, matching, existing, _ = candidates[chosen]
        with manager.lock:
            if ready_only:
                worker = manager.active.get(matching)
                if worker is not existing or worker is None or worker.gateway.stop.is_set():
                    unavailable[chosen] = {"state": "WORKER_STOPPED"}
                    return {}, unavailable
            else:
                capacity = {}
                worker = manager.start(matching, standby=True, denial=capacity, count_denial=False)
                if worker is None:
                    unavailable[chosen] = {"state": "STREAM_LIMIT", **capacity}
                    return serving, unavailable
        # Keep the actual playing reserve alive until the mux has committed
        # new video. Never turn a failed admission into a playback cut.
        if not ready_only:
            serving[chosen] = (manager, worker)
            return serving, unavailable
        return {chosen: (manager, worker)}, unavailable

    def _reserves(self, home, owner, wanted, *, ready_only=False):
        if self.single_reserve:
            return self._single_reserve(home, owner, wanted, ready_only=ready_only)
        sources = {}
        unavailable = {}
        usage = self._guest_usage(home, time.monotonic()) if ready_only else {}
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

    def _keep_guest_selection(self, tuning, now):
        """Do not reclaim the home source merely because it became available."""
        if tuning is None or not tuning.manager.owner_reserved:
            return False
        mux = tuning.mux
        if mux.source_slot in (None, mux.home_slot):
            return False
        source = tuning.sources.get(mux.source_slot)
        if source is None or source[1] is not mux.source_stream:
            return False
        manager, worker = source
        with manager.lock:
            if (manager.active.get(worker.channel.id) is not worker
                    or worker.gateway.stop.is_set()):
                return False
            health = FailoverMux._health(worker)
            if not health["fresh"] or health["pressured"]:
                return False
            if now - mux.last_progress >= PUBLISH_STALL_SECONDS and not mux.has_unpublished(worker):
                return False
            worker.accessed = now
            return True

    def _start_available_guest(self, home, owner, wanted, mux, now):
        """Open one free independent source if no ready mirror can play.

        Admission is still enforced by the donor's local and subscription
        gates. Standby admission never evicts a currently selected stream.
        """
        reserves, unavailable = self._reserves(home, owner, wanted, ready_only=True)
        if self._start_on_reserve(mux, reserves, now):
            return reserves, unavailable, True
        if not owner.owner_reserved:
            return {}, unavailable, False
        # Explicit per-cabinet allocations may borrow a cold free source,
        # including cabinets 4/5; use a single candidate even in legacy mode.
        reserves, unavailable = self._single_reserve(home, owner, wanted)
        if reserves:
            mux.restart_session(now)
            return reserves, unavailable, True
        return {}, unavailable, False

    def _release_replaced_guest(self, tuning, previous):
        mux = tuning.mux
        if previous is None or previous is mux.source_stream:
            return
        foreign = {slot: pair for slot, pair in tuning.sources.items() if slot != mux.home_slot}
        if len(foreign) < 2:
            return
        dropped = []
        for slot, pair in foreign.items():
            if pair[1] is previous:
                del tuning.sources[slot]
                dropped.append(pair)
        self._release_unused(dropped)

    def _playback_candidates(self, tuning, now):
        # A warming home must not hide a ready stable reserve.
        return tuning.candidates()

    def publish_failover(self, mux: FailoverMux, token: str, *, request=None, player=None) -> bytes | None:
        """Serialize CDN placement decisions across users for stable capacity.

        The usage snapshot never counts inactive TV sessions. A healthy
        home CDN always takes priority; each source may carry only one
        guest TV, preserving space for its owner's own playback.
        """
        with self.lock:
            now = time.monotonic()
            current = self.tunings.get(mux.home_slot)
            if current is None or current.mux is not mux or (request is not None and current is not request):
                return None  # An earlier manifest request finished warming after a retune.
            current.note_player(player, now)
            usage = self._guest_usage(mux.home_slot, now)
            previous = mux.source_stream
            if self.adaptive_pool is not None:
                playlist = self.adaptive_pool.playlist(current, token, now)
            else:
                playlist = mux.playlist(token, self._playback_candidates(current, now), now=now, usage=usage)
            if playlist:
                if self.adaptive_pool is None:
                    self._release_replaced_guest(current, previous)
                current.checkpoint.reserve(self._checkpoint_path(mux.home_slot), mux.next_sequence)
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
            if self.tunings.get(home) is not tuning:
                return True, {}
            if timed_out and self.adaptive_pool is not None:
                context = self.adaptive_pool.admission_timeout(tuning)
                if context:
                    return False, context
            if timed_out and tuning.manager.telemetry is not None:
                now = time.monotonic()
                context = tuning.diagnostics(self._guest_usage(home, now), now)
                if self.adaptive_pool is not None:
                    context.update(self.adaptive_pool.snapshot(home, tuning.manager,
                                   tuning.manager.channels[tuning.mux.channel_id], tuning))
                return False, context
            return False, {}

    def _guest_usage(self, home, now):
        usage = {}
        for tuning in self.tunings.values():
            other = tuning.mux
            slot = other.source_slot
            if (other.home_slot != home and other.history and slot not in (None, other.home_slot)
                    and now - other.last_request < SESSION_IDLE_SECONDS):
                usage[slot] = usage.get(slot, 0) + 1
        return usage

    def existing_failover(self, token: str, cid: str):
        """Return only the calling TV's private virtual HLS timeline."""
        if (self.store.directory / "multicdn.disabled").exists():
            return None
        with self.lock:
            self._prune_failovers(time.monotonic())
            slot = self._slot_for_token(token)
            return self.failovers.get((slot, cid)) if slot is not None else None

    def _reports_for_cabin(self, home, name):
        result = []
        tuning = self.tunings.get(home)
        for (owner_slot, _), mux in self.failovers.items():
            if owner_slot != home:
                continue
            status = mux.status()
            status["tuned"] = tuning is not None and tuning.mux is mux
            status["home_name"] = name
            for source in status["sources"]:
                if source["cabinet"] == home:
                    source["name"] = name
            result.append(status)
        return result

    def failover_status(self, token: str):
        """TV links only expose the calling cabinet's sessions and name."""
        with self.lock:
            self._prune_failovers(time.monotonic())
            for row in self.store.all():
                if row["token"] == token:
                    return self._reports_for_cabin(row["slot"], row["name"])
            return None

    def _monitor_viewers(self, tuning, now):
        """Admin-only pseudonyms; never expose raw device IDs, IPs or user agents."""
        result = []
        home = tuning.mux.home_slot
        preview_available = self._preview_available(tuning, now)
        for player, seen in tuning.players.items():
            if now - seen >= SESSION_IDLE_SECONDS:
                continue
            explicit = isinstance(player, str)
            identity = json.dumps([home, "device" if explicit else "legacy", player],
                                  ensure_ascii=False, separators=(",", ":"))
            viewer_id = hmac.digest(self.store.monitor_token.encode("utf-8"),
                                    identity.encode("utf-8"), "sha256")[:12].hex()
            result.append({"id": viewer_id, "identified": explicit,
                           "last_seen_seconds": round(max(0, now - seen), 1)})
            if preview_available:
                result[-1]["preview_id"] = tuning.viewer_previews[player]
        return sorted(result, key=lambda row: row["id"])

    def _preview_available(self, tuning, now):
        mux = tuning.mux
        return (not tuning.ended.is_set() and bool(mux.history)
                and now - mux.last_request < SESSION_IDLE_SECONDS)

    def monitor_preview(self, preview_id, sequence=None):
        """Passive, admin-only view of issued virtual video. No routing or lease touches."""
        with self.lock:
            if (self.store.directory / "multicdn.disabled").exists():
                return None
            now = time.monotonic()
            for tuning in self.tunings.values():
                if tuning.players:
                    if not any(key == preview_id and now - tuning.players[player] < SESSION_IDLE_SECONDS
                               for player, key in tuning.viewer_previews.items()):
                        continue
                elif tuning.preview_id != preview_id:
                    continue
                mux = tuning.mux
                with mux.lock:
                    if not self._preview_available(tuning, now):
                        return None
                    if sequence is not None:
                        return mux.segment(sequence)
                    lines = ["#EXTM3U", "#EXT-X-VERSION:3",
                             f"#EXT-X-TARGETDURATION:{mux.target_duration}",
                             f"#EXT-X-MEDIA-SEQUENCE:{mux.history[0].number}",
                             f"#EXT-X-DISCONTINUITY-SEQUENCE:{mux.discontinuity_sequence}"]
                    for entry in mux.history:
                        if entry.discontinuity:
                            lines.append("#EXT-X-DISCONTINUITY")
                        lines.extend((f"#EXTINF:{entry.duration:.3f},", f"segment/{entry.number}.ts"))
                    return ("\n".join(lines) + "\n").encode("utf-8")
        return None

    def monitor_snapshot(self):
        """Read all cabinets under the same routing lock. Requires the admin credential."""
        with self.lock:
            now = time.monotonic()
            self._prune_failovers(now)
            enabled = not (self.store.directory / "multicdn.disabled").exists()
            viewers = {}
            load = {slot: 0 for slot in (1, 2, 3, 4, 5)}
            for home, tuning in self.tunings.items():
                mux = tuning.mux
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
                tuning = self.tunings.get(home)
                for report in reports:
                    report["tuned"] = enabled and report["tuned"]
                    report["source_viewer_load"] = load
                    if report["tuned"]:
                        report["viewer_devices"] = self._monitor_viewers(tuning, now)
                        if not tuning.players and self._preview_available(tuning, now):
                            report["preview_id"] = tuning.preview_id
                        usage = self._guest_usage(tuning.mux.home_slot, now)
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
                            cabin["playing"] = tuning is not None
                status["multi_cdn_diagnostics"] = diagnostic
                result[home] = status
            return result

    def pilot_diagnostics(self, token: str):
        """Read-only status for all-channel multi-CDN, without creating streams.

        The method name is kept for compatibility with the gateway status
        route. Public TV tokens reveal only their own viewing activity.
        """
        with self.lock:
            profiles = self.store.all()
            for row in profiles:
                if row["token"] == token:
                    enabled = not (self.store.directory / "multicdn.disabled").exists()
                    return self._diagnostics(token, row["slot"], profiles, enabled)
            return None

    def _diagnostics(self, token, home, profiles, enabled):
        recent = [
            (mux.last_request, cid, mux)
            for (slot, cid), mux in self.failovers.items() if slot == home
        ]
        selected = max(recent, default=None)
        channel_id = selected[1] if selected is not None else None
        owner = self.routes.get(token)
        wanted = owner[0].channels.get(channel_id) if owner and channel_id else None
        cabins = []
        for profile in profiles:
            slot = profile["slot"]
            route = self.routes.get(profile["token"])
            manager = route[0] if route else None
            match = None
            if manager and wanted:
                match = wanted.id if slot == home else self._matching_channel_id(owner[0], manager, wanted)
            cabin = {
                "slot": slot,
                "name": profile["name"] if slot == home else f"Кабинет {slot}",
                "configured": manager is not None,
                "channel_found": match is not None if wanted else bool(manager and manager.channels),
                "channel_name": wanted.name if slot == home and wanted else None,
            }
            if slot == home:
                cabin["playing"] = False
                if manager is not None:
                    with manager.lock:
                        cabin["playing"] = any(
                            not stream.standby for stream in manager.active.values())
            cabins.append(cabin)
        return {
            "enabled": enabled,
            "home_cabinet": home,
            "pilot_active": bool(recent),
            "primary_channel_found": bool(owner and owner[0].channels),
            "selected_channel": wanted.name if wanted else None,
            "possible_names": [],
            "cabins": cabins,
        }

    def close(self):
        with self.lock:
            self.closed = True
            for home in list(self.tunings):
                self._end_tuning(home)
            for _, manager in self.managers.values():
                manager.close()
            self.managers.clear()
            self.routes.clear()


def create_profile_registry(store, *args, **kwargs):
    """Keep the proven route as default; opt in to the isolated pilot."""
    if (store.directory / "multi-output-1.enabled").exists():
        from iptv_multi_output import MultiOutputProfileRegistry
        return MultiOutputProfileRegistry(store, *args, **kwargs)
    return ProfileRegistry(store, *args, **kwargs)
