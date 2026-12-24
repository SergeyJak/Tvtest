"""Deterministic 429 regression coverage; no provider traffic."""
import email.utils
import unittest
import urllib.error
from unittest.mock import patch

import iptv_gateway as g

MANIFEST = '#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-MEDIA-SEQUENCE:1\n#EXTINF:10,\n1.ts\n#EXTINF:10,\n2.ts\n'


def limited(url, retry=None):
    return urllib.error.HTTPError(url, 429, 'Too many requests',
                                  {} if retry is None else {'Retry-After': retry}, None)


class RateLimitTests(unittest.TestCase):
    def test_retry_after_prevents_repeated_manifest_requests_and_keeps_cache(self):
        url = 'https://rate-limit-header.test/live'
        gateway = g.Gateway(url, source_refresher=lambda: self.fail('429 must not refresh'))
        gateway.cache[0] = (10, b'previous')
        now = [100.0]
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=lambda *_: (MANIFEST, url) if now[0] >= 130 else (_ for _ in ()).throw(limited(url, '30'))) as fetch, \
             patch.object(g, 'fetch_segment', return_value=b'fresh'):
            gateway.cycle()
            for now[0] in range(102, 130, 2):
                gateway.cycle()
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(gateway.segment(0), b'previous')
            now[0] = 134
            gateway.cycle()
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(gateway.segment(1), b'fresh')

    def test_shared_provider_cooldown_does_not_stop_healthy_viewer_or_other_origin(self):
        base = 'https://rate-limit-burst.test/'
        blocked = g.Gateway(base + 'a')
        fresh = g.Gateway(base + 'b')
        healthy = g.Gateway(base + 'c')
        other = g.Gateway('https://unrelated-rate-limit.test/d')
        now = [200.0]
        def manifest(url, *_):
            if url == blocked._url:
                raise limited(url, '25')
            return MANIFEST, url
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=manifest) as fetch, \
             patch.object(g, 'fetch_segment', return_value=b'video'):
            healthy.cycle()
            blocked.cycle()
            for now[0] in range(202, 225, 2):
                fresh.cycle()
            self.assertEqual(fetch.call_count, 2)  # all cold polls skipped
            healthy.cycle()
            other.cycle()
            self.assertEqual(fetch.call_count, 4)
            self.assertEqual(healthy.segment(2), b'video')
            now[0] = 230
            fresh.cycle()
            self.assertEqual(fresh.segment(2), b'video')

    def test_segment_rate_limit_stops_current_batch_and_respects_http_date(self):
        url = 'https://rate-limit-segment.test/live'
        gw = g.Gateway(url)
        now = [300.0]
        wall = 1_800_000_000
        retry = email.utils.formatdate(wall + 30, usegmt=True)
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g.time, 'time', return_value=wall), \
             patch.object(g, 'media_manifest', return_value=(MANIFEST, url)) as manifest, \
             patch.object(g, 'fetch_segment', side_effect=[limited(url, retry), b'one', b'two']) as download:
            gw.cycle()
            self.assertEqual(download.call_count, 1)
            now[0] = 320
            gw.cycle()
            self.assertEqual(manifest.call_count, 1)
            now[0] = 334
            gw.cycle()
            self.assertEqual(gw.segment(2), b'two')

    def test_no_retry_after_429_has_escalating_backoff_and_uses_actual_recovery(self):
        url = 'https://rate-limit-fallback.test/live'
        gw = g.Gateway(url)
        now = [400.0]
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=[limited(url), limited(url), (MANIFEST, url)]) as manifest, \
             patch.object(g, 'fetch_segment', return_value=b'video'):
            gw.cycle()
            now[0] = 406
            gw.cycle()
            self.assertEqual(manifest.call_count, 1)
            now[0] = 414
            gw.cycle()
            self.assertEqual(manifest.call_count, 2)
            now[0] = 427
            gw.cycle()
            self.assertEqual(manifest.call_count, 2)
            now[0] = 438
            gw.cycle()
            self.assertEqual(gw.segment(2), b'video')

    def test_burst_recovery_is_paced_and_does_not_permanently_throttle_cold_starts(self):
        base = 'https://rate-limit-paced.test/'
        urls = [base + str(i) for i in range(5)]
        gateways = [g.Gateway(url) for url in urls]
        now = [600.0]
        def manifest(url, *_):
            if now[0] == 600:
                raise limited(url, '20')
            return MANIFEST, url
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=manifest) as fetch, \
             patch.object(g, 'fetch_segment', return_value=b'video'):
            gateways[0].cycle()
            for worker in gateways[1:]:
                worker.cycle()
            self.assertEqual(fetch.call_count, 1)
            now[0] = 623
            for worker in gateways[1:]:
                worker.cycle()
            self.assertEqual(fetch.call_count, 2)
            now[0] = 625
            gateways[2].cycle()
            self.assertEqual(fetch.call_count, 3)
            # Keep speculative traffic flowing until the recovery window ends.
            for now[0] in range(627, 680, 2):
                g.Gateway(base + 'cold').cycle()
            count = fetch.call_count
            now[0] = 680
            gateways[3].cycle()
            gateways[4].cycle()
            self.assertEqual(fetch.call_count, count + 2)

    def test_serving_guest_keeps_priority_over_unused_warm_reserve(self):
        base = 'https://rate-limit-serving.test/'
        blocker = g.Gateway(base + '429')
        serving = g.Gateway(base + 'serving', standby=True)
        reserve = g.Gateway(base + 'reserve', standby=True)
        now = [700.0]
        def manifest(url, *_):
            if url == blocker._url:
                raise limited(url, '20')
            return MANIFEST, url
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=manifest) as fetch, \
             patch.object(g, 'fetch_segment', return_value=b'video'):
            serving.cycle()
            reserve.cycle()
            serving.note_adaptive_cursor(0, 1)
            blocker.cycle()
            now[0] = 702
            reserve.cycle()
            self.assertEqual(fetch.call_count, 3)
            serving.cycle()
            self.assertEqual(fetch.call_count, 4)

    def test_existing_buffer_advances_in_order_during_429_and_recovers(self):
        url = 'https://rate-limit-playback.test/live'
        gateway = g.Gateway(url, delay=40)
        for seq in range(100, 112):
            gateway.cache[seq] = (10, bytes([seq]))
            gateway.total_bytes += 1
        gateway.latest = 111
        new_manifest = MANIFEST.replace('SEQUENCE:1', 'SEQUENCE:112')
        now = [800.0]
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=[limited(url, '20'), (new_manifest, url)]) as fetch, \
             patch.object(g, 'fetch_segment', return_value=b'new'):
            self.assertEqual(gateway.published()[-1][0], 107)
            for now[0], expected in [(801, 107), (810, 108), (820, 109)]:
                gateway.cycle()
                self.assertEqual(gateway.published()[-1][0], expected)
            self.assertEqual(fetch.call_count, 1)
            now[0] = 821
            gateway.cycle()
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(gateway.segment(109), bytes([109]))
            self.assertEqual(gateway.segment(112), b'new')
            now[0] = 830
            self.assertEqual(gateway.published()[-1][0], 110)

    def test_waiting_worker_rechecks_cooldown_after_waiting_for_request_slot(self):
        base = 'https://rate-limit-queued.test/'
        failed = g.Gateway(base + 'a')
        class Slots:
            def acquire(self, **kwargs):
                failed.cycle()  # another request got 429 while this one queued
                return True
            def release(self):
                pass
        queued = g.Gateway(base + 'b', upstream_slots=Slots())
        with patch.object(g.time, 'monotonic', return_value=900), \
             patch.object(g, 'media_manifest', side_effect=limited(failed._url, '30')) as fetch:
            queued.cycle()
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(queued.errors, 0)  # paused, not a second upstream error

    def test_one_limited_account_cannot_monopolize_shared_recovery_probes(self):
        base = 'https://rate-limit-fair.test/'
        limited_viewer = g.Gateway(base + 'a')
        healthy_cold = g.Gateway(base + 'b')
        limited_viewer.cache[0] = (10, b'old')
        now = [1000.0]
        def manifest(url, *_):
            if url == limited_viewer._url:
                raise limited(url, '10')
            return MANIFEST, url
        with patch.object(g.time, 'monotonic', side_effect=lambda: now[0]), \
             patch.object(g, 'media_manifest', side_effect=manifest), \
             patch.object(g, 'fetch_segment', return_value=b'video'):
            limited_viewer.cycle()
            for now[0] in range(1002, 1070, 2):
                limited_viewer.cycle()  # current viewer always polls first
                healthy_cold.cycle()
                if healthy_cold.cache:
                    break
            self.assertEqual(healthy_cold.segment(2), b'video')
            self.assertLessEqual(now[0], 1035)
