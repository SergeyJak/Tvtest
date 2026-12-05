"""Small upstream sequence reset and innocuous URI rotations, synthetic only."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import unittest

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

    def serve(self, first, last, name, *, uri_prefix=None, query="", bytes_prefix=None):
        def url(seq):
            return f"/{uri_prefix or name}/{seq}.ts{query}"

        payload_name = bytes_prefix or name
        self.manifest = (
            f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:{first}\n"
            + "".join(f"#EXTINF:6,\n{url(seq)}\n" for seq in range(first, last + 1))
        )
        self.segments.update({url(seq): f"{payload_name}-{seq}".encode()
                              for seq in range(first, last + 1)})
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

    def test_missing_overlap_after_rollback_does_not_append_unknown_video(self):
        self.serve(0, 5, "old")
        self.serve(1, 3, "different")
        self.serve(6, 8, "different")
        self.assertEqual((self.gateway.latest, self.gateway.cache_epoch), (5, 0))
        self.assertIsNone(self.gateway.segment(6))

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
