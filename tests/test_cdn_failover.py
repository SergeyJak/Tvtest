"""Three-CDN VF pilot: no private URLs, no cross-account paths, no HLS mixing."""
import json
import threading
import unittest
from unittest.mock import patch

from iptv_cdn_failover import FailoverMux, is_pilot
from iptv_gateway import Gateway


class FakeGateway:
    def __init__(self, label):
        self.lock = threading.RLock()
        self.cache_epoch = 0
        self.label = label
        self.fresh = True
        self.segments = [(100, 6.0), (101, 6.0), (102, 6.0)]
        self.payload = {seq: f"{label}-{seq}".encode() for seq, _ in self.segments}

    def note_adaptive_cursor(self, epoch, last):
        self.adaptive_cursor = (epoch, last)

    def previous_epoch_segments(self, epoch, after):
        return [row for row in getattr(self, "previous_rows", {}).get(epoch, []) if row[0] > after]

    def published(self, commit=True):
        return list(self.segments)

    def segment(self, seq, record_miss=False):
        return self.payload.get(seq)

    def status(self):
        return json.dumps({
            "ready": True,
            "upstream_stalled": not self.fresh,
            "seconds_since_segment_download": 1.0 if self.fresh else 40.0,
            "effective_buffer_delay_seconds": 24.0,
            "cached_mib": 0.01, "errors": 0, "slow_segments": 0,
        }).encode()


class FakeStream:
    def __init__(self, label):
        self.gateway = FakeGateway(label)


