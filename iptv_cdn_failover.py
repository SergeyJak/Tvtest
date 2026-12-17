"""Per-channel HLS CDN failover: one virtual timeline per TV and channel.

Every on-demand channel uses its TV cabin's own upstream as the primary source.
Each source is pulled by its own existing Gateway worker/cache; never splice
upstream HLS sequence numbers, timestamps or provider URLs together.
"""
from __future__ import annotations

import math
import secrets
import threading
import time
from dataclasses import dataclass
from collections import OrderedDict
from weakref import WeakKeyDictionary

PILOT_NAME = "vf теория большого взрыва"
WINDOW_SEGMENTS = 12
MAX_VIRTUAL_BYTES = 64 * 1024 * 1024
MAX_RETIRED_BYTES = 64 * 1024 * 1024
RETIRED_SEGMENT_SECONDS = 120.0
SWITCH_COOLDOWN = 18.0
PUBLISH_STALL_SECONDS = 18.0
QUALITY_SAMPLES = 3
RECOVERY_CACHE_SEGMENTS = 3
START_SPEED_MARGIN = 0.20
SESSION_IDLE_SECONDS = 45.0
MAX_GUESTS_PER_SOURCE = 1  # Reserve capacity for the source's owner.


def is_pilot(name: str) -> bool:
    return " ".join(name.casefold().split()) == PILOT_NAME


@dataclass(frozen=True)
class VirtualSegment:
    number: int
    duration: float
    content: bytes
    discontinuity: bool
    source_slot: int


