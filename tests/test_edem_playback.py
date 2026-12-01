"""Run with EDEM_SOAK_SECONDS=420 for the seven-minute playback check."""
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin
from urllib.request import urlopen

from iptv_multi import MultiGateway, channels_from_text, make_multi_handler
from iptv_profile_gateway import create_profile_registry
from iptv_profiles import ProfileStore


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
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        playlist = root / "channels.m3u8"
        names = ("first", "second")
        playlist.write_text("#EXTM3U\n" + "".join(
            f"#EXTINF:-1,{name}\nhttp://127.0.0.1:{origin.server_port}/{name}/live.m3u8\n"
            for name in names), encoding="utf-8")
        channels = channels_from_text(playlist.read_text(encoding="utf-8"))
        store = ProfileStore(root / "profiles", playlist, None, root / "token")
        (store.directory / "multi-output-1.enabled").touch()
        row, _ = store.update(1, "Local", max_streams=2, max_requests=1)
        token = row["token"]
        options = dict(delay=1, startup_reserve=0, startup_wait=6, poll=0.25, max_streams=2)
        manager = MultiGateway(channels, playlist, **options)
        self.addCleanup(manager.close)
        registry = create_profile_registry(store, manager, token, None, options)
        self.addCleanup(registry.close)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_multi_handler(
            manager, token, profile_registry=registry))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        urls = [f"{base}/{token}/channel/{ch.id}/index.m3u8?device=tv{i}" for i, ch in enumerate(channels)]
        previous = [-1, -1]
        seconds = max(8, int(os.environ.get("EDEM_SOAK_SECONDS", "8")))
        watching = time.monotonic()
        last_progress = [watching, watching]
        while time.monotonic() - watching < seconds:
            for i, url in enumerate(urls):
                with urlopen(url, timeout=8) as response:
                    urls[i] = response.geturl()
                    lines = response.read().decode().splitlines()
                segment = next(line for line in reversed(lines) if line and not line.startswith("#"))
                with urlopen(urljoin(urls[i], segment), timeout=3) as response:
                    channel, filename = response.read().decode().split("/")
                self.assertEqual(channel, names[i])
                seq = int(filename.removesuffix(".ts"))
                self.assertGreaterEqual(seq, previous[i])
                if seq > previous[i]:
                    previous[i], last_progress[i] = seq, time.monotonic()
                self.assertLess(time.monotonic() - last_progress[i], 4)
            time.sleep(0.2)
        self.assertEqual(peak, 1)
        self.assertEqual(manager.session_slots.in_use, 2)
        self.assertEqual(manager.upstream_slots.limit, 1)
        for seq in previous:
            self.assertGreaterEqual(seq, seconds - 3)
