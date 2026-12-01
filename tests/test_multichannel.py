"""Offline tests for the on-demand family TV catalog prototype."""
import gc
import http.client
import json
import threading
import time
import unittest
import urllib.error
import urllib.request
import weakref
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import iptv_multi as multi



class UpstreamSlotsTests(unittest.TestCase):
    def test_segment_slow_excludes_slot_wait_but_counts_transfer(self):
        clock = [0.0]
        slots = Mock()
        def acquire(**kwargs):
            clock[0] += 5
            return True

        slots.acquire.side_effect = acquire
        gateway = multi.Gateway("https://example.test/live", upstream_slots=slots)
        manifest = "#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\na.ts\n#EXTINF:1,\nb.ts"
        def segment(url, *args):
            clock[0] += 2 if url.endswith("/b.ts") else 0.1
            return b"video"

        with patch("iptv_gateway.time.monotonic", side_effect=lambda: clock[0]), \
             patch("iptv_gateway.media_manifest", return_value=(manifest, gateway._url)), \
             patch("iptv_gateway.fetch_segment", side_effect=segment):
            gateway.cycle()
        self.assertEqual(gateway.slow_segments, 1)

    def test_resize_drains_existing_permits_before_admitting_new_workers(self):
        from iptv_multi import UpstreamSlots
        slots = UpstreamSlots(2)
        self.assertTrue(slots.acquire(timeout=0))
        self.assertTrue(slots.acquire(timeout=0))
        slots.resize(1)
        self.assertFalse(slots.acquire(timeout=0))
        slots.release()
        self.assertFalse(slots.acquire(timeout=0))
        slots.release()
        self.assertTrue(slots.acquire(timeout=0))
        self.assertFalse(slots.acquire(timeout=0))
        slots.resize(2)
        self.assertTrue(slots.acquire(timeout=0))
        slots.release()
        slots.release()


class MultiChannelTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.path = Path(self.temp.name) / "private.m3u"
        self.entries = [
            ("Channel Alpha", "Tests", "http://upstream.test/PRIVATE_TOKEN/alpha"),
            ("Channel Beta", "Tests", "http://upstream.test/PRIVATE_TOKEN/beta"),
        ]
        self.channels = multi.channels_from_entries(self.entries)
        # Workers should never touch actual network resources in a unit test.
        self.worker_patch = patch.object(multi.Gateway, "run",
                                         lambda gw: gw.stop.wait(10))
        self.worker_patch.start()
        self.manager = multi.MultiGateway(self.channels, self.path, delay=30,
                                          max_streams=2, cache_mib=64,
                                          idle_seconds=20, startup_wait=0)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                    multi.make_multi_handler(self.manager, "test-token-1234567890"))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/test-token-1234567890"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.manager.close()
        self.worker_patch.stop()
        self.temp.cleanup()

    def request(self, path):
        with urllib.request.urlopen(self.url + path, timeout=3) as resp:
            return resp.status, resp.read()

    def test_catalog_contains_multiple_channels_without_origin_url(self):
        status, body = self.request("/channels.m3u")
        self.assertEqual(status, 200)
        text = body.decode()
        self.assertEqual(text.count("#EXTINF:"), 2)
        for item in self.channels:
            self.assertIn(item.name, text)
            self.assertIn(f"/channel/{item.id}/index.m3u8", text)
        self.assertNotIn("PRIVATE_TOKEN", text)
        self.assertNotIn("upstream.test", text)
        self.assertEqual(len(self.manager.active), 0,
                         "Browsing the catalog must not start every upstream.")

    def test_channel_ids_stay_same_when_private_m3u_urls_rotate(self):
        rotated = [(name, group, url + "/rotated") for name, group, url in self.entries]
        self.assertEqual([c.id for c in self.channels],
                         [c.id for c in multi.channels_from_entries(rotated)])
        with_duplicates = multi.channels_from_entries(
            self.entries + [self.entries[0]])
        self.assertNotEqual(with_duplicates[0].id, with_duplicates[-1].id)

    def test_on_demand_channel_is_warmed_only_when_requested(self):
        first = self.channels[0]
        with self.assertRaises(urllib.error.HTTPError) as warming:
            self.request(f"/channel/{first.id}/index.m3u8")
        self.assertEqual(warming.exception.code, 503)
        self.assertEqual(len(self.manager.active), 1)
        self.assertIn(first.id, self.manager.active)
        self.assertNotIn(self.channels[1].id, self.manager.active)
        gw = self.manager.active[first.id].gateway
        with gw.lock:
            for seq in range(10, 24):
                gw.cache[seq] = (10.0, b"0123456789")
                gw.total_bytes += 10
            gw.latest = 23
        status, body = self.request(f"/channel/{first.id}/index.m3u8")
        self.assertEqual(status, 200)
        data = body.decode()
        self.assertIn(f"/test-token-1234567890/channel/{first.id}/segment/", data)
        self.assertNotIn("/test-token-1234567890/segment/", data)
        self.assertNotIn("PRIVATE_TOKEN", data)
        published_seq = gw.last_published_seq
        status, video = self.request(f"/channel/{first.id}/segment/{published_seq}.ts")
        self.assertEqual((status, video), (200, b"0123456789"))
        with urllib.request.urlopen(urllib.request.Request(
                self.url + f"/channel/{first.id}/segment/{published_seq}.ts",
                headers={"Range": "bytes=2-5"})) as response:
            self.assertEqual((response.status, response.read()), (206, b"2345"))
        metrics = json.loads(self.request("/status")[1])
        self.assertEqual(metrics["active_streams"], 1)
        stream = metrics["streams"][0]
        self.assertEqual(stream["client_manifest_200"], 1)
        self.assertEqual(stream["client_segment_200"], 1)
        self.assertEqual(stream.get("client_segment_206"), 1)

    def test_existing_single_channel_tv_urls_still_play_after_upgrade(self):
        # This simulates the TV app caching its old /TOKEN/index.m3u8 URL
        # instead of fetching the new multi-channel catalog on restart.
        first = self.channels[0]
        self.manager.legacy_channel_id = first.id
        stream = self.manager.start(first.id, pinned=True)
        gw = stream.gateway
        with gw.lock:
            for seq in range(10, 24):
                gw.cache[seq] = (10.0, b"0123456789")
                gw.total_bytes += 10
            gw.latest = 23
        code, manifest = self.request("/index.m3u8")
        self.assertEqual(code, 200)
        self.assertIn(f"/channel/{first.id}/segment/", manifest.decode())
        seq = gw.last_published_seq
        code, content = self.request(f"/segment/{seq}.ts")
        self.assertEqual((code, content), (200, b"0123456789"))
        # Existing Range-requesting TV players must also remain compatible.
        url = self.url + f"/segment/{seq}.ts"
        with urllib.request.urlopen(urllib.request.Request(
                url, headers={"Range": "bytes=2-5"})) as response:
            self.assertEqual((response.status, response.read()), (206, b"2345"))
        data = json.loads(self.request("/status")[1])
        self.assertEqual(data["legacy_channel"], first.name)
        self.assertEqual(data["legacy_manifest_requests"], 1)
        self.assertEqual(data["legacy_segment_requests"], 2)
        self.assertEqual(data["streams"][0]["client_manifest_200"], 1)
        self.assertEqual(data["streams"][0]["client_segment_200"], 1)
        # Catalog still contains all channels and does not leak origin URLs.
        self.request("/channels.m3u")
        self.assertEqual(json.loads(self.request("/status")[1])["catalog_requests"], 1)
        self.assertEqual(len(self.manager.active), 1)

    def test_legacy_urls_are_not_enabled_without_explicit_prewarm(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/index.m3u8")
        self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request("/segment/100.ts")
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(len(self.manager.active), 0)

    def test_cold_channel_waits_for_video_and_returns_200_on_first_request(self):
        self.manager.startup_wait = 2.0
        first = self.channels[0]
        result, error = [], []
        def open_cold_channel():
            try:
                result.append(self.request(f"/channel/{first.id}/index.m3u8"))
            except Exception as exc:
                error.append(exc)
        reader = threading.Thread(target=open_cold_channel, daemon=True)
        reader.start()
        deadline = time.monotonic() + 2
        while first.id not in self.manager.active and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn(first.id, self.manager.active)
        self.assertTrue(reader.is_alive(), "cold manifest request must still be waiting")
        # Test the source producing enough complete segments *after*
        # the TV's original GET, before the timeout expires.
        gw = self.manager.active[first.id].gateway
        with gw.lock:
            for seq in range(10, 24):
                gw.cache[seq] = (10.0, b"0123456789")
                gw.total_bytes += 10
            gw.latest = 23
        reader.join(timeout=3)
        self.assertFalse(reader.is_alive())
        self.assertFalse(error, repr(error))
        self.assertEqual(result[0][0], 200)
        self.assertIn(f"/channel/{first.id}/segment/", result[0][1].decode())
        metrics = json.loads(self.request("/status")[1])
        self.assertEqual(metrics["warmup_successes"], 1)
        self.assertEqual(metrics["warmup_timeouts"], 0)
        self.assertEqual(metrics["streams"][0]["client_manifest_503"], 0)
        self.assertEqual(metrics["streams"][0]["pending_requests"], 0)

    def test_cold_channel_timeout_exposes_manifest_503_and_warmup_count(self):
        self.manager.startup_wait = 0.1
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.request(f"/channel/{self.channels[0].id}/index.m3u8")
        self.assertEqual(ctx.exception.code, 503)
        metrics = json.loads(self.request("/status")[1])
        self.assertEqual(metrics["warmup_timeouts"], 1)
        self.assertEqual(metrics["streams"][0]["client_manifest_503"], 1)

    def test_cold_channel_opens_at_three_seconds_and_refills_during_playback(self):
        cid = self.channels[0].id
        path = f"/channel/{cid}/index.m3u8"
        with patch.object(time, "monotonic", return_value=100.0) as clock:
            gw = self.manager.start(cid).gateway
            for seq in range(100, 103):
                gw.cache[seq] = (10.0, b"video")
            gw.latest = 102
            clock.return_value = 102.99
            self.assertFalse(json.loads(gw.status())["ready"])
            clock.return_value = 103.0
            self.assertTrue(json.loads(gw.status())["ready"])
            self.assertIsNone(gw.last_published_seq)
            self.assertEqual(self.request(path)[1].count(b"#EXTINF:"), 3)
            self.assertEqual(json.loads(gw.status())["effective_buffer_delay_seconds"], 0)
            for seq in range(103, 106):
                gw.cache[seq] = (10.0, b"video")
            gw.latest = 105
            clock.return_value += 10
            self.assertEqual(self.request(path)[0], 200)
            self.assertEqual(gw.last_published_seq, 103)
            self.assertEqual(json.loads(gw.status())["effective_buffer_delay_seconds"], 20)

    def test_after_deadline_waits_only_for_a_third_consecutive_segment(self):
        cid = self.channels[0].id
        with patch.object(time, "monotonic", return_value=100.0) as clock:
            gw = self.manager.start(cid).gateway
            for seq in (100, 101, 104):
                gw.cache[seq] = (10.0, b"video")
            gw.latest = 104
            clock.return_value = 105.0
            self.assertFalse(json.loads(gw.status())["ready"])
            gw.cache[102] = (10.0, b"video")
            gw.cache.move_to_end(104)
            self.assertEqual([seq for seq, _ in gw.published()], [100, 101, 102])
            self.assertEqual(json.loads(gw.status())["effective_buffer_delay_seconds"], 0)

    def test_cold_channel_starts_with_reserve_and_keeps_playing_through_refill(self):
        # 10s is now explicit fast mode; the safe default is 30s.
        self.manager.delay = 90
        self.manager.startup_reserve = 10
        cid = self.channels[0].id
        path = f"/channel/{cid}/index.m3u8"

        with patch.object(time, "monotonic", return_value=100.0) as clock:
            # The gateway's fast-start deadline is based on its creation time.
            # Use the same controlled clock for creation and assertions.
            gw = self.manager.start(cid).gateway

            def cache(seq):
                gw.cache[seq] = (10.0, b"segment")
                gw.latest = seq

            for seq in range(100, 103):
                cache(seq)
            self.assertFalse(json.loads(gw.status())["ready"])
            cache(103)
            self.assertEqual(self.request(path)[0], 200)
            self.assertEqual(gw.last_published_seq, 102)
            # No new downloads for one segment duration.
            clock.return_value = 110.0
            self.assertEqual(self.request(path)[0], 200)
            self.assertEqual(gw.last_published_seq, 103)
            # Catch-up downloads add headroom without stopping the TV cursor.
            for seq in range(104, 110):
                cache(seq)
            for seq in range(104, 108):
                clock.return_value += 10
                cache(seq + 6)
                self.assertEqual(self.request(path)[0], 200)
                self.assertEqual(gw.last_published_seq, seq)
                self.assertEqual(json.loads(gw.status())["effective_buffer_delay_seconds"], 60)

    def test_default_reserve_reduces_freeze_risk_and_can_be_capped(self):
        self.manager.delay = 90
        self.assertEqual(self.manager.startup_reserve, 30)
        cid = self.channels[0].id
        with patch.object(time, "monotonic", return_value=100.0):
            # Keep the fast-start deadline on the same controlled clock.
            gw = self.manager.start(cid).gateway
            self.assertEqual(gw.startup_reserve, 30)
            with gw.lock:
                for seq in range(100, 105):
                    gw.cache[seq] = (10.0, b"data")
                gw.latest = 104
            self.assertFalse(json.loads(gw.status())["ready"])
            with gw.lock:
                gw.cache[105] = (10.0, b"data")
                gw.latest = 105
            status = json.loads(gw.status())
            self.assertTrue(status["ready"])
            self.assertEqual(status["startup_reserve_seconds"], 30)
            self.assertEqual(status["effective_buffer_delay_seconds"], 30)
            self.assertEqual(gw.published()[-1][0], 102)
        self.manager.delay = 15
        self.manager.startup_reserve = 30
        other = self.manager.start(self.channels[1].id).gateway
        self.assertEqual(other.startup_reserve, 15)

    def test_required_reserve_survives_deadline_and_source_rotation(self):
        self.manager.require_startup_reserve = True
        self.manager.delay = self.manager.startup_reserve = 30
        cid = self.channels[0].id
        path = f"/channel/{cid}/index.m3u8"
        with patch.object(time, "monotonic", return_value=100.0) as clock:
            gw = self.manager.start(cid).gateway
            for rotation in (False, True):
                if rotation:
                    with patch.object(gw, "source_refresher", return_value="https://new.example/live"):
                        self.assertTrue(gw.refresh_source())
                manifest = "#EXTM3U\n" + "".join(f"#EXTINF:6,\n{i}.ts\n" for i in range(3))
                with patch("iptv_gateway.media_manifest", return_value=(manifest, gw._url)), \
                     patch("iptv_gateway.fetch_segment", return_value=b"video"):
                    gw.cycle()
                clock.return_value += 10
                with self.assertRaises(urllib.error.HTTPError) as warming:
                    self.request(path)
                self.assertEqual(warming.exception.code, 503)
                for i in range(3, 8):
                    gw.cache[i] = (6, b"video")
                gw.latest = 7
                self.assertEqual(self.request(path)[0], 200)
                self.assertEqual(json.loads(gw.status())["effective_buffer_delay_seconds"], 30)

    def test_client_segment_misses_show_cache_bounds_at_request_time(self):
        cid = self.channels[0].id
        gw = self.manager.start(cid).gateway
        gw.cache[20] = (10, b"a")
        gw.cache[22] = (10, b"b")
        for seq in (19, 21, 23):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.request(f"/channel/{cid}/segment/{seq}.ts")
            self.assertEqual(caught.exception.code, 404)
        gw.cache[23] = (10, b"c")
        stream = json.loads(self.request("/status")[1])["streams"][0]
        misses = stream.get("recent_client_segment_404", [])
        self.assertEqual([(m["sequence"], m["cache_first"], m["cache_last"]) for m in misses],
                         [(19, 20, 22), (21, 20, 22), (23, 20, 22)])
        self.assertTrue(all(m["utc_unix"] > 0 for m in misses))

    def test_switch_reuses_only_inactive_stream_slot(self):
        first, second = self.channels
        self.manager.idle_seconds = 90
        self.assertIsNotNone(self.manager.start(first.id))
        self.assertIsNotNone(self.manager.start(second.id))
        third = multi.channels_from_entries([("Third", "", "https://example.test/3")])[0]
        self.manager.channels[third.id] = third
        self.assertIsNone(self.manager.start(third.id))
        self.assertEqual(self.manager.stream_limit_denials, 1)
        first_stream = self.manager.active[first.id]
        first_stream.accessed -= 25
        # Do not reclaim a stream while its first manifest GET is waiting.
        first_stream.pending_requests = 1
        self.assertIsNone(self.manager.start(third.id))
        first_stream.pending_requests = 0
        self.assertIsNotNone(self.manager.start(third.id))
        self.assertNotIn(first.id, self.manager.active)
        self.assertIn(second.id, self.manager.active)
        self.assertEqual(self.manager.recycled_idle_streams, 1)
        self.assertEqual(self.manager.stream_limit_denials, 2)

    def test_active_and_prewarmed_streams_are_not_evicted_on_switch(self):
        first, second = self.channels
        self.manager.idle_seconds = 90
        self.assertIsNotNone(self.manager.start(first.id, pinned=True))
        self.assertIsNotNone(self.manager.start(second.id))
        third = multi.channels_from_entries([("Third", "", "https://example.test/3")])[0]
        self.manager.channels[third.id] = third
        self.manager.active[first.id].accessed -= 50
        self.assertIsNone(self.manager.start(third.id))
        self.manager.active[second.id].accessed -= 25
        self.assertIsNotNone(self.manager.start(third.id))
        self.assertIn(first.id, self.manager.active)
        self.assertNotIn(second.id, self.manager.active)

    def test_bad_channel_or_token_is_not_a_public_proxy(self):
        for path in ("/channel/invalid/index.m3u8",
                     f"/channel/{self.channels[0].id}/anything"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self.request(path)
            self.assertEqual(ctx.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(self.url.replace("test-token-1234567890",
                                                    "wrong-token-1234567890") + "/status")
        self.assertEqual(ctx.exception.code, 404)
        self.assertEqual(len(self.manager.active), 0)

    def test_limit_and_idle_cleanup(self):
        first, second = self.channels
        self.assertIsNotNone(self.manager.start(first.id))
        self.assertIsNotNone(self.manager.start(second.id))
        self.assertEqual(len(self.manager.active), 2)
        # The cap is strict. Never open excess provider streams accidentally.
        another = multi.channels_from_entries([("Third", "", "https://example.test/3")])[0]
        self.manager.channels[another.id] = another
        self.assertIsNone(self.manager.start(another.id))
        self.manager.active[first.id].accessed -= 30
        self.manager.sweep()
        self.assertEqual(len(self.manager.active), 1)
        self.assertIsNotNone(self.manager.start(another.id))

    def test_idle_stream_with_telemetry_is_released_without_cyclic_gc(self):
        telemetry = self.manager.telemetry = Mock()
        channel = self.channels[0]
        gc_was_enabled = gc.isenabled()
        gc.disable()
        try:
            stream = self.manager.start(channel.id)
            gateway = weakref.ref(stream.gateway)
            with stream.gateway.lock:
                segment = b"video" * 1000
                stream.gateway.cache[1] = (6.0, segment)
                stream.gateway.total_bytes = len(segment)
            diagnostics = stream.gateway.source_diagnostics()
            stream.gateway._notify_event("segment_slow", "SEGMENT_DOWNLOAD_SLOW", 8.0)
            telemetry.incident.assert_called_once_with(
                channel.id, "segment_slow", "SEGMENT_DOWNLOAD_SLOW", 8.0,
                diagnostics=diagnostics)

            stream.accessed -= 30
            self.manager.sweep()
            self.assertNotIn(channel.id, self.manager.active)
            stream.worker.join(timeout=2)
            self.assertFalse(stream.worker.is_alive())
            del stream
            self.assertIsNone(gateway())
        finally:
            if gc_was_enabled:
                gc.enable()

    def test_real_viewer_preempts_standby_without_allowing_standby_to_evict_viewer(self):
        first, second = self.channels
        self.manager.max_streams = 1
        standby = self.manager.start(first.id, standby=True)
        self.assertTrue(standby.standby)
        # A background probe may not displace a real viewer.
        real = self.manager.start(second.id, standby=False)
        self.assertIsNotNone(real)
        self.assertFalse(real.standby)
        self.assertTrue(standby.gateway.stop.is_set())
        self.assertNotIn(first.id, self.manager.active)
        self.assertIsNone(self.manager.start(first.id, standby=True))
        self.manager.idle_seconds = 90
        real.accessed -= 25  # Past grace period but still within real-viewer TTL.
        self.assertIsNone(self.manager.start(first.id, standby=True))
        # A direct request for the same channel promotes a standby to viewer.
        real.gateway.stop.set()
        self.manager.active.clear()
        standby = self.manager.start(first.id, standby=True)
        promoted = self.manager.start(first.id, standby=False)
        self.assertIs(promoted, standby)
        self.assertFalse(promoted.standby)
        self.assertIsNone(self.manager.start(second.id, standby=True))

    def test_standby_poll_never_renews_viewers_idle_timeout(self):
        first, second = self.channels
        self.manager.max_streams = 1
        self.manager.idle_seconds = 90
        viewer = self.manager.start(first.id)
        viewer.accessed = time.monotonic() - 25
        original_access = viewer.accessed
        for _ in range(5):
            self.assertIs(self.manager.start(first.id, standby=True), viewer)
        self.assertEqual(viewer.accessed, original_access)
        self.assertFalse(viewer.standby)
        # The person has left VF. Even after five background CDN polls,
        # their own cabinet must be able to tune a new channel.
        next_viewer = self.manager.start(second.id)
        self.assertIsNotNone(next_viewer)
        self.assertTrue(viewer.gateway.stop.is_set())
        self.assertIs(self.manager.active[second.id], next_viewer)

    def test_actual_segment_request_does_renew_viewer_activity(self):
        first = self.channels[0]
        viewer = self.manager.start(first.id)
        viewer.accessed = time.monotonic() - 25
        self.manager.start(first.id, standby=True)
        self.assertGreater(time.monotonic() - viewer.accessed, 20)
        self.manager.active_stream(first.id)
        self.assertLess(time.monotonic() - viewer.accessed, 2)

    def test_pinned_stream_is_not_evicted(self):
        first = self.channels[0]
        stream = self.manager.start(first.id, pinned=True)
        stream.accessed -= 1000
        self.manager.sweep()
        self.assertIn(first.id, self.manager.active)



class SubscriptionAdmissionTests(unittest.TestCase):
    def test_external_reserve_transfer_waits_for_donor_and_preserves_capacity(self):
        channels = multi.channels_from_entries([
            ("A", "", "https://example.test/a"), ("B", "", "https://example.test/b")])
        gate = multi.UpstreamSlots(1)
        donor = multi.MultiGateway(channels, Path("unused"), session_slots=gate)
        owner = multi.MultiGateway(channels, Path("unused"), session_slots=gate)
        entered, finish, successor_started = (threading.Event() for _ in range(3))
        self.addCleanup(donor.close)
        self.addCleanup(owner.close)
        self.addCleanup(finish.set)

        def run(gateway):
            if gateway._url == channels[0].url:
                entered.set()
                finish.wait(5)
            else:
                successor_started.set()
                gateway.stop.wait(5)

        with patch.object(multi.Gateway, "run", run):
            background = donor.start(channels[0].id, standby=True)
            self.assertTrue(entered.wait(2))
            with donor.lock, owner.lock:
                successor = owner.start(channels[1].id, external_reserve=(donor, background))
            self.assertIsNotNone(successor)
            self.assertTrue(background.gateway.stop.is_set())
            self.assertEqual(gate.in_use, 1)
            self.assertNotIn(channels[0].id, donor.active)
            self.assertFalse(successor_started.wait(0.2))
            self.assertFalse(gate.acquire(timeout=0))
            finish.set()
            self.assertTrue(successor_started.wait(2))
            self.assertEqual(gate.in_use, 1)

    def test_closed_worker_keeps_subscription_permit_until_read_finishes(self):
        channels = multi.channels_from_entries([
            ("A", "", "https://example.test/a"), ("B", "", "https://example.test/b")])
        gate = multi.UpstreamSlots(1)
        entered, finish = threading.Event(), threading.Event()

        def run(gateway):
            entered.set()
            finish.wait(3)

        one = multi.MultiGateway(channels, Path("unused"), session_slots=gate)
        two = multi.MultiGateway(channels, Path("unused"), session_slots=gate)
        try:
            with patch.object(multi.Gateway, "run", run):
                worker = one.start(channels[0].id)
                self.assertIsNotNone(worker)
                self.assertTrue(entered.wait(2))
                worker.close()
                self.assertIsNone(two.start(channels[1].id))
                finish.set()
                worker.worker.join(2)
                self.assertFalse(worker.worker.is_alive())
                self.assertIsNotNone(two.start(channels[1].id))
        finally:
            finish.set()
            one.close()
            two.close()


class MultiChannelStartupTests(unittest.TestCase):
    def test_switch_preserves_viewers_when_over_subscription_limit(self):
        channels = multi.channels_from_entries([(n, "", "http://example.test/" + n) for n in "ABC"])
        slots = multi.UpstreamSlots(2)
        manager = multi.MultiGateway(channels, Path("unused"), max_streams=2, session_slots=slots)
        self.addCleanup(manager.close)
        with patch.object(multi.Gateway, "run", lambda gw: gw.stop.wait(5)):
            first, second = [manager.start(ch.id) for ch in channels[:2]]
            slots.resize(1)
            self.assertIsNone(manager.start(channels[2].id, superseded=first, protected={second}))
            self.assertFalse(first.gateway.stop.is_set())
            self.assertFalse(second.gateway.stop.is_set())
            self.assertIs(manager.active[channels[0].id], first)

    def test_switch_reserves_permit_until_old_read_finishes(self):
        channels = multi.channels_from_entries([(n, "", "http://example.test/" + n) for n in "AB"])
        slots = multi.UpstreamSlots(1)
        manager = multi.MultiGateway(channels, Path("unused"), max_streams=2, session_slots=slots)
        self.addCleanup(manager.close)
        entered, finish, switched = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(finish.set)
        def run(gateway):
            if gateway._url == channels[0].url:
                entered.set()
                finish.wait(5)
            else:
                switched.set()
                gateway.stop.wait(5)
        with patch.object(multi.Gateway, "run", run):
            first = manager.start(channels[0].id)
            self.assertTrue(entered.wait(2))
            second = manager.start(channels[1].id, superseded=first)
            self.assertIsNotNone(second)
            self.assertFalse(switched.wait(0.35))
            self.assertFalse(slots.acquire(timeout=0))
            finish.set()
            self.assertTrue(switched.wait(2))

    def test_saved_stream_limit_bounds_prewarm_and_keeps_first_alias(self):
        from iptv_profiles import ProfileStore
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "local.m3u"
            path.write_text("#EXTM3U\n#EXTINF:-1,A\nhttps://example.test/a\n"
                            "#EXTINF:-1,B\nhttps://example.test/b\n", encoding="utf-8")
            profiles, token = root / "profiles", root / "token"
            store = ProfileStore(profiles, path, None, token)
            store.update(1, store.get(1)["name"], max_streams=1)
            def check_startup(manager, *args):
                self.assertEqual(list(manager.active), manager.order[:1])
                self.assertEqual(manager.upstream_slots.limit, 1)
                self.assertEqual(manager.session_slots.limit, 1)
                self.assertTrue(manager.active[manager.order[0]].pinned)
                self.assertEqual(manager.legacy_channel_id, manager.order[0])
            with patch.object(multi.Gateway, "run", lambda gw: gw.stop.wait(2)), \
                 patch.object(multi, "make_multi_handler", side_effect=check_startup) as handler, \
                 patch.object(multi, "ThreadingHTTPServer"), patch("builtins.print"):
                self.assertEqual(multi.main(["--playlist", str(path), "--profiles-dir", str(profiles),
                                             "--token-file", str(token), "--max-streams", "2",
                                             "--prewarm", "A", "--prewarm", "B"]), 0)
                handler.assert_called_once()

    def test_remote_failure_falls_back_to_local_catalog(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "local.m3u"
            path.write_text("#EXTM3U\n#EXTINF:-1,Local\nhttps://example.test/local\n", encoding="utf-8")
            args = ["--playlist", str(path), "--playlist-url-env", "TEST_PLAYLIST",
                    "--prewarm", "Local", "--token-file", str(path.with_suffix(".token"))]
            for failure in (http.client.IncompleteRead(b""), "<html>Maintenance</html>"):
                with self.subTest(failure=type(failure).__name__), \
                     patch.dict(multi.os.environ, {"TEST_PLAYLIST": "https://example.test/list"}), \
                     patch.object(multi, "private_playlist_text", side_effect=[failure]), \
                     patch.object(multi.Gateway, "run", lambda gw: gw.stop.wait(2)), \
                     patch.object(multi, "ThreadingHTTPServer"), patch("builtins.print"):
                    self.assertEqual(multi.main(args), 0)

    def test_two_live_channels_share_one_upstream_request_slot(self):
        channels = multi.channels_from_entries([
            ("A", "", "http://example.test/a"), ("B", "", "http://example.test/b")])
        manager = multi.MultiGateway(channels, Path("unused"), max_streams=2)
        manager.upstream_slots.resize(1)
        reading, release, replacement = threading.Event(), threading.Event(), threading.Event()

        def manifest(url, timeout):
            if url == channels[1].url:
                replacement.set()
            return "#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nclip.ts", url

        def segment(url, timeout, max_bytes):
            reading.set()
            release.wait(5)
            return b"video"

        with patch("iptv_gateway.media_manifest", side_effect=manifest), \
             patch("iptv_gateway.fetch_segment", side_effect=segment):
            first = manager.start(channels[0].id)
            second = None
            try:
                self.assertTrue(reading.wait(2))
                second = manager.start(channels[1].id)
                self.assertIsNotNone(second)
                self.assertFalse(replacement.wait(0.2), "upstream requests overlapped")
                status = json.loads(manager.status(include_standby=True))
                self.assertEqual(status["upstream_requests_active"], 1)
                self.assertEqual(status["upstream_requests_waiting"], 1)
                release.set()
                self.assertTrue(replacement.wait(2))
                self.assertFalse(first.gateway.stop.is_set())
            finally:
                manager.close()
                release.set()
                first.worker.join(2)
                if second is not None:
                    second.worker.join(2)


if __name__ == "__main__":
    unittest.main()
