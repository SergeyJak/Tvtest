"""Small upstream sequence reset and innocuous URI rotations, synthetic only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
import unittest
from unittest.mock import patch

from iptv_gateway import Gateway


class GatewayEpochTests(unittest.TestCase):
    def setUp(self):
        class Origin(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(handler):
                if handler.path == "/live.m3u8":
                    payload = self.manifest.encode()
                else:
                    self.requested.append(handler.path)
                    payload = self.segments[handler.path]
                handler.send_response(200)
                handler.send_header("Content-Length", str(len(payload)))
                handler.end_headers()
                handler.wfile.write(payload)

        self.requested = []
        self.segments = {}
        self.origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        self.addCleanup(self.origin.server_close)
        self.addCleanup(self.origin.shutdown)
        threading.Thread(target=self.origin.serve_forever, daemon=True).start()
        self.gateway = Gateway(f"http://127.0.0.1:{self.origin.server_port}/live.m3u8",
                               delay=0, verify_sequence_restarts=True)

    def serve(self, first, last, name, *, uri_prefix=None, query="", bytes_prefix=None, override=None):
        def url(seq):
            return f"/{uri_prefix or name}/{seq}.ts{query}"

        payload_name = bytes_prefix or name
        self.manifest = (
            f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:{first}\n"
            + "".join(f"#EXTINF:6,\n{url(seq)}\n" for seq in range(first, last + 1))
        )
        self.segments.update({url(seq): f"{payload_name}-{seq}".encode()
                              for seq in range(first, last + 1)})
        for seq, payload in (override or {}).items():
            self.segments[url(seq)] = payload
        self.gateway.cycle()

    def test_changed_overlap_never_appends_to_the_old_epoch_after_small_rollback(self):
        self.serve(0, 5, "old")
        published = self.gateway.published()
        self.assertEqual(published[-1][0], 5)
        self.serve(1, 3, "new")
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (5, 0))
        self.assertEqual(self.gateway.segment(5), b"old-5")
        self.assertNotIn("/new/3.ts", self.requested)
        self.serve(3, 6, "new")
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (6, 1))
        self.assertEqual(list(self.gateway.cache), [3, 4, 5, 6])
        self.assertIsNone(self.gateway.segment(2))
        self.assertEqual(self.gateway.segment(5), b"new-5")
        self.assertEqual(self.gateway.segment(6), b"new-6")
        self.assertEqual(self.requested.count("/new/5.ts"), 1)  # reused verified sample

    def test_stale_manifest_and_rotating_query_tokens_do_not_reset(self):
        self.serve(0, 5, "live", query="?signature=old")
        progress = self.gateway.last_progress
        self.requested.clear()
        self.serve(1, 3, "live", query="?signature=stale")
        self.assertEqual(self.gateway.latest, 5)
        self.assertEqual(self.gateway.last_progress, progress)
        self.assertEqual(self.requested, [])
        self.serve(4, 6, "live", query="?signature=new")
        self.assertEqual(self.gateway.cache_epoch, 0)
        self.assertEqual(self.gateway.segment(6), b"live-6")
        self.requested.clear()
        self.serve(5, 7, "live", query="?signature=again")
        self.assertEqual(self.requested, ["/live/7.ts?signature=again"])
        self.assertEqual(self.gateway.cache_epoch, 0)

    def test_changed_paths_with_identical_media_do_not_reset(self):
        self.serve(0, 5, "live", uri_prefix="token-one")
        self.serve(4, 6, "live", uri_prefix="token-two")
        self.assertEqual(self.gateway.cache_epoch, 0)
        self.assertEqual(self.gateway.segment(4), b"live-4")
        self.assertEqual(self.gateway.segment(6), b"live-6")

    def test_advancing_restart_can_be_detected_before_old_edge_is_reached(self):
        self.serve(0, 8, "old")
        self.serve(1, 3, "new")
        self.serve(2, 4, "new")
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (4, 1))
        self.assertEqual(self.gateway.segment(4), b"new-4")
        self.assertIsNone(self.gateway.segment(8))

    def test_reused_identical_uris_after_rollback_require_matching_bytes(self):
        self.serve(0, 5, "old", uri_prefix="fixed")
        self.requested.clear()
        self.serve(1, 3, "new", uri_prefix="fixed")
        self.assertEqual(self.requested, [])
        self.serve(3, 6, "new", uri_prefix="fixed")
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (6, 1))
        self.assertEqual(self.gateway.segment(5), b"new-5")
        self.assertEqual(self.gateway.segment(6), b"new-6")

    def test_disjoint_advancing_window_warms_as_separate_epoch_for_alignment(self):
        self.serve(0, 5, "old")
        self.gateway.published()
        self.gateway.note_adaptive_cursor(0, 3)
        self.serve(1, 3, "different")
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (5, 0))
        self.serve(6, 13, "different", override={6: b"old-5"})
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (13, 1))
        self.assertIsNone(self.gateway.segment(5))
        self.assertEqual(self.gateway.segment(6), b"old-5")
        self.assertEqual(self.gateway.segment(7), b"different-7")
        self.assertEqual(self.gateway.previous_epoch_segments(0, 3),
                         [(4, 6.0, b"old-4"), (5, 6.0, b"old-5")])

    def test_reset_retains_previous_window_even_before_gateway_published_cursor(self):
        self.serve(0, 5, "old")
        self.assertEqual(self.gateway.published()[-1][0], 5)
        self.gateway.note_adaptive_cursor(0, 2)
        self.serve(1, 3, "new")
        self.serve(3, 6, "new")
        self.assertEqual(self.gateway.previous_epoch_segments(0, 2),
                         [(3, 6.0, b"old-3"), (4, 6.0, b"old-4"), (5, 6.0, b"old-5")])
        self.assertEqual(self.gateway.segment(4), b"new-4")
        self.assertEqual(self.gateway.previous_epoch_segments(1, 2), [])
        with patch("iptv_gateway.time.monotonic", return_value=self.gateway._previous_epoch[1] + 1):
            self.assertEqual(self.gateway.previous_epoch_segments(0, 2), [])
        self.assertIsNone(self.gateway._previous_epoch)

    def test_retention_caps_bytes_without_skipping_next_fragment(self):
        self.serve(0, 5, "old")
        self.gateway.note_adaptive_cursor(0, 2)
        self.serve(1, 3, "new")
        with patch("iptv_gateway.PREVIOUS_EPOCH_MAX_BYTES", 10):
            self.serve(3, 6, "new")
        self.assertEqual(self.gateway.previous_epoch_segments(0, 2),
                         [(3, 6.0, b"old-3"), (4, 6.0, b"old-4")])

    def test_retention_prioritizes_next_delayed_tv_fragment_over_live_edge(self):
        self.gateway.delay = 90
        self.serve(0, 29, "old")
        last = self.gateway.published()[-1][0]
        self.assertLess(last, 20)
        self.gateway.note_adaptive_cursor(0, last)
        self.serve(19, 22, "new")
        with patch("iptv_gateway.PREVIOUS_EPOCH_MAX_BYTES", 18):
            self.serve(21, 30, "new")
        retained = self.gateway.previous_epoch_segments(0, last)
        self.assertEqual(len(retained), 3)
        self.assertEqual(retained[0], (last + 1, 6.0, f"old-{last + 1}".encode()))
        self.assertEqual(retained[-1][0], last + 3)

    def test_second_reset_keeps_pinned_viewer_epoch_until_cursor_changes(self):
        self.serve(0, 5, "old")
        self.gateway.note_adaptive_cursor(0, 2)
        self.serve(1, 3, "new")
        self.serve(3, 7, "new")
        self.assertEqual(self.gateway.cache_epoch, 1)
        self.serve(4, 6, "third")
        self.serve(6, 8, "third")
        self.assertEqual(self.gateway.cache_epoch, 2)
        self.assertEqual(self.gateway.previous_epoch_segments(0, 2),
                         [(3, 6.0, b"old-3"), (4, 6.0, b"old-4"), (5, 6.0, b"old-5")])
        self.assertEqual(self.gateway.previous_epoch_segments(1, 2), [])
        self.gateway.note_adaptive_cursor(0, 3)
        self.assertEqual(self.gateway.previous_epoch_segments(0, 2),
                         [(4, 6.0, b"old-4"), (5, 6.0, b"old-5")])
        self.gateway.note_adaptive_cursor(2, 8)
        self.assertEqual(self.gateway.previous_epoch_segments(0, 3), [])
        self.assertEqual(self.gateway._previous_bytes, 0)

    def test_current_and_retained_epoch_share_configured_byte_budget(self):
        self.gateway.max_bytes = 40
        self.serve(0, 5, "old")
        self.gateway.note_adaptive_cursor(0, 1)
        self.serve(1, 3, "new")
        self.serve(3, 8, "new")
        old = self.gateway.previous_epoch_segments(0, 1)
        self.assertEqual(sum(len(payload) for _, _, payload in old), 20)
        expected = 20 + sum(len(payload) for _, payload in self.gateway.cache.values())
        self.assertEqual(expected, 40)
        status = json.loads(self.gateway.status())
        self.assertEqual(status["cached_bytes"], expected)
        self.assertEqual(status["cached_mib"], round(expected / 1048576, 2))
        self.assertEqual(status["cached_segments"], len(self.gateway.cache) + len(old))

    def test_larger_candidate_can_warm_without_exceeding_combined_budget(self):
        self.gateway.max_bytes = 36
        self.serve(0, 5, "old")
        self.gateway.note_adaptive_cursor(0, 2)
        self.serve(1, 3, "candidate")
        self.serve(3, 6, "candidate", override={seq: bytes([seq]) * 9 for seq in range(3, 7)})
        self.assertEqual(list(self.gateway.cache), [3, 4, 5, 6])
        self.assertEqual(self.gateway.previous_epoch_segments(0, 2), [])
        self.assertEqual(json.loads(self.gateway.status())["cached_bytes"], 36)

    def test_unclaimed_reset_does_not_starve_required_startup_reserve(self):
        mib = 1024 * 1024
        size = 5 * mib // 2
        self.gateway.max_bytes = 32 * mib
        self.gateway.delay = self.gateway.startup_reserve = 30
        self.gateway.require_startup_reserve = True
        self.serve(0, 7, "old", override={seq: bytes([seq]) * size for seq in range(8)})
        self.assertTrue(self.gateway.published())  # Candidate can warm without a TV lease.
        self.serve(3, 5, "new")
        self.serve(3, 10, "new",
                   override={seq: bytes([100 + seq]) * size for seq in range(3, 11)})
        self.assertEqual(self.gateway.cache_epoch, 1)
        self.assertTrue(self.gateway.published())
        self.assertEqual(list(self.gateway.cache), list(range(3, 11)))
        self.assertEqual(self.gateway.previous_epoch_segments(0, 0), [])

    def test_legacy_gateway_does_not_probe_small_rollback(self):
        self.gateway.verify_sequence_restarts = False
        self.serve(0, 5, "old")
        self.serve(1, 3, "new")
        self.serve(3, 6, "new")
        self.assertEqual(self.gateway.cache_epoch, 0)
        self.assertEqual(self.gateway.segment(5), b"old-5")
        self.assertEqual(self.gateway.segment(6), b"new-6")


if __name__ == "__main__":
    unittest.main()