class FailoverMux:
    """Emit monotonic virtual HLS sequences across complete source switches.

    An immutable copy/reference of each published transport-stream segment
    remains available for old TV segment requests even if its source worker
    advances or rotates. EXT-X-DISCONTINUITY resets the decoder on a change.
    Adaptive playback verifies cross-source boundaries using cached content;
    independent encodes without a common anchor cannot be safely joined.
    """

    def __init__(self, home_slot: int = 1, *, channel_id: str | None = None,
                 channel_name: str = "VF Теория большого взрыва", first_sequence: int = 1):
        if home_slot not in (1, 2, 3, 4, 5):
            raise ValueError("Unknown home cabin")
        self.home_slot = home_slot
        self.channel_id = channel_id
        self.channel_name = channel_name
        self.lock = threading.RLock()
        self.source_slot = None
        self.source_stream = None
        self.generation = secrets.token_hex(12)
        self.next_sequence = first_sequence
        self.history: list[VirtualSegment] = []
        # The advertised window and previously issued bytes have different
        # lifetimes. Retain the immutable bytes across CDN discontinuities.
        self.retired: OrderedDict[int, tuple[float, VirtualSegment]] = OrderedDict()
        self.retired_bytes = 0
        self.discontinuity_sequence = 0
        self.target_duration = 1
        self.switches = 0
        self.switch_events: list[dict] = []  # Last 20 choices, sanitized.
        self.last_switch = 0.0
        self.backup_blocker = None
        self.last_progress = 0.0
        self.last_request = time.monotonic()
        # Keep cursors across switches and idle sessions, without retaining old caches.
        self.published_cursors = WeakKeyDictionary()  # worker -> (cache epoch, sequence)
        self.slots_seen: list[int] = []
        self.source_health: dict[int, dict] = {}

    @staticmethod
    def _health(stream) -> dict:
        details = stream.gateway.status()
        import json
        data = json.loads(details)
        age = data.get("seconds_since_segment_download")
        ready = bool(data.get("ready"))
        # A stale cache can remain READY long after the provider has stopped.
        target = data.get("target_duration_seconds") or 6
        fresh = (ready and not data.get("upstream_stalled") and age is not None
                 and age < max(20, 2.5 * target))
        samples = data.get("segment_transfer_samples")
        ratio = data.get("segment_transfer_ratio")
        maximum = data.get("segment_transfer_max_ratio")
        minimum = data.get("segment_transfer_min_ratio")
        clean = not (data.get("manifest_failure_streak") or data.get("segment_failure_streak"))
        # A ready real Gateway has fetched at least three segments. Permit
        # prefilled/no-error caches and older status producers for compatibility.
        stable = fresh and clean and (
            (samples is None or (samples == 0 and not data.get("errors")))
            or (samples >= QUALITY_SAMPLES and maximum is not None and maximum <= 1.0))
        buffer = data.get("effective_buffer_delay_seconds")
        pressured = (samples is not None and samples >= QUALITY_SAMPLES
                     and minimum is not None and minimum >= 1.0
                     and buffer is not None and buffer <= 2 * (data.get("target_duration_seconds") or 6))
        return {
            "ready": ready,
            "fresh": fresh,
            "stable": stable,
            "clean": clean,
            "pressured": pressured,
            "transfer_ratio": ratio,
            "transfer_samples": samples,
            "target_seconds": target,
            "switch_ready": stable and (
                samples is None or samples == 0
                or (buffer is not None and buffer >= 2 * target)),
            "age_seconds": age,
            "buffer_seconds": data.get("effective_buffer_delay_seconds"),
            "contiguous_tail_seconds": data.get("contiguous_tail_seconds"),
            "published_age_seconds": data.get("seconds_since_published_advance"),
            "published_sequence": data.get("last_published_sequence"),
            "downloaded_sequence": data.get("last_downloaded_sequence"),
            "cached_mib": data.get("cached_mib"),
            "errors": data.get("errors"),
            "slow_segments": data.get("slow_segments"),
        }

    def _alternates(self, streams, usage: dict[int, int], *, allow_fresh_start=False,
                    recovering_continuously=False, cached_recovery=False):
        """Choose stable alternatives; home breaks a speed tie."""
        eligible = [slot for slot, stream in streams.items()
                    if stream is not self.source_stream
                    and (self.source_health[slot]["stable"] if not cached_recovery else
                         (self.source_health[slot]["fresh"] and self.source_health[slot]["clean"]
                          and not self.source_health[slot]["stable"]))
                    and (self.source_slot is None or recovering_continuously
                         or self.source_health[slot]["switch_ready"])
                    and (slot == self.home_slot or
                         usage.get(slot, 0) < MAX_GUESTS_PER_SOURCE)]

        def rank(slot):
            health = self.source_health[slot]
            ratio = health["transfer_ratio"]
            return (ratio is not None, -(ratio if ratio is not None else 0),
                    -usage.get(slot, 0), health["buffer_seconds"] or 0,
                    -(health["age_seconds"] or 0), -slot)

        ordered = sorted(eligible, key=rank, reverse=True)
        if self.home_slot in ordered:
            home_ratio = self.source_health[self.home_slot]["transfer_ratio"]
            fastest_ratio = self.source_health[ordered[0]]["transfer_ratio"]
            if (home_ratio is None or fastest_ratio is None
                    or fastest_ratio >= home_ratio * (1 - START_SPEED_MARGIN)):
                ordered.remove(self.home_slot)
                ordered.insert(0, self.home_slot)
        # With no proven stable source, the initial home may still be playable.
        # Never use this exception for switching an existing viewer.
        if self.source_slot is None and not ordered and not cached_recovery:
            if allow_fresh_start:
                ordered = sorted((slot for slot in streams if self.source_health[slot]["fresh"]),
                                 key=rank, reverse=True)
            elif self.home_slot in streams and self.source_health[self.home_slot]["fresh"]:
                ordered.append(self.home_slot)
        return ordered

    def _prune_retired(self, now):
        for number, (expires, entry) in list(self.retired.items()):
            if expires <= now:
                self.retired_bytes -= len(entry.content)
                del self.retired[number]
        while self.retired and self.retired_bytes > MAX_RETIRED_BYTES:
            _, (_, entry) = self.retired.popitem(last=False)
            self.retired_bytes -= len(entry.content)

    def _append(self, duration: float, payload: bytes, source_slot: int, *, discontinuity: bool, now: float):
        self.history.append(VirtualSegment(self.next_sequence, duration, payload, discontinuity, source_slot))
        self.target_duration = max(self.target_duration, math.ceil(duration))
        self.next_sequence += 1
        while (len(self.history) > WINDOW_SEGMENTS
               or (len(self.history) > 3 and
                   sum(len(item.content) for item in self.history) > MAX_VIRTUAL_BYTES)):
            removed = self.history.pop(0)
            lifetime = max(RETIRED_SEGMENT_SECONDS,
                           removed.duration + sum(item.duration for item in self.history))
            self.retired[removed.number] = (now + lifetime, removed)
            self.retired_bytes += len(removed.content)
            if removed.discontinuity:
                self.discontinuity_sequence += 1
        self._prune_retired(now)

    def restart_session(self, now: float):
        """Start a new viewing session without reusing stale video or sequence IDs."""
        with self.lock:
            if self.source_stream is not None:
                self.source_stream.gateway.note_adaptive_cursor(None, None)
            self.discontinuity_sequence += sum(segment.discontinuity for segment in self.history)
            self.history.clear()
            self.retired.clear()
            self.retired_bytes = 0
            self.source_slot = None
            self.source_stream = None
            self.last_progress = 0.0
            self.last_switch = 0.0
            self.last_request = now
            # Keep next_sequence and each worker's last published cursor.

    def has_unpublished(self, stream) -> bool:
        """Can this worker advance this viewer's timeline on the next poll?"""
        gateway = stream.gateway
        with self.lock, gateway.lock:
            window = gateway.published(commit=False)
            epoch, last = self.published_cursors.get(stream, (gateway.cache_epoch, None))
            return bool(window and (epoch != gateway.cache_epoch or last is None or window[-1][0] > last))

    def start_from_ready(self, slot, stream, now: float) -> bool:
        """Capture an initial HLS window before the router switches the viewer."""
        gateway = stream.gateway
        with self.lock, gateway.lock:
            if gateway.stop.is_set() or not self._health(stream)["stable"]:
                return False
            if not self.has_unpublished(stream):
                return False
            self.restart_session(now)
            return self._publish_from(slot, stream, now)

    @staticmethod
    def _cached_bridge(gateway, previous, window):
        """Advance one cached segment when the HLS window has moved past the cursor."""
        if not window or window[0][0] <= previous + 1:
            return []
        next_segment = gateway.cache.get(previous + 1)
        # A hole farther ahead must not hide this verified next fragment.
        return [(previous + 1, next_segment[0])] if next_segment else []

    def _aligned_switch_window(self, gateway, window, *, allow_cached_next=False):
        """Use byte-identical cached video as a verified cross-CDN boundary.

        None means no common anchor is known, [] means a known overlap is
        not ready to advance continuously. Never assume equal upstream
        sequence numbers represent equal programme time on different CDNs.
        """
        anchor = self.history[-1]
        matches = [seq for seq, (duration, payload) in gateway.cache.items()
                   if abs(duration - anchor.duration) <= 0.05 and payload == anchor.content]
        if len(matches) == 1:
            previous = matches[0]
            following = self._cached_bridge(gateway, previous, window)
            if not following:
                following = [row for row in window if row[0] > previous]
            if (not following or following[0][0] != previous + 1
                    or any(b[0] != a[0] + 1 for a, b in zip(following, following[1:]))):
                # The standby's own delayed edge may lag the TV. On loss,
                # release at most one exact next fragment, not its live tail.
                cached = gateway.cache.get(previous + 1) if allow_cached_next else None
                if cached is None:
                    return []
                following = [(previous + 1, cached[0])]
            return self._new_video_prefix(gateway, following)
        if matches:
            return []
        # An alternative that contains previously issued video but not our
        # last segment may still be behind; never jump back into that overlap.
        if any(payload == entry.content and abs(duration - entry.duration) <= 0.05
               for duration, payload in gateway.cache.values() for entry in self.history):
            return []
        return None

    def _new_video_prefix(self, gateway, window):
        """Publish only consecutive new video, including while old bytes are retained."""
        seen = self._seen_video()
        for index, (seq, _) in enumerate(window):
            cached = gateway.cache.get(seq)
            if cached is None or not cached[1] or cached[1] in seen:
                return window[:index]
            seen.add(cached[1])
        return window

    def _seen_video(self):
        seen = {entry.content for entry in self.history}
        seen.update(entry.content for _, entry in self.retired.values())
        return seen

    def _drain_previous_epoch(self, slot, stream, epoch, last, now):
        """Emit the next still-cached old segment, without moving into the new epoch."""
        rows = stream.gateway.previous_epoch_segments(epoch, last)
        if not rows:
            return None
        seq, duration, payload = rows[0]
        if seq != last + 1 or not payload or payload in self._seen_video():
            return None
        if now < self.last_progress + self.history[-1].duration:
            return False
        self._append(duration, payload, slot, discontinuity=False, now=now)
        self.published_cursors[stream] = (epoch, seq)
        stream.gateway.note_adaptive_cursor(epoch, seq)
        self.last_progress = now
        return True

    def reserve_recent_overlap(self, stream) -> int | None:
        """Latest confirmed virtual segment in a small recent playback window.

        Observation only: this is not evidence that the next fragment can
        already be delivered. A normal reserve may lag the edge by one poll.
        """
        gateway = stream.gateway
        with self.lock, gateway.lock:
            if stream is self.source_stream:
                return None
            for anchor in reversed(self.history[-3:]):
                matches = sum(
                    1 for duration, payload in gateway.cache.values()
                    if abs(duration - anchor.duration) <= 0.05 and payload == anchor.content
                )
                if matches == 1:
                    return anchor.number
            return None

    def has_aligned_reserve(self, stream) -> bool:
        """Check whether a standby can continue now, without publishing to the TV."""
        gateway = stream.gateway
        with self.lock, gateway.lock:
            if not self.history or stream is self.source_stream:
                return False
            epoch = gateway.cache_epoch
            previous_epoch, last = self.published_cursors.get(stream, (epoch, None))
            aligned = self._aligned_switch_window(
                gateway, gateway.published(commit=False), allow_cached_next=True)
            return bool(aligned and (epoch != previous_epoch or last is None or aligned[0][0] > last))

    def _publish_from(self, slot, stream, now: float, *, reason: str = "START",
                      align_switch=False, allow_cached_next=False, cached_recovery=False) -> bool:
        """Select a worker only when it contributes playable, unseen video."""
        gateway = stream.gateway
        switching = stream is not self.source_stream
        with gateway.lock:
            epoch = gateway.cache_epoch
            previous_epoch, last = self.published_cursors.get(stream, (epoch, None))
            reset = epoch != previous_epoch
            if reset:
                last = None
            aligned = None
            # A replacement worker or a cache epoch reset has no comparable
            # upstream sequence numbers. In adaptive mode require the exact
            # last published content even during an outage.
            verify_boundary = align_switch and bool(self.history) and (switching or reset)
            preview = gateway.published(commit=False) if align_switch else None
            if verify_boundary:
                aligned = self._aligned_switch_window(
                    gateway, preview, allow_cached_next=allow_cached_next)
                if not aligned:
                    self.backup_blocker = "UNVERIFIED_CDN_BOUNDARY"
                    return False
                if last is not None and aligned[0][0] <= last:
                    self.backup_blocker = "UNVERIFIED_CDN_BOUNDARY"
                    return False
            if cached_recovery:
                # A recent slow transfer alone is not a reason to keep a
                # stopped viewer waiting. Require a unique byte-identical
                # boundary, then three contiguous unseen segments in cache.
                if not aligned:
                    return False
                health = self._health(stream)
                if not health["fresh"] or not health["clean"]:
                    return False
                first = aligned[0][0]
                ahead = [(seq, gateway.cache[seq][0])
                         for seq in range(first, first + RECOVERY_CACHE_SEGMENTS)
                         if seq in gateway.cache]
                if len(self._new_video_prefix(gateway, ahead)) != RECOVERY_CACHE_SEGMENTS:
                    return False
                aligned = ahead[:1]  # Resume at the next segment, not the live edge.
            cached_handoff = cached_recovery or (
                allow_cached_next and bool(aligned) and len(aligned) == 1
                and (not preview or aligned[0][0] > preview[-1][0]))
            if cached_handoff and not cached_recovery and not self._health(stream)["stable"]:
                # Ranking may have sampled the previous epoch. Recheck the
                # current one under the same lock as cache proof and commit.
                self.backup_blocker = "UNVERIFIED_CDN_BOUNDARY"
                return False
            if switching and last is not None and not cached_handoff:
                # Looking at a previously used standby must not move its player's cursor.
                window = preview if align_switch else gateway.published(commit=False)
                if not window or window[-1][0] <= last:
                    return False
            window = preview if align_switch else gateway.published()
            same_cache_step = False
            if aligned is not None:
                if not cached_handoff and (not window or window[-1][0] < aligned[-1][0]):
                    return False
                window = aligned
            elif (align_switch and not switching and last is not None
                  and (bridge := self._cached_bridge(gateway, last, window))):
                if now < self.last_progress + self.history[-1].duration:
                    return False
                window = bridge
            elif last is not None:
                window = [row for row in window if row[0] > last]
                if (align_switch and not switching and not reset and self.history
                        and not preview and last + 1 in gateway.cache):
                    # An evicted published edge and a short run beyond a gap
                    # can hide an exact next fragment on the selected source.
                    # Release only that fragment, at the established cadence.
                    if now < self.last_progress + self.history[-1].duration:
                        return False
                    window = [(last + 1, gateway.cache[last + 1][0])]
                    same_cache_step = True
            if align_switch and self.history and aligned is None and last is not None:
                # A short post-gap run can be invisible in Gateway.published().
                # Distinguish that real hole from normal waiting at the live edge.
                hidden_gap = (not window and last + 1 not in gateway.cache
                              and any(seq > last + 1 for seq in gateway.cache))
                visible_gap = window and (window[0][0] != last + 1
                    or any(b[0] != a[0] + 1 for a, b in zip(window, window[1:])))
                if hidden_gap or visible_gap:
                    self.backup_blocker = "UNVERIFIED_SOURCE_GAP"
                    return False
            if (switching or reset) and aligned is None:
                window = window[-3:]
            if align_switch and window:
                # A bridge may release one segment at a time. Recheck each
                # later batch even after the initial CDN boundary was accepted.
                if self.history and aligned is None:
                    window = self._new_video_prefix(gateway, window)
                    if not window:
                        self.backup_blocker = "REPEATED_SOURCE_SEGMENT"
                        return False
                if not (cached_handoff or same_cache_step):
                    committed = gateway.published()
                    if not committed or committed[-1][0] < window[-1][0]:
                        return False
            records = [(seq, duration, gateway.segment(seq)) for seq, duration in window]
            if not records or any(not payload for _, _, payload in records):
                return False
            if align_switch:
                # The downloader may reset as soon as its lock is released.
                # Protect the viewer's next sequence before that can happen.
                if (cached_handoff or same_cache_step) and not gateway.commit_verified_adaptive_next(
                        epoch, records[-1][0], pace_recovery=(cached_recovery or same_cache_step)):
                    return False
                gateway.note_adaptive_cursor(epoch, records[-1][0])
        boundary = switching or reset
        for seq, duration, payload in records:
            gap = last is not None and seq != last + 1
            self._append(duration, payload, slot,
                         discontinuity=self.next_sequence > 1 and (boundary or gap), now=now)
            last = seq
            boundary = False

        if switching:
            if align_switch and self.source_stream is not None:
                self.source_stream.gateway.note_adaptive_cursor(None, None)
            prior = self.source_slot
            if prior is not None:
                self.switches += 1
            self.last_switch = now
            self.source_slot = slot
            self.source_stream = stream
            # Never expose provider URLs, account tokens or worker IDs.
            self.switch_events.append({
                "at": round(time.time()),
                "from_cabinet": prior,
                "to_cabinet": slot,
                "reason": reason if prior is not None else "START",
                "kind": "switch" if prior is not None else "start",
            })
            if len(self.switch_events) > 20:
                del self.switch_events[:-20]
        self.published_cursors[stream] = (epoch, last)
        self.last_progress = now
        return True

    def _recover_epoch(self, slot, current, sources, usage, now):
        """Take a proved live handoff before old footage moves past its anchor."""
        cursor = self.published_cursors.get(current)
        gateway = current.gateway
        if not cursor or not self.history:
            return False, False
        previous_epoch, last = cursor
        with gateway.lock:
            if gateway.cache_epoch == previous_epoch:
                return False, False
        # The selected epoch is already gone, even if the restarted
        # downloader reports healthy. Do not wait for the drain timer.
        for reserve in self._alternates(sources, usage, recovering_continuously=True):
            if self._publish_from(reserve, sources[reserve], now, reason="SOURCE_RESTARTED",
                                  align_switch=True, allow_cached_next=True):
                self.backup_blocker = None
                return True, True
        with gateway.lock:
            drained = self._drain_previous_epoch(slot, current, previous_epoch, last, now)
        return False, bool(drained)

    def playlist(self, token: str, candidates: list[tuple[int, object]], *,
                 now: float | None = None, usage: dict[int, int] | None = None,
                 allow_fresh_start: bool = False, align_switch: bool = False):
        """Emit one stable HLS timeline, failing over on *published* video stalls.

        A CDN can continue downloading while the TV-facing HLS playlist is
        frozen on a gap. Check progress after trying the current source, not
        just the age of its last downloaded segment.
        """
        now = time.monotonic() if now is None else now
        sources = {slot: stream for slot, stream in candidates}
        usage = usage or {}
        with self.lock:
            if (self.history and now >= self.last_request
                    and now - self.last_request >= SESSION_IDLE_SECONDS):
                # A stopped TV must not be served segments from the old session.
                self.restart_session(now)
            self.last_request = now
            self._prune_retired(now)
            self.slots_seen = sorted(sources)
            self.source_health = {slot: self._health(stream) for slot, stream in sources.items()}
            selected = self.source_slot
            current = sources.get(selected)
            if current is not self.source_stream:
                current = None

            fresh = current is not None and self.source_health[selected]["fresh"]
            # Even a temporarily stale upstream may still advance playback
            # from its contiguous cache. Do not switch merely on stale download
            # age while that cache is still feeding the television.
            self.backup_blocker = None
            # For the selected worker the exact-cache path only applies
            # after an epoch reset; healthy steady playback stays paced.
            advanced = current is not None and self._publish_from(
                selected, current, now, align_switch=align_switch,
                allow_cached_next=align_switch and self.source_health[selected]["stable"])
            epoch_switched = False
            if current is not None and align_switch and not advanced:
                epoch_switched, advanced = self._recover_epoch(selected, current, sources, usage, now)
            # A single slow transfer is not an outage. Wait for the
            # published timeline to stop, accounting for long HLS segments.
            target = self.source_health[selected]["target_seconds"] if current is not None else 0
            stalled = now - self.last_progress >= max(PUBLISH_STALL_SECONDS, 2 * target)
            needs_replacement = current is None or (not fresh and not advanced and stalled)
            pressured = current is not None and self.source_health[selected]["pressured"]
            # A proved gap/replay is different from a slow download: waiting
            # cannot advance this window. Try only a verified continuation now,
            # even if the ordinary anti-flap cooldown has not elapsed.
            blocked = (align_switch and not advanced and self.backup_blocker in
                       ("UNVERIFIED_SOURCE_GAP", "REPEATED_SOURCE_SEGMENT", "UNVERIFIED_CDN_BOUNDARY"))
            can_switch = current is None or blocked or now - self.last_switch >= SWITCH_COOLDOWN
            if not epoch_switched and can_switch and (needs_replacement or stalled or pressured or blocked):
                reason = ("SOURCE_RESTARTED" if current is None and selected is not None else
                          "SOURCE_UNAVAILABLE" if not fresh else
                          "PUBLISH_STALL" if stalled or blocked else "BUFFER_PRESSURE")
                # A verified playable next segment beats waiting for more
                # headroom after loss. Elective switches keep the buffer gate.
                recovering = align_switch and (needs_replacement or stalled or blocked)
                for slot in self._alternates(sources, usage, allow_fresh_start=allow_fresh_start,
                                             recovering_continuously=recovering):
                    # Adaptive continuity is required even in a real outage.
                    # Keep published video instead of silently skipping.
                    if self._publish_from(slot, sources[slot], now, reason=reason,
                                          align_switch=align_switch, allow_cached_next=recovering):
                        self.backup_blocker = None
                        break
                else:
                    # Only a genuinely stuck viewer may use slower cached
                    # footage, and only after all quality-qualified reserves.
                    resumed = False
                    if align_switch and self.history and not advanced and (stalled or current is None):
                        for slot in self._alternates(sources, usage, recovering_continuously=True,
                                                     cached_recovery=True):
                            if self._publish_from(slot, sources[slot], now, reason="VERIFIED_CACHED_RECOVERY",
                                                  align_switch=True, allow_cached_next=True,
                                                  cached_recovery=True):
                                self.backup_blocker = None
                                resumed = True
                                break
                    if not resumed:
                        self.backup_blocker = self.backup_blocker or "NO_READY_BACKUP"
            elif not epoch_switched and not can_switch and (needs_replacement or stalled or pressured):
                self.backup_blocker = self.backup_blocker or "SWITCH_COOLDOWN"

            if not self.history:
                return None
            target = self.target_duration  # Remain stable across HLS window changes.
            output = [
                "#EXTM3U", "#EXT-X-VERSION:3",
                f"#EXT-X-TARGETDURATION:{target}",
                f"#EXT-X-MEDIA-SEQUENCE:{self.history[0].number}",
                f"#EXT-X-DISCONTINUITY-SEQUENCE:{self.discontinuity_sequence}",
            ]
            for entry in self.history:
                if entry.discontinuity:
                    output.append("#EXT-X-DISCONTINUITY")
                output.append(f"#EXTINF:{entry.duration:.3f},")
                output.append(f"/{token}/segment/{self.generation}.{entry.number}.ts")
            return ("\n".join(output) + "\n").encode("utf-8")

    def segment_record(self, sequence: int) -> VirtualSegment | None:
        with self.lock:
            for entry in self.history:
                if entry.number == sequence:
                    return entry
            retired = self.retired.get(sequence)
            return retired[1] if retired else None

    def segment(self, sequence: int) -> bytes | None:
        entry = self.segment_record(sequence)
        return entry.content if entry else None

    def status(self) -> dict:
        with self.lock:
            return {
                "enabled": True,
                "channel": self.channel_name,
                "channel_id": self.channel_id,
                "home_cabinet": self.home_slot,
                "selected_cabinet": self.source_slot,
                "available_cabinets": list(self.slots_seen),
                "switches": self.switches,
                "switch_history": list(reversed(self.switch_events)),
                "last_playlist_progress_seconds": (
                    round(max(0.0, time.monotonic() - self.last_progress), 1)
                    if self.last_progress else None),
                "seconds_since_last_probe": round(max(0.0, time.monotonic() - self.last_request), 1),
                "virtual_segment_sequence": self.history[-1].number if self.history else None,
                "cached_video_seconds": round(sum(segment.duration for segment in self.history), 1),
                "retired_segment_count": len(self.retired),
                "retired_segment_mib": round(self.retired_bytes / 1048576, 2),
                "sources": [
                    {"cabinet": slot, **data}
                    for slot, data in sorted(self.source_health.items())
                ],
            }
