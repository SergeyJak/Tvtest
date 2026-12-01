"""Run with EDEM_SOAK_SECONDS=420 for the seven-minute playback check."""
import os
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urljoin
from urllib.request import urlopen
from unittest.mock import patch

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

    def check_duplicate_cabinets_retune_without_interrupting_other_tv(self, multi, anonymous=False):
        started = time.monotonic()

        class Origin(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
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

        origin = ThreadingHTTPServer(("127.0.0.1", 0), Origin)
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        self.addCleanup(origin.server_close)
        self.addCleanup(origin.shutdown)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        playlist = root / "channels.m3u8"
        names = ("first", "second", "third")
        source = "#EXTM3U\n" + "".join(
            f"#EXTINF:-1,{name}\nhttp://127.0.0.1:{origin.server_port}/{name}/live.m3u8\n"
            for name in names)
        playlist.write_text(source, encoding="utf-8")
        channels = channels_from_text(source)
        store = ProfileStore(root / "profiles", playlist, None, root / "token")
        if multi:
            (store.directory / "multi-output-1.enabled").touch()
        with patch("iptv_profiles.download_playlist", return_value=source):
            main, _ = store.update(1, "Main", "https://provider.example/shared", max_streams=1)
            sergey, _ = store.update(4, "Sergey", "https://provider.example/shared", max_streams=1)
        options = dict(delay=1, startup_reserve=0, startup_wait=6, poll=0.25, max_streams=2)
        manager = MultiGateway(channels, playlist, **options)
        self.addCleanup(manager.close)
        registry = create_profile_registry(store, manager, main["token"], None, options)
        self.addCleanup(registry.close)
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_multi_handler(
            manager, main["token"], profile_registry=registry))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"
        owners = [registry.resolve(row["token"])[0] for row in (main, sergey)]
        self.assertIs(owners[0].session_slots, owners[1].session_slots)
        self.assertIs(owners[0].upstream_slots, owners[1].upstream_slots)
        self.assertEqual(owners[0].session_slots.limit, 2)
        self.assertEqual(owners[0].upstream_slots.limit, 2)
        self.assertEqual([owner.max_streams for owner in owners], [1, 1])
        self.assertNotEqual(main["token"], sergey["token"])

        def tune_url(row, index, player):
            query = "" if anonymous else f"?device={player}"
            return f"{base}/{row['token']}/channel/{channels[index].id}/index.m3u8{query}"

        def read_segment(url, expected):
            with urlopen(url, timeout=10) as response:
                saved_url = response.geturl()
                lines = response.read().decode().splitlines()
            segment = next(line for line in reversed(lines) if line and not line.startswith("#"))
            with urlopen(urljoin(saved_url, segment), timeout=4) as response:
                channel, filename = response.read().decode().split("/")
            self.assertEqual(channel, expected)
            return saved_url, int(filename.removesuffix(".ts"))

        urls = [tune_url(main, 0, "main-tv"), tune_url(sergey, 1, "sergey-tv")]
        expected = [names[0], names[1]]
        previous = [-1, -1]

        def sample(pool):
            results = [pool.submit(read_segment, url, name) for url, name in zip(urls, expected)]
            for i, result in enumerate(results):
                urls[i], seq = result.result(timeout=15)
                self.assertGreaterEqual(seq, previous[i])
                previous[i] = seq

        def advancing(pool):
            sample(pool)
            initial = previous.copy()
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and any(
                    seq < start + 2 for seq, start in zip(previous, initial)):
                time.sleep(0.2)
                sample(pool)
            for seq, start in zip(previous, initial):
                self.assertGreaterEqual(seq, start + 2)

        with ThreadPoolExecutor(max_workers=2) as pool:
            advancing(pool)
            old = owners[0].active[channels[0].id]
            unchanged = owners[1].active[channels[1].id]
            self.assertIsNot(old.gateway, unchanged.gateway)
            self.assertEqual(owners[0].session_slots.in_use, 2)
            # Retune Main while Sergey continues reading the existing channel.
            urls[0] = tune_url(main, 2, "main-tv")
            expected[0] = names[2]
            previous[0] = -1
            advancing(pool)
            self.assertTrue(old.finished.is_set())
            self.assertIs(owners[1].active[channels[1].id], unchanged)
            self.assertFalse(unchanged.gateway.stop.is_set())
            self.assertEqual(owners[0].session_slots.in_use, 2)
            # Now retune Sergey and ensure Main's worker remains untouched.
            main_worker = owners[0].active[channels[2].id]
            urls[1] = tune_url(sergey, 0, "sergey-tv")
            expected[1] = names[0]
            previous[1] = -1
            advancing(pool)
            self.assertTrue(unchanged.finished.is_set())
            self.assertIs(owners[0].active[channels[2].id], main_worker)
            self.assertFalse(main_worker.gateway.stop.is_set())
            self.assertEqual(owners[0].session_slots.in_use, 2)

    def test_duplicate_cabinets_retune_default(self):
        self.check_duplicate_cabinets_retune_without_interrupting_other_tv(False)

    def test_duplicate_cabinets_retune_multi_output(self):
        self.check_duplicate_cabinets_retune_without_interrupting_other_tv(True)

    def test_anonymous_duplicate_cabinets_retune_multi_output(self):
        self.check_duplicate_cabinets_retune_without_interrupting_other_tv(True, anonymous=True)

    def test_anonymous_duplicate_cabinets_retune_default(self):
        self.check_duplicate_cabinets_retune_without_interrupting_other_tv(False, anonymous=True)