class MultiCdnTests(unittest.TestCase):
    @staticmethod
    def quality(stream, *, ready=True, ratios=(0.4, 0.4, 0.4), buffer=24, errors=0):
        stream.gateway.status = lambda: json.dumps({
            "ready": ready, "upstream_stalled": False,
            "seconds_since_segment_download": 1.0,
            "effective_buffer_delay_seconds": buffer,
            "segment_transfer_samples": len(ratios),
            "segment_transfer_ratio": sum(ratios) / len(ratios) if ratios else None,
            "segment_transfer_max_ratio": max(ratios, default=None),
            "segment_transfer_min_ratio": min(ratios, default=None),
            "target_duration_seconds": 6, "errors": errors,
        }).encode()

    @staticmethod
    def adaptive_window(stream, rows, visible=None):
        gateway = stream.gateway
        gateway.cache = {seq: (6.0, payload) for seq, payload in rows}
        gateway.payload = {seq: payload for seq, payload in rows}
        gateway.segments = [(seq, 6.0) for seq, _ in rows
                            if visible is None or seq in visible]

    def real_adaptive_gateway(self, rows, delay):
        stream = FakeStream("test")
        stream.gateway = Gateway('http://upstream.test', delay=delay, startup_reserve=0,
                                 verify_sequence_restarts=True)
        for seq, payload in rows:
            stream.gateway.cache[seq] = (6., payload)
        stream.gateway.latest = rows[-1][0]
        self.quality(stream)
        return stream

    def test_adaptive_stall_uses_slow_reserve_only_with_proven_cached_headroom(self):
        for case in ("aligned", "no_anchor", "gap", "replay", "too_short", "stale",
                     "busy", "primary_resumes", "healthy_reserve"):
            with self.subTest(case=case):
                mux = FailoverMux(home_slot=3)
                current = FakeStream("current")
                self.adaptive_window(current, [(100, b"a"), (101, b"b"), (102, b"c")])
                self.quality(current)
                rows = [(i, f"reserve-{i}".encode()) for i in range(200, 220)]
                rows[14] = (214, b"x" if case == "no_anchor" else b"c")
                if case == "gap":
                    rows = [row for row in rows if row[0] != 216]
                if case == "replay":
                    rows[15] = (215, b"b")
                if case == "too_short":
                    rows = rows[:16]
                standby = self.real_adaptive_gateway(rows, 90)
                self.quality(standby, ratios=(0.45, 1.7, 0.6), buffer=90, ready=case != "stale")
                candidates = [(3, current), (5, standby)]
                healthy = None
                if case == "healthy_reserve":
                    healthy = self.real_adaptive_gateway(rows, 90)
                    candidates.append((2, healthy))
                with patch("iptv_gateway.time.monotonic", return_value=100):
                    mux.playlist("tv", [(3, current)], now=100, align_switch=True)
                    before = mux.next_sequence
                with patch("iptv_gateway.time.monotonic", return_value=113):
                    mux.playlist("tv", candidates, now=113, align_switch=True)
                    self.assertIs(mux.source_stream, current)
                # The viewer-facing list has stalled even if the source probe
                # still calls the last download fresh. Do not fast-forward.
                if case == "primary_resumes":
                    self.adaptive_window(current, [(100, b"a"), (101, b"b"), (102, b"c"), (103, b"d")])
                with patch("iptv_gateway.time.monotonic", return_value=136):
                    mux.playlist("tv", candidates, now=136, align_switch=True,
                                 usage={5: 1} if case == "busy" else {})
                if case in ("aligned", "healthy_reserve"):
                    self.assertIs(mux.source_stream, healthy or standby)
                    self.assertEqual([x.content for x in mux.history if x.number >= before],
                                     [b"reserve-215"])
                    self.assertEqual(mux.history[-1].number, before)
                    self.assertTrue(mux.history[-1].discontinuity)
                    if healthy is None:
                        self.assertEqual(standby.gateway.last_published_seq, 215)
                else:
                    self.assertIs(mux.source_stream, current)
                    self.assertEqual(mux.next_sequence, before + (case == "primary_resumes"))
                    self.assertIsNone(standby.gateway.last_published_seq)

    def test_adaptive_cached_recovery_rapid_manifest_polls_do_not_accelerate_video(self):
        mux = FailoverMux(home_slot=3)
        home = FakeStream("home")
        self.adaptive_window(home, [(100, b"a"), (101, b"b"), (102, b"c")])
        standby = self.real_adaptive_gateway(
            [(i, b"c" if i == 214 else f"reserve-{i}".encode()) for i in range(200, 234)], 90)
        self.quality(standby, ratios=(0.45, 1.7, 0.6), buffer=90)
        sources = [(3, home), (5, standby)]
        with patch("iptv_gateway.time.monotonic", return_value=100):
            mux.playlist("tv", [(3, home)], now=100, align_switch=True)
            before = mux.next_sequence
        for now, expected in ((136, 215), (141.99, 215), (142, 216), (148, 217)):
            with patch("iptv_gateway.time.monotonic", return_value=now):
                # Registry/mux serialize concurrent reads. Repeated reads at
                # identical clock time must return the same published edge.
                for _ in range(4):
                    mux.playlist("tv", sources, now=now, align_switch=True)
                    self.assertIs(mux.source_stream, standby)
                    self.assertEqual(standby.gateway.last_published_seq, expected)
                    self.assertEqual([x.content for x in mux.history if x.number >= before],
                                     [f"reserve-{i}".encode() for i in range(215, expected + 1)])

    def test_adaptive_cached_recovery_keeps_cadence_when_published_segment_evicted(self):
        mux = FailoverMux(home_slot=3)
        home = FakeStream("home")
        self.adaptive_window(home, [(100, b"a"), (101, b"b"), (102, b"c")])
        standby = self.real_adaptive_gateway(
            [(i, b"c" if i == 214 else f"reserve-{i}".encode()) for i in range(200, 234)], 90)
        self.quality(standby, ratios=(0.45, 1.7, 0.6), buffer=90)
        sources = [(3, home), (5, standby)]
        with patch("iptv_gateway.time.monotonic", return_value=100):
            mux.playlist("tv", [(3, home)], now=100, align_switch=True)
            before = mux.next_sequence
        g = standby.gateway
        g.cache[215] = (5., g.cache[215][1])
        g.cache[216] = (7., g.cache[216][1])
        g.cache[217] = (4., g.cache[217][1])
        with patch("iptv_gateway.time.monotonic", return_value=136):
            mux.playlist("tv", sources, now=136, align_switch=True)
            self.assertEqual(g.last_published_seq, 215)
        # Repeatedly simulate byte-budget eviction of the published edge.
        for evicted_through, soon, due in ((215, 140.99, 141), (216, 147.99, 148), (217, 151.99, 152)):
            for seq in list(g.cache):
                if seq <= evicted_through:
                    g.cache.pop(seq)
            for now, expected in ((soon, evicted_through), (due, evicted_through + 1)):
                with patch("iptv_gateway.time.monotonic", return_value=now):
                    for _ in range(4):
                        mux.playlist("tv", sources, now=now, align_switch=True)
                        self.assertEqual(g.last_published_seq, expected)
                        self.assertEqual([x.content for x in mux.history if x.number >= before],
                                         [f"reserve-{i}".encode() for i in range(215, expected + 1)])

    def test_adaptive_empty_source_window_can_release_exact_cached_next_in_pace(self):
        for case in ("direct", "replay", "missing_next", "new_epoch"):
            with self.subTest(case=case):
                mux = FailoverMux(home_slot=3)
                current = self.real_adaptive_gateway([(100, b"a"), (101, b"b"), (102, b"c")], 0)
                reserve = self.real_adaptive_gateway([(503, b"d"), (504, b"e"), (505, b"f")], 0)
                g = current.gateway
                with patch("iptv_gateway.time.monotonic", return_value=100):
                    mux.playlist("tv", [(3, current)], now=100, align_switch=True)
                    before = mux.next_sequence
                    self.assertEqual(g.last_published_seq, 102)
                g.cache.clear()
                if case == "new_epoch":
                    g._reset_cache_epoch()
                if case != "missing_next":
                    g.cache[103] = (6., b"b" if case == "replay" else b"d")
                g.cache.update({105: (6., b"f"), 106: (6., b"g")})
                g.latest = 106
                with patch("iptv_gateway.time.monotonic", return_value=105.99):
                    self.assertEqual(g.published(commit=False), [])
                    mux.playlist("tv", [(3, current), (5, reserve)], now=105.99, align_switch=True)
                    self.assertEqual(mux.next_sequence, before)
                with patch("iptv_gateway.time.monotonic", return_value=106):
                    for _ in range(4):
                        mux.playlist("tv", [(3, current)], now=106, align_switch=True)
                    self.assertIs(mux.source_stream, current)
                    if case != "direct":
                        self.assertEqual(mux.next_sequence, before)
                        continue
                    self.assertEqual(g.last_published_seq, 103)
                    self.assertEqual([x.content for x in mux.history if x.number >= before], [b"d"])
                    self.assertFalse(mux.history[-1].discontinuity)
                with patch("iptv_gateway.time.monotonic", return_value=112):
                    mux.playlist("tv", [(3, current), (5, reserve)], now=112, align_switch=True)
                    resumed = [x for x in mux.history if x.number >= before]
                    self.assertEqual([x.content for x in resumed], [b"d", b"e", b"f"])
                    self.assertEqual([x.source_slot for x in resumed], [3, 5, 5])
                    self.assertEqual([x.discontinuity for x in resumed], [False, True, False])

    def test_adaptive_handoff_uses_cached_next_before_delayed_standby_edge(self):
        mux = FailoverMux()
        source = FakeStream("home")
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, bytes([7]))])
        standby = self.real_adaptive_gateway([(seq, bytes([seq - 198]))
                                              for seq in range(198, 218)], 90)
        with patch("iptv_gateway.time.monotonic", return_value=100):
            mux.playlist("tv", [(1, source)], now=100, align_switch=True)
            before = mux.next_sequence
            standby.gateway.note_reserve_anchor(6., bytes([7]))
            self.assertEqual(standby.gateway.published(False)[-1][0], 202)
            # Rotation must recognize this as an aligned reserve even though
            # its delayed playlist has not reached the boundary at 205.
            self.assertTrue(mux.has_aligned_reserve(standby))
            self.assertIsNone(standby.gateway.last_published_seq)
            mux.playlist("tv", [(1, source), (2, standby)], now=103, align_switch=True)
            self.assertIs(mux.source_stream, source)  # No elective fast-forward.
            self.adaptive_window(source, [(104, b"e"), (105, b"f"), (106, b"g")])
            mux.playlist("tv", [(1, source), (2, standby)], now=104, align_switch=True)
            self.assertIs(mux.source_stream, standby)
            self.assertEqual(standby.gateway.last_published_seq, 206)
            self.assertEqual([x.content for x in mux.history if x.number >= before], [bytes([8])])
            mux.playlist("tv", [(1, source), (2, standby)], now=105, align_switch=True)
            self.assertEqual(mux.next_sequence, before + 1)
        with patch("iptv_gateway.time.monotonic", return_value=106):
            mux.playlist("tv", [(1, source), (2, standby)], now=110, align_switch=True)
            resumed = [x for x in mux.history if x.number >= before]
            self.assertEqual([x.content for x in resumed], [bytes([8]), bytes([9])])
            self.assertEqual([x.discontinuity for x in resumed], [True, False])

    def test_adaptive_epoch_reset_uses_cached_standby_before_draining(self):
        mux = FailoverMux()
        home = self.real_adaptive_gateway([(i, str(i).encode()) for i in range(12)], 18)
        standby = self.real_adaptive_gateway([(i, b"8" if i == 214 else f"backup-{i}".encode())
                                              for i in range(200, 220)], 90)
        with patch("iptv_gateway.time.monotonic", return_value=100):
            mux.playlist("tv", [(1, home)], now=100, align_switch=True)
            self.assertEqual(mux.history[-1].content, b"8")
            before = mux.next_sequence
            home.gateway._reset_cache_epoch()
            self.assertTrue(home.gateway.previous_epoch_segments(0, 8))
            self.assertEqual(standby.gateway.published(False)[-1][0], 204)
        with patch("iptv_gateway.time.monotonic", return_value=107):
            mux.playlist("tv", [(1, home), (2, standby)], now=107, align_switch=True)
        self.assertIs(mux.source_stream, standby)
        self.assertEqual([x.content for x in mux.history if x.number >= before], [b"backup-215"])
        self.assertTrue(mux.history[-1].discontinuity)

    def test_adaptive_stable_selected_new_epoch_uses_cached_next(self):
        mux = FailoverMux()
        home = self.real_adaptive_gateway([(i, str(i).encode()) for i in range(12)], 18)
        with patch("iptv_gateway.time.monotonic", return_value=100):
            mux.playlist("tv", [(1, home)], now=100, align_switch=True)
            before = mux.next_sequence
            self.assertEqual(mux.history[-1].content, b"8")
            g = home.gateway
            g._reset_cache_epoch()
            g.delay = 90
            for i in range(200, 220):
                g.cache[i] = (6., b"8" if i == 214 else f"restart-{i}".encode())
            g.latest = 219
            self.assertEqual(g.published(False)[-1][0], 204)
            mux.playlist("tv", [(1, home)], now=101, align_switch=True)
        self.assertIs(mux.source_stream, home)
        self.assertEqual([x.content for x in mux.history if x.number >= before], [b"restart-215"])
        self.assertEqual(g.last_published_seq, 215)
        self.assertTrue(mux.history[-1].discontinuity)

    def test_adaptive_cached_handoff_rechecks_health_after_concurrent_epoch_reset(self):
        for reset_selected in (True, False):
            with self.subTest(reset_selected=reset_selected):
                mux = FailoverMux()
                home = self.real_adaptive_gateway([(i, str(i).encode()) for i in range(12)], 18)
                rows = [(i, b"8" if i == 214 else f"reserve-{i}".encode())
                        for i in range(200, 220)]
                backup = self.real_adaptive_gateway(rows, 90)
                other = home if reset_selected else self.real_adaptive_gateway(rows, 90)
                if not reset_selected:
                    self.quality(other, ratios=(0.2, 0.2, 0.2))
                with patch("iptv_gateway.time.monotonic", return_value=100):
                    mux.playlist("tv", [(1, home)], now=100, align_switch=True)
                    before = mux.next_sequence
                if reset_selected:
                    candidates = [(1, home), (2, backup)]
                else:
                    # The selected worker is gone. The faster reserve resets
                    # between ranking and reading its candidate segment.
                    candidates = [(2, other), (3, backup)]
                health = mux._health

                def snapshot_then_reset(stream):
                    snapshot = health(stream)
                    if stream is other and stream.gateway.cache_epoch == 0:
                        g = stream.gateway
                        with g.lock:
                            g._reset_cache_epoch()
                            g.delay = 90
                            g.cache.update({214: (6., b"8"), 215: (6., b"warming")})
                            g.latest = 215
                            del g.status  # Real Gateway reports the new epoch is warming.
                        self.assertTrue(snapshot["stable"])
                    return snapshot

                with patch.object(mux, "_health", side_effect=snapshot_then_reset):
                    with patch("iptv_gateway.time.monotonic", return_value=107):
                        mux.playlist("tv", candidates, now=107, align_switch=True)
                self.assertIs(mux.source_stream, backup)
                self.assertEqual([x.content for x in mux.history if x.number >= before],
                                 [b"reserve-215"])
                self.assertIsNone(other.gateway.last_published_seq)

    def test_adaptive_handoff_rejects_repeated_cached_next(self):
        mux = FailoverMux()
        source = FakeStream("home")
        self.adaptive_window(source, [(100, bytes([6])), (101, b"b"), (102, bytes([7]))])
        standby = self.real_adaptive_gateway([(seq, bytes([6]) if seq == 206 else bytes([seq - 198]))
                                              for seq in range(198, 218)], 90)
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        before = mux.next_sequence
        self.adaptive_window(source, [(104, b"e"), (105, b"f"), (106, b"g")])
        mux.playlist("tv", [(1, source), (2, standby)], now=104, align_switch=True)
        self.assertIs(mux.source_stream, source)
        self.assertEqual(mux.next_sequence, before)
        self.assertIsNone(standby.gateway.last_published_seq)

    def test_adaptive_detects_gap_hidden_by_short_post_gap_run(self):
        mux = FailoverMux()
        source = self.real_adaptive_gateway([(100, b"a"), (101, b"b"), (102, b"c")], 0)
        standby = FakeStream("standby")
        self.adaptive_window(standby, [(200, b"c"), (201, b"d"), (202, b"e")])
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        before = mux.next_sequence
        source.gateway.cache.update({104: (6., b"e"), 105: (6., b"f")})
        source.gateway.latest = 105
        self.assertEqual(source.gateway.published(False)[-1][0], 102)
        mux.playlist("tv", [(1, source), (2, standby)], now=104, align_switch=True)
        self.assertIs(mux.source_stream, standby)
        self.assertEqual([x.content for x in mux.history if x.number >= before], [b"d", b"e"])

    def test_adaptive_same_source_gap_waits_then_bridges_without_skipping(self):
        mux = FailoverMux()
        source = FakeStream("home")
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, b"c")])
        candidates = [(1, source)]
        mux.playlist("tv", candidates, now=100, align_switch=True)
        before = mux.next_sequence
        # Current live window starts two segments after our published cursor.
        rows = [(104, b"e"), (105, b"f"), (106, b"g")]
        self.adaptive_window(source, rows)
        mux.playlist("tv", candidates, now=130, align_switch=True)
        self.assertEqual(mux.next_sequence, before)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_SOURCE_GAP")
        self.adaptive_window(source, [(103, b"d")] + rows, visible={104, 105, 106})
        mux.playlist("tv", candidates, now=136, align_switch=True)
        self.assertEqual(mux.segment_record(before).content, b"d")
        mux.playlist("tv", candidates, now=142, align_switch=True)
        self.assertEqual([x.content for x in mux.history if x.number >= before],
                         [b"d", b"e", b"f", b"g"])
        self.assertFalse(any(x.discontinuity for x in mux.history if x.number >= before))

    def test_adaptive_gap_handoff_does_not_wait_for_stall_or_cooldown(self):
        mux = FailoverMux()
        source, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        before = mux.next_sequence
        self.adaptive_window(source, [(104, b"e"), (105, b"f"), (106, b"g")])
        self.adaptive_window(backup, [(200, b"c"), (201, b"d"), (202, b"e")])
        self.quality(backup, buffer=0)
        # Only four seconds since progress and the initial source selection.
        # A known gap may bypass the timers, but not the exact video proof.
        mux.playlist("tv", [(1, source), (2, backup)], now=104, align_switch=True)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual([x.content for x in mux.history if x.number >= before],
                         [b"d", b"e"])
        self.assertEqual(mux.switch_events[-1]["reason"], "PUBLISH_STALL")

    def test_adaptive_gap_cannot_jump_early_to_unaligned_reserve(self):
        mux = FailoverMux()
        source, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        before = mux.next_sequence
        self.adaptive_window(source, [(104, b"e"), (105, b"f"), (106, b"g")])
        self.adaptive_window(backup, [(200, b"x"), (201, b"y"), (202, b"z")])
        mux.playlist("tv", [(1, source), (2, backup)], now=104, align_switch=True)
        self.assertIs(mux.source_stream, source)
        self.assertEqual(mux.next_sequence, before)

    def test_adaptive_epoch_reset_waits_for_verified_anchor(self):
        mux = FailoverMux()
        source = FakeStream("home")
        candidates = [(1, source)]
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", candidates, now=100, align_switch=True)
        before = mux.next_sequence
        source.gateway.cache_epoch += 1
        self.adaptive_window(source, [(1, b"x"), (2, b"y"), (3, b"z")])
        mux.playlist("tv", candidates, now=130, align_switch=True)
        self.assertEqual(mux.next_sequence, before)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_CDN_BOUNDARY")
        self.adaptive_window(source, [(4, b"c"), (5, b"d"), (6, b"e"), (7, b"f")])
        mux.playlist("tv", candidates, now=136, align_switch=True)
        appended = [x for x in mux.history if x.number >= before]
        self.assertEqual([x.content for x in appended], [b"d", b"e", b"f"])
        self.assertTrue(appended[0].discontinuity)
        self.assertEqual(mux.switches, 0)

    def test_adaptive_outage_resumes_only_when_backup_has_anchor(self):
        mux = FailoverMux()
        a, b = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(a, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", [(1, a)], now=100, align_switch=True)
        before = mux.next_sequence
        self.adaptive_window(b, [(200, b"x"), (201, b"y"), (202, b"z")])
        mux.playlist("tv", [(2, b)], now=130, align_switch=True)
        self.assertEqual(mux.next_sequence, before)
        self.assertEqual(mux.switches, 0)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_CDN_BOUNDARY")
        self.adaptive_window(b, [(210, b"c"), (211, b"d"), (212, b"e"), (213, b"f")])
        mux.playlist("tv", [(2, b)], now=136, align_switch=True)
        self.assertEqual([x.content for x in mux.history if x.number >= before],
                         [b"d", b"e", b"f"])
        self.assertEqual(mux.source_slot, 2)
        self.assertEqual(mux.switches, 1)

    def test_adaptive_unique_anchor_is_not_proof_if_following_video_repeats(self):
        mux = FailoverMux()
        source, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        before = mux.next_sequence
        # The anchor is unique, but the next sequence is footage we displayed.
        self.adaptive_window(backup, [(217, b"c"), (218, b"b"), (219, b"d")])
        mux.playlist("tv", [(2, backup)], now=130, align_switch=True)
        self.assertEqual(mux.next_sequence, before)
        self.assertIs(mux.source_stream, source)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_CDN_BOUNDARY")

    def test_adaptive_checks_replay_after_first_cached_bridge(self):
        mux = FailoverMux()
        source, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(source, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        self.adaptive_window(backup, [(200, b"c"), (201, b"d"), (202, b"b"),
                                      (203, b"e"), (204, b"f"), (205, b"g")],
                             visible={203, 204, 205})
        # Identical transport bytes are still a repeat with a different EXTINF.
        backup.gateway.cache[202] = (6.2, b"b")
        mux.playlist("tv", [(2, backup)], now=130, align_switch=True)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual(mux.history[-1].content, b"d")
        before = mux.next_sequence
        mux.playlist("tv", [(2, backup)], now=136, align_switch=True)
        self.assertEqual(mux.next_sequence, before)
        self.assertEqual(mux.backup_blocker, "REPEATED_SOURCE_SEGMENT")

    def test_adaptive_low_headroom_can_join_after_loss_but_not_electively(self):
        for outage in ("missing", "stalled"):
            with self.subTest(outage=outage):
                mux = FailoverMux()
                home, backup = FakeStream("home"), FakeStream("backup")
                self.adaptive_window(home, [(100, b"a"), (101, b"b"), (102, b"c")])
                self.adaptive_window(backup, [(200, b"c"), (201, b"d"), (202, b"e")])
                self.quality(backup, buffer=0)
                mux.playlist("tv", [(1, home)], now=100, align_switch=True)
                self.quality(home, buffer=0, ratios=(1.1, 1.1, 1.1))
                mux.last_switch = 0  # Exercise elective pressure, not cooldown.
                self.assertTrue(mux.has_aligned_reserve(backup))
                mux.playlist("tv", [(1, home), (2, backup)], now=104, align_switch=True)
                self.assertIs(mux.source_stream, home)
                candidates = [(2, backup)] if outage == "missing" else [(1, home), (2, backup)]
                mux.playlist("tv", candidates, now=124, align_switch=True)
                self.assertIs(mux.source_stream, backup)
                self.assertEqual([seg.content for seg in mux.history], [b"a", b"b", b"c", b"d", b"e"])

    def test_adaptive_publishes_verified_prefix_before_later_repeat(self):
        mux = FailoverMux()
        home, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(home, [(100, b"a"), (101, b"b"), (102, b"c")])
        mux.playlist("tv", [(1, home)], now=100, align_switch=True)
        self.adaptive_window(backup, [(200, b"c"), (201, b"d"), (202, b"e"),
                                      (203, b"b"), (204, b"future")])
        mux.playlist("tv", [(2, backup)], now=130, align_switch=True)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual([seg.content for seg in mux.history], [b"a", b"b", b"c", b"d", b"e"])
        original = list(mux.history)
        mux.playlist("tv", [(2, backup)], now=136, align_switch=True)
        self.assertEqual(mux.history, original)
        self.assertEqual(mux.backup_blocker, "REPEATED_SOURCE_SEGMENT")

    def test_adaptive_rejects_replay_from_retired_segment_cache(self):
        mux = FailoverMux()
        home, backup = FakeStream("home"), FakeStream("backup")
        first = [(n, bytes([n])) for n in range(1, 4)]
        self.adaptive_window(home, first)
        mux.playlist("tv", [(1, home)], now=100, align_switch=True)
        self.adaptive_window(home, first + [(n, bytes([n])) for n in range(4, 17)])
        mux.playlist("tv", [(1, home)], now=112, align_switch=True)
        old = mux.segment_record(3)
        self.assertIn(3, mux.retired)
        self.assertNotIn(old, mux.history)
        before = mux.next_sequence
        anchor = mux.history[-1]
        self.adaptive_window(backup, [(200, anchor.content), (201, old.content), (202, b"future")])
        mux.playlist("tv", [(2, backup)], now=140, align_switch=True)
        self.assertEqual(mux.next_sequence, before)
        self.assertIs(mux.source_stream, home)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_CDN_BOUNDARY")

    def test_adaptive_plays_cached_prefix_before_later_hole(self):
        mux = FailoverMux()
        source, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(source, [(1, b"a"), (2, b"b"), (3, b"c")])
        mux.playlist("tv", [(1, source)], now=100, align_switch=True)
        self.adaptive_window(backup, [(100, b"c"), (101, b"d"), (102, b"e"),
                                      (104, b"future-a"), (105, b"future-b"), (106, b"future-c")],
                             visible={104, 105, 106})
        mux.playlist("tv", [(2, backup)], now=130, align_switch=True)
        self.assertEqual(mux.history[-1].content, b"d")
        mux.playlist("tv", [(2, backup)], now=131, align_switch=True)
        self.assertEqual(mux.history[-1].content, b"d")
        mux.playlist("tv", [(2, backup)], now=136, align_switch=True)
        self.assertEqual(mux.history[-1].content, b"e")
        mux.playlist("tv", [(2, backup)], now=142, align_switch=True)
        self.assertEqual([seg.content for seg in mux.history], [b"a", b"b", b"c", b"d", b"e"])
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_SOURCE_GAP")

    def test_adaptive_drains_previous_epoch_before_looking_for_replacement(self):
        mux = FailoverMux()
        home, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(home, [(6, b"h6"), (7, b"h7"), (8, b"h8")])
        mux.playlist("tv", [(1, home)], now=100, align_switch=True)
        home.gateway.previous_rows = {0: [(9, 6, b"h9"), (10, 6, b"h10"), (11, 6, b"h11")]}
        home.gateway.cache_epoch = 1
        self.adaptive_window(home, [(1, b"x"), (2, b"y"), (3, b"z")])
        self.adaptive_window(backup, [(50, b"h11"), (51, b"n1"), (52, b"n2")])
        candidates = [(1, home), (2, backup)]
        mux.playlist("tv", candidates, now=104, align_switch=True)
        self.assertEqual(mux.history[-1].content, b"h8")
        for now, expected in ((106, b"h9"), (112, b"h10"), (118, b"h11")):
            mux.playlist("tv", candidates, now=now, align_switch=True)
            self.assertEqual(mux.history[-1].content, expected)
            self.assertIs(mux.source_stream, home)
            self.assertEqual(home.gateway.adaptive_cursor, (0, int(expected[1:])))
            self.assertFalse(mux.history[-1].discontinuity)
        mux.playlist("tv", candidates, now=140, align_switch=True)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual(home.gateway.adaptive_cursor, (None, None))
        self.assertEqual(backup.gateway.adaptive_cursor, (0, 52))
        self.assertEqual([seg.content for seg in mux.history],
                         [b"h6", b"h7", b"h8", b"h9", b"h10", b"h11", b"n1", b"n2"])

    def test_adaptive_handoff_uses_current_anchor_before_draining_past_it(self):
        mux = FailoverMux()
        home, backup = FakeStream("home"), FakeStream("backup")
        self.adaptive_window(home, [(14, b"h14"), (15, b"h15"), (16, b"h16")])
        mux.playlist("tv", [(1, home)], now=100, align_switch=True)
        home.gateway.previous_rows = {0: [(17, 6, b"h17"), (18, 6, b"h18"), (19, 6, b"h19")]}
        home.gateway.cache_epoch = 1
        self.adaptive_window(home, [(1, b"x"), (2, b"y"), (3, b"z")])
        # Only the TV's current anchor appears in the independent CDN.
        self.adaptive_window(backup, [(50, b"h16"), (51, b"n17"), (52, b"n18")])
        self.quality(backup, buffer=0)
        mux.playlist("tv", [(1, home), (2, backup)], now=106, align_switch=True)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual([seg.content for seg in mux.history], [b"h14", b"h15", b"h16", b"n17", b"n18"])
        self.assertEqual(mux.switch_events[-1]["reason"], "SOURCE_RESTARTED")

    def test_quality_start_uses_ready_backup_without_waiting_for_home(self):
        mux = FailoverMux()
        a, b = FakeStream("home"), FakeStream("backup")
        self.quality(a, ready=False, ratios=())
        self.quality(b)
        self.assertIsNotNone(mux.playlist("tv", [(1, a), (2, b)], now=100))
        self.assertEqual(mux.source_slot, 2)
        self.quality(a, ratios=(0.1, 0.1, 0.1))
        b.gateway.segments.append((103, 6.0))
        b.gateway.payload[103] = b"next"
        mux.playlist("tv", [(1, a), (2, b)], now=106)
        self.assertEqual(mux.source_slot, 2)

    def test_quality_start_prefers_speed_with_home_tie_break(self):
        for ratio, expected in ((0.8, 2), (0.44, 1), (0.4, 1), (0.2, 1)):
            with self.subTest(ratio=ratio):
                mux = FailoverMux()
                a, b = FakeStream("home"), FakeStream("backup")
                self.quality(a, ratios=(ratio,) * 3)
                self.quality(b)
                mux.playlist("tv", [(1, a), (2, b)], now=100)
                self.assertEqual(mux.source_slot, expected)

    def test_slow_depleting_source_switches_only_to_proven_stable_backup(self):
        mux = FailoverMux()
        a, b = FakeStream("home"), FakeStream("backup")
        self.quality(a)
        self.quality(b)
        sources = [(1, a), (2, b)]
        mux.playlist("tv", sources, now=100)
        self.quality(a, ratios=(1.2, 1.3, 1.4), buffer=6)
        for now, ratios in ((120, (0.2,)), (126, (0.4, 1.5, 0.4))):
            self.quality(b, ratios=ratios)
            seq = a.gateway.segments[-1][0] + 1
            a.gateway.segments.append((seq, 6.0))
            a.gateway.payload[seq] = b"home"
            mux.playlist("tv", sources, now=now)
            self.assertEqual(mux.source_slot, 1)
        self.quality(b)
        a.gateway.segments.append((105, 6.0))
        a.gateway.payload[105] = b"home"
        mux.playlist("tv", sources, now=132)
        self.assertEqual(mux.source_slot, 2)
        self.assertEqual(mux.switch_events[-1]["reason"], "BUFFER_PRESSURE")
        self.assertEqual(mux.switches, 1)

    def test_stale_source_with_unseen_buffer_does_not_switch(self):
        mux = FailoverMux()
        a, b = FakeStream("home"), FakeStream("backup")
        sources = [(1, a), (2, b)]
        mux.playlist("tv", sources, now=100)
        a.gateway.fresh = False
        a.gateway.segments.append((103, 6.0))
        a.gateway.payload[103] = b"buffered"
        mux.playlist("tv", sources, now=120)
        self.assertEqual(mux.source_slot, 1)
        self.assertEqual(mux.history[-1].content, b"buffered")
        self.assertEqual(mux.switches, 0)
        mux.playlist("tv", sources, now=126)
        self.assertEqual(mux.source_slot, 1)
        mux.playlist("tv", sources, now=140)
        self.assertEqual(mux.source_slot, 2)

    def test_slow_source_with_enough_buffer_does_not_switch(self):
        mux = FailoverMux()
        a, b = FakeStream("home"), FakeStream("backup")
        self.quality(a)
        self.quality(b)
        sources = [(1, a), (2, b)]
        mux.playlist("tv", sources, now=100)
        self.quality(a, ratios=(1.1, 1.2, 1.3), buffer=60)
        a.gateway.segments.append((103, 6.0))
        a.gateway.payload[103] = b"home"
        mux.playlist("tv", sources, now=120)
        self.assertEqual(mux.source_slot, 1)
        self.assertEqual(mux.switches, 0)

    def test_soak_three_tvs_and_overlapping_cdn_outages(self):
        """Simulate 12 minutes of HLS polling with two overlapping CDN failures.

        Real provider traffic and TV decoders are out of scope. Validate that
        each viewer keeps a monotonic HLS timeline, no CDN gets two guests,
        and healthy backup streams stay selected after home recovery.
        """
        sources = {slot: FakeStream(f"CDN-{slot}") for slot in (1, 2, 3)}
        viewers = {home: FailoverMux(home_slot=home, channel_name=f"TV-{home}")
                   for home in (1, 2, 3)}
        last_sequence = {home: 0 for home in viewers}
        out_count = {home: 0 for home in viewers}
        settled = None
        for step in range(121):
            now = 100 + step * 6
            down = ({1} if 20 <= step < 35 else set()) | (
                {2} if 24 <= step < 39 else set())
            for slot, stream in sources.items():
                gateway = stream.gateway
                gateway.fresh = slot not in down
                if gateway.fresh and step:
                    seq = 102 + step
                    gateway.segments.append((seq, 6.0))
                    gateway.payload[seq] = f"{slot}-{seq}".encode()
                    gateway.segments = gateway.segments[-25:]

            # Mirrors the registry's serial placement decision: only guests
            # count toward MAX_GUESTS_PER_SOURCE, owners reserve their place.
            for home, mux in viewers.items():
                usage = {}
                for other_home, other in viewers.items():
                    if other_home == home:
                        continue
                    if other.source_slot not in (None, other_home):
                        usage[other.source_slot] = usage.get(other.source_slot, 0) + 1
                manifest = mux.playlist(
                    f"viewer-{home}", list(sources.items()), now=now, usage=usage)
                self.assertIsNotNone(manifest, f"viewer {home}, tick {step}")
                self.assertLessEqual(len(mux.history), 12)
                self.assertNotIn(b"https://", manifest)
                if mux.history[-1].number > last_sequence[home]:
                    last_sequence[home] = mux.history[-1].number
                    out_count[home] += 1

            selected = [mux.source_slot for mux in viewers.values()]
            self.assertLessEqual(max(selected.count(slot) for slot in sources), 2,
                                 f"Three TVs collapsed onto one CDN at tick {step}")
            for slot in sources:
                self.assertLessEqual(sum(
                    viewer.source_slot == slot and home != slot
                    for home, viewer in viewers.items()), 1)
            if step < 20:
                self.assertEqual(selected, [1, 2, 3])
            if step == 45:
                settled = selected
                self.assertNotEqual(settled, [1, 2, 3])
            if step > 45:
                self.assertEqual(selected, settled)
        self.assertTrue(all(count >= 90 for count in out_count.values()))

    def test_pilot_is_exact_and_case_insensitive(self):
        self.assertTrue(is_pilot("  VF  Теория большого взрыва  "))
        self.assertFalse(is_pilot("Теория большого взрыва"))
        self.assertFalse(is_pilot("VF Теория большого взрыва 2"))
        self.assertFalse(is_pilot("VF Кинокомедия HD"))

    def test_each_cabin_prefers_its_own_cdn_even_if_backup_has_more_buffer(self):
        for home_slot in (1, 2, 3):
            mux = FailoverMux(home_slot=home_slot)
            sources = [(slot, FakeStream("CDN-" + str(slot))) for slot in (1, 2, 3)]
            sources[(home_slot % 3)][1].gateway.status = lambda: json.dumps({
                "ready": True, "upstream_stalled": False,
                "seconds_since_segment_download": 0.1,
                "effective_buffer_delay_seconds": 90.0,
                "contiguous_tail_seconds": 180.0,
                "errors": 0, "slow_segments": 0,
            }).encode()
            mux.playlist("owner-token", sources, now=100)
            self.assertEqual(mux.source_slot, home_slot)
            self.assertEqual(mux.home_slot, home_slot)
            self.assertEqual(mux.switches, 0)

    def test_one_guest_per_source_blocks_collapsing_three_viewers(self):
        mux = FailoverMux(home_slot=1)
        home = FakeStream("owner")
        two = FakeStream("two")
        three = FakeStream("three")
        home.gateway.fresh = False
        mux.playlist("tv", [(1, home), (2, two), (3, three)],
                     now=100, usage={2: 1, 3: 0})
        self.assertEqual(mux.source_slot, 3, "The occupied CDN cannot take another guest")
        self.assertEqual(mux.segment(1), b"three-100")
        # When every backup is already carrying another guest, it is safer
        # to keep buffering than to move three users onto a single account.
        mux2 = FailoverMux(home_slot=1)
        self.assertIsNone(mux2.playlist("tv", [(1, home), (2, two), (3, three)],
                                         now=100, usage={2: 1, 3: 1}))
        self.assertIsNone(mux2.source_slot)

    def test_healthy_backup_stays_selected_until_it_stalls(self):
        mux = FailoverMux(home_slot=2)
        backup, home = FakeStream("backup"), FakeStream("home")
        sources = [(1, backup), (2, home)]
        home.gateway.fresh = False
        mux.playlist("tv", sources, now=100)
        self.assertEqual(mux.source_slot, 1)
        home.gateway.fresh = True
        for step in range(1, 10):
            seq = 102 + step
            backup.gateway.segments.append((seq, 6.0))
            backup.gateway.payload[seq] = b"backup"
            if step > 5:
                home.gateway.segments.append((seq, 6.0))
                home.gateway.payload[seq] = b"home"
            mux.playlist("tv", sources, now=100 + 6 * step)
            self.assertEqual(mux.source_slot, 1)
        self.assertEqual(mux.switches, 0)
        self.assertEqual(mux.history[-1].content, b"backup")

        # A fresh backup download can mask a stalled TV-facing playlist.
        home.gateway.segments.append((112, 6.0))
        home.gateway.payload[112] = b"home"
        mux.playlist("tv", sources, now=172)
        self.assertEqual(mux.source_slot, 2)
        self.assertEqual(mux.switches, 1)
        self.assertEqual(mux.switch_events[-1]["reason"], "PUBLISH_STALL")
        self.assertEqual(mux.history[-1].content, b"home")

    def test_good_owner_is_sticky_not_switched_for_faster_backup(self):
        mux = FailoverMux(home_slot=2)
        sources = [(slot, FakeStream("CDN-" + str(slot))) for slot in (1, 2, 3)]
        mux.playlist("tv", sources, now=100)
        self.assertEqual(mux.source_slot, 2)
        sources[1][1].gateway.fresh = True
        sources[0][1].gateway.segments.append((103, 6.0))
        sources[0][1].gateway.payload[103] = b"fast-new-103"
        sources[1][1].gateway.segments.append((103, 6.0))
        sources[1][1].gateway.payload[103] = b"own-new-103"
        mux.playlist("tv", sources, now=112)
        self.assertEqual(mux.source_slot, 2)
        self.assertEqual(mux.switches, 0)
        self.assertEqual(mux.history[-1].content, b"own-new-103")

    def test_failover_keeps_monotonic_sequence_and_discontinuity(self):
        mux = FailoverMux()
        original = FakeStream("CDN-1")
        backup = FakeStream("CDN-2")
        third = FakeStream("CDN-3")
        candidates = [(1, original), (2, backup), (3, third)]
        playlist = mux.playlist("safe-token", candidates, now=100).decode()
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:1", playlist)
        self.assertIn(f"/safe-token/segment/{mux.generation}.1.ts", playlist)
        self.assertNotIn("#EXT-X-DISCONTINUITY\n", playlist)
        self.assertEqual(mux.source_slot, 1)
        self.assertEqual(mux.segment(1), b"CDN-1-100")
        self.assertEqual(mux.segment(3), b"CDN-1-102")

        # CDN 1 stops while CDN 2 remains fresh. The TV keeps a stable URL
        # and gets an explicit decoder discontinuity, not reused source IDs.
        original.gateway.fresh = False
        swapped = mux.playlist("safe-token", candidates, now=120).decode()
        self.assertEqual(mux.source_slot, 2)
        self.assertEqual(mux.switches, 1)
        self.assertIn("#EXT-X-DISCONTINUITY\n", swapped)
        self.assertIn(f"/safe-token/segment/{mux.generation}.4.ts", swapped)
        self.assertEqual(mux.segment(1), b"CDN-1-100")
        self.assertEqual(mux.segment(4), b"CDN-2-100")
        self.assertEqual(mux.segment_record(1).source_slot, 1)
        self.assertEqual(mux.segment_record(4).source_slot, 2)
        self.assertEqual(mux.segment(6), b"CDN-2-102")

        # A fresh primary should not trigger instant source ping-pong.
        original.gateway.fresh = True
        self.assertEqual(mux.source_slot, 2)
        mux.playlist("safe-token", candidates, now=135)
        self.assertEqual(mux.source_slot, 2)  # Still within switch cooldown.
        self.assertNotIn("provider", json.dumps(mux.status()))

    def test_rollover_preserves_discontinuity_sequence_after_expiring_old_segments(self):
        mux = FailoverMux()
        a = FakeStream("A")
        b = FakeStream("B")
        candidates = [(1, a), (2, b)]
        mux.playlist("private", candidates, now=100)
        a.gateway.fresh = False
        mux.playlist("private", candidates, now=120)
        # Publish enough new B content to evict the boundary segment.
        for last in range(103, 119):
            b.gateway.segments = [(last, 6.0)]
            b.gateway.payload[last] = f"B-{last}".encode()
            text = mux.playlist("private", candidates, now=126 + 6 * (last - 103)).decode()
        self.assertEqual(mux.discontinuity_sequence, 1)
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:1", text)
        self.assertNotIn("#EXT-X-DISCONTINUITY\n", text)
        # Removal from the advertised window does not invalidate issued URLs.
        self.assertEqual(mux.segment(1), b"A-100")
        self.assertLessEqual(len(mux.history), 12)

    def test_switch_retains_segments_under_window_byte_pressure(self):
        mux = FailoverMux()
        a, b = FakeStream("A"), FakeStream("B")
        sources = [(1, a), (2, b)]
        # Reproduce eviction immediately after a source switch without
        # allocating tens of megabytes in the unit test.
        with patch("iptv_cdn_failover.MAX_VIRTUAL_BYTES", 18):
            mux.playlist("tv", sources, now=100)
            old = {entry.number: entry.content for entry in mux.history}
            a.gateway.fresh = False
            manifest = mux.playlist("tv", sources, now=125)
            self.assertEqual(mux.source_slot, 2)
            self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:4", manifest)
            for number, content in old.items():
                self.assertEqual(mux.segment(number), content)
            self.assertGreater(mux.retired_bytes, 0)
            # Continue polling, then expire old retired bytes independently.
            for now in range(135, 266, 10):
                seq = 103 + (now - 135) // 10
                b.gateway.segments.append((seq, 6.0))
                b.gateway.payload[seq] = f"B-{seq}".encode()
                mux.playlist("tv", sources, now=now)
            self.assertIsNone(mux.segment(1))

    def test_retired_cache_has_independent_byte_limit(self):
        mux = FailoverMux()
        a, b = FakeStream("A"), FakeStream("B")
        sources = [(1, a), (2, b)]
        with patch("iptv_cdn_failover.MAX_VIRTUAL_BYTES", 18), \
             patch("iptv_cdn_failover.MAX_RETIRED_BYTES", 10):
            mux.playlist("tv", sources, now=100)
            a.gateway.fresh = False
            mux.playlist("tv", sources, now=125)
            self.assertLessEqual(mux.retired_bytes, 10)
            self.assertEqual(mux.segment(3), b"A-102")
            self.assertIsNone(mux.segment(1))
            self.assertEqual(mux.segment(4), b"B-100")
            mux.restart_session(130)
            self.assertEqual(mux.retired_bytes, 0)
            self.assertIsNone(mux.segment(3))

    def test_long_segments_and_low_reserve_buffer_do_not_trigger_bounce(self):
        mux = FailoverMux()
        a, b = FakeStream("A"), FakeStream("B")
        sources = [(1, a), (2, b)]
        self.quality(a)
        self.quality(b)
        mux.playlist("tv", sources, now=100)
        self.quality(a, ratios=(1.3, 1.4, 1.5), buffer=6)
        self.quality(b, ratios=(0.3, 0.4, 0.5), buffer=6)
        mux.playlist("tv", sources, now=125)
        self.assertEqual(mux.source_slot, 1)
        self.quality(b, ratios=(0.3, 0.4, 0.5), buffer=24)
        mux.playlist("tv", sources, now=130)
        self.assertEqual(mux.source_slot, 2)

    def test_ready_downloader_but_frozen_tv_playlist_uses_healthy_backup(self):
        """CDN still fetches new fragments while published TV HLS is stuck."""
        mux = FailoverMux()
        primary = FakeStream("primary")
        backup = FakeStream("backup")
        mux.playlist("tv-token", [(1, primary), (2, backup)], now=100)
        self.assertEqual(mux.source_slot, 1)
        # The provider download remains fresh but gateway.published()
        # keeps offering segment 102, even after upstream reached 122.
        primary.gateway.payload[122] = b"downloaded-not-published"
        primary.gateway.fresh = True
        primary.gateway.segments = [(100, 6.0), (101, 6.0), (102, 6.0)]
        mux.playlist("tv-token", [(1, primary), (2, backup)], now=110)
        self.assertEqual(mux.source_slot, 1)
        new_manifest = mux.playlist("tv-token", [(1, primary), (2, backup)], now=120)
        self.assertEqual(mux.source_slot, 2)
        self.assertEqual(mux.last_progress, 120)
        self.assertIn(b"#EXT-X-DISCONTINUITY", new_manifest)
        self.assertEqual(mux.segment(4), b"backup-100")
        self.assertEqual(mux.switches, 1)

    def test_new_viewer_after_idle_never_gets_last_sessions_video(self):
        mux = FailoverMux()
        old = FakeStream("previous")
        first = mux.playlist("tv-token", [(1, old)], now=100)
        self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:1", first)
        old_last = mux.next_sequence
        expired = FakeStream("new")
        expired.gateway.fresh = False
        # Both upstreams expired while no TV was polling the channel.
        self.assertIsNone(mux.playlist("tv-token", [(1, expired)], now=160))
        self.assertIsNone(mux.segment(1))
        self.assertEqual(mux.next_sequence, old_last)
        self.assertIsNone(mux.source_slot)
        # Fresh video after warmup has the same TV token but never rewinds IDs.
        expired.gateway.fresh = True
        expired.gateway.segments = [(200, 6.0), (201, 6.0), (202, 6.0)]
        expired.gateway.payload = {seq: b"new-video" for seq, _ in expired.gateway.segments}
        new = mux.playlist("tv-token", [(1, expired)], now=165)
        self.assertIn(f"#EXT-X-MEDIA-SEQUENCE:{old_last}".encode(), new)
        self.assertEqual(mux.segment(old_last), b"new-video")
        self.assertNotIn(b"previous", new)

    def test_idle_resume_with_same_worker_requires_a_new_source_segment(self):
        mux = FailoverMux()
        gateway = FakeStream("old")
        mux.playlist("tv", [(1, gateway)], now=100)
        self.assertEqual(mux.segment(1), b"old-100")
        # Same worker remains nominally READY but still advertises 100..102.
        self.assertIsNone(mux.playlist("tv", [(1, gateway)], now=160))
        self.assertIsNone(mux.segment(1))
        self.assertEqual(mux.next_sequence, 4)
        gateway.gateway.segments.append((103, 6.0))
        gateway.gateway.payload[103] = b"fresh-103"
        manifest = mux.playlist("tv", [(1, gateway)], now=165)
        self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:4", manifest)
        self.assertEqual(mux.segment(4), b"fresh-103")
        self.assertNotIn(b"old-100", [value.content for value in mux.history])

    def test_two_stalled_workers_cannot_republish_old_windows(self):
        mux = FailoverMux()
        a, b, c = [FakeStream(label) for label in ("A", "B", "C")]
        sources = [(1, a), (2, b), (3, c)]
        mux.playlist("tv", sources, now=100)
        mux.playlist("tv", sources, now=120)
        self.assertEqual(mux.source_slot, 2)
        c.gateway.segments.append((103, 6.0))
        c.gateway.payload[103] = b"C-103"
        mux.playlist("tv", sources, now=140)
        self.assertEqual(mux.source_slot, 3)
        self.assertEqual(mux.history[-1].content, b"C-103")
        # A recovered backup may return, but only its unseen video is added.
        a.gateway.segments.append((103, 6.0))
        a.gateway.payload[103] = b"A-103"
        mux.playlist("tv", sources, now=160)
        self.assertEqual(mux.source_slot, 1)
        self.assertEqual(mux.next_sequence, 11)
        self.assertEqual(mux.segment(10), b"A-103")
        self.assertTrue(mux.history[-1].discontinuity)

    def test_cdn_monitor_shows_switch_reason_liveness_and_no_secrets(self):
        mux = FailoverMux()
        first = FakeStream("primary")
        backup = FakeStream("backup")
        manifest = mux.playlist("SECRET_TV_TOKEN", [(1, first), (2, backup)], now=100)
        self.assertIsNotNone(manifest)
        first.gateway.fresh = False
        mux.playlist("SECRET_TV_TOKEN", [(1, first), (2, backup)], now=120)
        data = mux.status()
        self.assertEqual(data["selected_cabinet"], 2)
        self.assertEqual(data["switches"], 1)
        self.assertEqual(data["virtual_segment_sequence"], 6)
        self.assertEqual(data["cached_video_seconds"], 36.0)
        self.assertEqual(data["switch_history"][0]["reason"], "SOURCE_UNAVAILABLE")
        self.assertEqual(data["switch_history"][0]["from_cabinet"], 1)
        self.assertEqual(data["switch_history"][0]["to_cabinet"], 2)
        self.assertEqual(data["switch_history"][1]["reason"], "START")
        self.assertIn("published_age_seconds", data["sources"][0])
        self.assertIn("downloaded_sequence", data["sources"][0])
        self.assertNotIn("SECRET_TV_TOKEN", json.dumps(data))
        self.assertNotIn("provider", json.dumps(data))

    def test_cdn_monitor_event_log_is_bounded(self):
        mux = FailoverMux()
        a, b = FakeStream("A"), FakeStream("B")
        sources = [(1, a), (2, b)]
        mux.playlist("tv", sources, now=100)
        for n in range(25):
            current = a if n % 2 else b
            current.gateway.segments.append((103+n, 6.0))
            current.gateway.payload[103+n] = b"fresh-video"
            # The current source is frozen but an alternate keeps advancing.
            mux.last_progress -= 30
            mux.last_switch -= 30
            mux.playlist("tv", sources, now=120+n*20)
        status = mux.status()
        self.assertLessEqual(len(status["switch_history"]), 20)
        self.assertEqual(len(status["switch_history"]), 20)

    def test_buffer_keeps_advancing_during_outage_without_backup(self):
        mux = FailoverMux()
        stream = FakeStream("primary")
        gw = stream.gateway = Gateway("https://example.test/live", delay=90)
        for sequence in range(100, 118):
            gw.cache[sequence] = (6.0, str(sequence).encode())
        gw.latest = 117
        gw.last_progress = gw.last_segment_download = 100.0
        with patch("time.time") as wall, patch("time.monotonic") as clock:
            for now in range(100, 191, 6):
                wall.return_value = clock.return_value = now
                mux.playlist("tv", [(1, stream)], now=now)
        self.assertFalse(mux.source_health[1]["fresh"])
        self.assertEqual(mux.segment(18), b"117")

    def test_idle_resume_tries_backup_in_same_poll_when_primary_repeats(self):
        mux = FailoverMux()
        a, b = FakeStream("A"), FakeStream("B")
        mux.playlist("tv", [(1, a)], now=100)
        manifest = mux.playlist("tv", [(1, a), (2, b)], now=160)
        self.assertIsNotNone(manifest)
        self.assertEqual(mux.source_slot, 2)
        self.assertIsNone(mux.segment(1))
        self.assertEqual(mux.segment(4), b"B-100")

    def test_new_worker_in_stalled_slot_can_publish_overlapping_sequence(self):
        mux = FailoverMux()
        a, replacement = FakeStream("A"), FakeStream("replacement")
        mux.playlist("tv", [(1, a)], now=100)
        mux.playlist("tv", [(1, a)], now=120)
        mux.playlist("tv", [(1, replacement)], now=121)
        self.assertEqual(mux.segment(4), b"replacement-100")
        self.assertTrue(mux.history[3].discontinuity)

    def test_source_rotation_with_same_worker_and_sequence_starts_new_epoch(self):
        mux = FailoverMux()
        first, second = "https://a.example/live", "https://b.example/live"
        stream = FakeStream("primary")
        gateway = stream.gateway = Gateway(first, delay=0, source_refresher=lambda: second)
        manifest = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:100\n" + "".join(
            f"#EXTINF:6,\n{i}.ts\n" for i in range(100, 103))
        for now, url, video in [(100, first, b"A"), (106, second, b"B")]:
            if url == second:
                self.assertTrue(gateway.refresh_source())
            with patch("iptv_gateway.media_manifest", return_value=(manifest, url)), \
                 patch("iptv_gateway.fetch_segment", return_value=video):
                gateway.cycle()
            mux.playlist("tv", [(1, stream)], now=now)
        self.assertEqual(mux.segment(3), b"A")
        self.assertEqual(mux.segment(4), b"B")
        self.assertTrue(mux.history[3].discontinuity)
        self.assertEqual(mux.switches, 0)

    def test_no_switch_when_backup_is_stale(self):
        mux = FailoverMux()
        a = FakeStream("A")
        b = FakeStream("B")
        mux.playlist("private", [(1, a), (2, b)], now=100)
        a.gateway.fresh = False
        b.gateway.fresh = False
        playlist = mux.playlist("private", [(1, a), (2, b)], now=140)
        self.assertEqual(mux.source_slot, 1)
        self.assertEqual(mux.switches, 0)
        self.assertIsNotNone(playlist)

    def test_backup_never_advances_gateway_playback_until_selected(self):
        mux = FailoverMux()
        a = FakeStream("A")
        b = FakeStream("B")
        calls = []
        def record_publish():
            calls.append("backup")
            return list(b.gateway.segments)
        b.gateway.published = record_publish
        mux.playlist("private", [(1, a), (2, b)], now=100)
        self.assertEqual(calls, [])
        a.gateway.fresh = False
        mux.playlist("private", [(1, a), (2, b)], now=120)
        self.assertEqual(calls, ["backup"])

    def test_late_source_join_keeps_virtual_segment_ids(self):
        mux = FailoverMux()
        a = FakeStream("A")
        b = FakeStream("B")
        mux.playlist("private", [(1, a), (2, b)], now=100)
        first_sequence = mux.next_sequence
        # A new cabinet was configured after the channel started.
        c = FakeStream("C")
        mux.playlist("private", [(1, a), (2, b), (3, c)], now=110)
        self.assertEqual(mux.next_sequence, first_sequence)


if __name__ == "__main__":
    unittest.main()
