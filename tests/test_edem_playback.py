"""Run with EDEM_SOAK_SECONDS=420 for the seven-minute playback check."""
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from iptv_multi import MultiGateway, channels_from_entries


class EdemPlaybackTests(unittest.TestCase):
    def test_two_channels_advance_with_one_request_permitted(self):
        started = time.monotonic()
        lock = threading.Lock()
        busy = peak = 0

        class Origin(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                nonlocal busy, peak
                with lock:
                    busy += 1
                    peak = max(peak, busy)
                try:
                    time.sleep(0.02)
                    _, channel, name = self.path.split("/")
                    if name == "live.m3u8":
                        seq = int(time.monotonic() - started)
                        body = (f"#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXT-X-MEDIA-SEQUENCE:{seq}\n"
                                + "".join(f"#EXTINF:1,\n{n}.ts\n" for n in range(seq, seq + 5)))
                    else:
                        body = f"{channel}/{name}"
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(body.encode())
                finally:
                    with lock:
                        busy -= 1

        origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        self.addCleanup(origin.server_close)
        self.addCleanup(origin.shutdown)
        channels = channels_from_entries([
            (name, "", f"http://127.0.0.1:{origin.server_port}/{name}/live.m3u8")
            for name in ("first", "second")])
        manager = MultiGateway(channels, Path("unused"), delay=1, startup_reserve=0,
                               poll=0.25, max_streams=2)
        manager.upstream_slots.resize(1)
        workers = [manager.start(channel.id) for channel in channels]
        for worker in workers:
            self.addCleanup(worker.worker.join, 3)
        self.addCleanup(manager.close)
        previous = [-1, -1]
        last_progress = [started, started]
        seconds = max(8, int(os.environ.get("EDEM_SOAK_SECONDS", "8")))
        while time.monotonic() - started < seconds:
            for i, worker in enumerate(workers):
                window = worker.gateway.published()
                if window:
                    seq = window[-1][0]
                    self.assertGreaterEqual(seq, previous[i])
                    self.assertEqual(worker.gateway.segment(seq),
                                     f"{worker.channel.name}/{seq}.ts".encode())
                    if seq > previous[i]:
                        previous[i], last_progress[i] = seq, time.monotonic()
                self.assertLess(time.monotonic() - last_progress[i], 4)
            time.sleep(0.2)
        self.assertEqual(peak, 1)
        for seq in previous:
            self.assertGreaterEqual(seq, seconds - 3)
