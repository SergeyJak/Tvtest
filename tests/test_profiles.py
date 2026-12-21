"""Three independently configured IPTV cabinets without upstream web calls."""
import csv
import gzip
import io
import json
import os
import stat
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from iptv_multi import MultiGateway, channels_from_text, make_multi_handler
from iptv_profiles import ProfileStore, ProfileError
from iptv_profile_gateway import ManifestCheckpoint, ProfileRegistry, create_profile_registry
from iptv_profile_jobs import generate_for_slot
from iptv_telemetry import Telemetry, query_incidents, export_incident_rows


PLAYLIST = """#EXTM3U
#EXTINF:-1 group-title="News",Channel A
https://provider.invalid/PRIVATE_CHANNEL_A
#EXTINF:-1 group-title="Sports",Channel B
https://provider.invalid/PRIVATE_CHANNEL_B
"""
OTHER = """#EXTM3U
#EXTINF:-1 group-title="News",Channel C
https://provider.invalid/OTHER_SECRET
"""


class ThreeCabinetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.legacy = root / "forgpt.m3u8"
        self.legacy.write_text(PLAYLIST)
        self.legacy_token = root / "legacy-token"
        self.legacy_token.write_text("stable-original-token-abcdef", encoding="ascii")
        self.legacy_epg = root / "epg.xml.gz"
        self.legacy_epg.write_bytes(gzip.compress(b"<tv></tv>"))
        self.store = ProfileStore(root / ".iptv_profiles", self.legacy,
                                  self.legacy_epg, self.legacy_token)
        self.mock_run = patch("iptv_multi.Gateway.run", lambda g: g.stop.wait(3))
        self.mock_run.start()
        self.base_manager = MultiGateway(channels_from_text(PLAYLIST), self.legacy,
                                         max_streams=2, startup_wait=0)
        self.registry = ProfileRegistry(
            self.store, self.base_manager, "stable-original-token-abcdef",
            self.legacy_epg,
            dict(max_streams=2, startup_wait=0))
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_multi_handler(self.base_manager, "stable-original-token-abcdef",
                               "https://tv.example.test", self.legacy_epg,
                               profile_registry=self.registry))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.registry.close()
        self.base_manager.close()
        self.mock_run.stop()
        self.temp.cleanup()

    def request(self, token: str, path: str):
        return urllib.request.urlopen(f"{self.base}/{token}/{path}", timeout=3)

    def test_primary_original_token_preserved_and_other_slots_empty(self):
        profiles = self.store.public_profiles("https://tv.example.test")
        self.assertEqual(len(profiles), 5)
        self.assertEqual(profiles[0]["m3u"],
                         "https://tv.example.test/stable-original-token-abcdef/channels.m3u")
        self.assertIsNone(profiles[1]["m3u"])
        self.assertIsNone(profiles[2]["m3u"])
        self.assertIsNone(profiles[3]["m3u"])
        self.assertIsNone(profiles[4]["m3u"])
        self.assertEqual(profiles[4]["max_streams"], 1)
        with self.request("stable-original-token-abcdef", "channels.m3u") as response:
            self.assertEqual(response.read().decode().count("#EXTINF:"), 2)
        tokens = [row["token"] for row in self.store.all()]
        self.assertEqual(len(tokens), len(set(tokens)))
        self.assertNotIn("PRIVATE_CHANNEL_A", json.dumps(profiles))
        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.store.directory.stat().st_mode), 0o700)

    def test_set_two_profiles_from_separate_m3u_urls(self):
        with patch("iptv_profiles.download_playlist", side_effect=[OTHER, PLAYLIST]):
            second, changed2 = self.store.update(2, "Родители",
                "https://example.test/private?token=SECRET_A")
            third, changed3 = self.store.update(3, "Кристина",
                "https://example.test/private?token=SECRET_B")
        self.assertTrue(changed2)
        self.assertTrue(changed3)
        self.assertNotEqual(second["token"], third["token"])
        self.assertNotEqual(second["token"], self.store.get(1)["token"])
        with self.request(second["token"], "channels.m3u") as response:
            body2 = response.read().decode()
        with self.request(third["token"], "channels.m3u") as response:
            body3 = response.read().decode()
        self.assertEqual(body2.count("#EXTINF:"), 1)
        self.assertEqual(body3.count("#EXTINF:"), 2)
        self.assertIn("Channel C", body2)
        self.assertIn("Channel A", body3)
        self.assertNotIn("SECRET_A", body2)
        self.assertNotIn("SECRET_B", body3)
        self.assertNotIn("OTHER_SECRET", body2)
        self.assertNotIn("PRIVATE_CHANNEL_A", body3)
        self.assertEqual(self.registry.resolve(second["token"])[0].max_streams, 1)
        public = self.store.public_profiles("https://tv.example.test")
        self.assertEqual(public[1]["name"], "Родители")
        self.assertEqual(public[2]["name"], "Кристина")
        self.assertEqual(public[1]["source_host"], "example.test")
        self.assertNotIn("SECRET_A", json.dumps(public))
        self.assertNotIn("SECRET_B", json.dumps(public))
        self.assertFalse(any("source_url" in row for row in public))

    def test_rewrite_one_profile_does_not_change_other_tokens(self):
        with patch("iptv_profiles.download_playlist", return_value=OTHER):
            p2, _ = self.store.update(2, "Кабинет А", "https://example.org/m3u")
        original_token = self.store.get(1)["token"]
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            new_p2, _ = self.store.update(2, "Папа", "https://example.org/new-m3u")
        self.assertEqual(p2["token"], new_p2["token"])
        self.assertEqual(self.store.get(1)["token"], original_token)
        with self.request(p2["token"], "channels.m3u") as response:
            self.assertIn("Channel B", response.read().decode())
        with self.request(original_token, "channels.m3u") as response:
            self.assertIn("Channel A", response.read().decode())

    def test_scheduled_url_rotation_updates_new_workers_and_keeps_active_viewers(self):
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            row, _ = self.store.update(1, "TV", "https://example.test/catalog")
        manager = self.registry.resolve(row["token"])[0]
        first, second = manager.order
        active = manager.start(first)
        rotated = PLAYLIST.replace("PRIVATE_CHANNEL", "ROTATED_CHANNEL")
        with patch("iptv_profile_jobs.download_playlist", return_value=rotated):
            generate_for_slot(self.store, 1, refresh_m3u=True)
        updated = self.registry.resolve(row["token"])[0]
        self.assertIs(updated.start(first), active)
        self.assertFalse(active.gateway.stop.is_set())
        self.assertEqual(updated.start(second).gateway._url, channels_from_text(rotated)[1].url)

    def test_m3u_only_refresh_after_region_change_skips_epg_generation(self):
        from iptv_profile_jobs import run_update
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            row, _ = self.store.update(2, "Резерв", "https://example.org/playlist")
        before = self.store.get(2)["revision"]
        rotated = PLAYLIST.replace("PRIVATE_CHANNEL", "DIFFERENT_CDN")
        with patch("iptv_profile_jobs.download_playlist", return_value=rotated), \
             patch("iptv_epg_stream.build_epg", side_effect=AssertionError("EPG must not run")):
            result = run_update(self.store, [2], refresh_m3u=True, m3u_only=True)
        self.assertEqual(result[2], "refreshed_m3u")
        self.assertEqual(self.store.get(2)["revision"], before)
        self.assertIn("DIFFERENT_CDN", self.store.snapshot_path(2).read_text())
        # Refreshing provider URLs must never disclose the private source key.
        self.assertNotIn("https://example.org/playlist", str(result))

    def test_m3u_only_keeps_previous_epg_on_channel_list_change_and_failure(self):
        from iptv_profile_jobs import run_update
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            self.store.update(2, "Резерв", "https://example.org/playlist")
        old_guide = b"previous-successful-guide-content"
        self.store.epg_path(2).write_bytes(old_guide)
        previous_rev = self.store.get(2)["revision"]
        new_playlist = PLAYLIST + (
            '#EXTINF:-1 group-title="News",New Channel\n'
            'https://provider.invalid/new-channel\n')
        with patch("iptv_profile_jobs.download_playlist", return_value=new_playlist):
            result = run_update(self.store, [2], refresh_m3u=True, m3u_only=True)
        self.assertEqual(result[2], "refreshed_m3u")
        self.assertEqual(self.store.get(2)["revision"], previous_rev + 1)
        self.assertEqual(self.store.epg_path(2).read_bytes(), old_guide)
        # Even a failed build after changing channel IDs cannot destroy the
        # last good guide, which should be atomically replaced only on success.
        with patch.object(self.store, "guide_source", return_value="https://example.org/guide"), \
             patch("iptv_profile_jobs.validate_source_url", side_effect=lambda url: url), \
             patch("iptv_epg_stream.build_epg", side_effect=OSError("source failure")):
            failure = run_update(self.store, [2])
        self.assertEqual(failure[2], "failed")
        self.assertEqual(self.store.epg_path(2).read_bytes(), old_guide)
        with patch.object(self.store, "guide_source", return_value="https://example.org/guide"), \
             patch("iptv_profile_jobs.validate_source_url", side_effect=lambda url: url), \
             patch("iptv_epg_stream.build_epg",
                   side_effect=lambda playlist, urls, destination, opts, **kwargs:
                   Path(destination).write_bytes(b"new-guide")):
            success = run_update(self.store, [2])
        self.assertEqual(success[2], "updated")
        self.assertEqual(self.store.epg_path(2).read_bytes(), b"new-guide")

    def test_vf_virtual_ids_survive_backup_becoming_available_during_playback(self):
        from collections import OrderedDict
        playlist = ('#EXTM3U\n#EXTINF:-1,VF Теория большого взрыва\n'
                    'https://cdn1.example/private-video\n')
        with patch("iptv_profiles.download_playlist", return_value=playlist):
            self.store.update(1, "Основной", "https://provider.example/primary.m3u")
        token = self.store.get(1)["token"]
        manager = self.registry.resolve(token)[0]
        cid = next(iter(manager.channels))
        mux, candidates = self.registry.failover_for(token, cid)
        self.assertEqual(len(candidates), 1)
        primary = candidates[0][1]
        with primary.gateway.lock:
            primary.gateway.cache = OrderedDict(
                (i, (6.0, f"PRIMARY-{i}".encode())) for i in range(100, 106))
            primary.gateway.latest = 105
            primary.gateway.target = 6.0
            primary.gateway.last_progress = time.time()
            primary.gateway.last_segment_download = time.time()
            primary.gateway._fast_start_at = time.monotonic() - 1
        with self.request(token, f"channel/{cid}/index.m3u8") as response:
            baseline = response.read().decode()
        self.assertIn("MEDIA-SEQUENCE:1", baseline)
        with self.request(token, f"channel/{cid}/segment/{mux.generation}.1.ts") as response:
            self.assertEqual(response.read(), b"PRIMARY-100")
        # The other account is configured while the TV continues watching.
        with patch("iptv_profiles.download_playlist", return_value=playlist):
            self.store.update(2, "Резерв", "https://provider.example/backup.m3u")
        self.registry.resolve(token)
        updated_mux, expanded = self.registry.failover_for(token, cid)
        self.assertIs(updated_mux, mux)
        self.assertEqual(len(expanded), 2)
        with self.request(token, f"channel/{cid}/index.m3u8") as response:
            later = response.read().decode()
        self.assertIn(f"/{token}/channel/{cid}/segment/{mux.generation}.1.ts", later)
        with self.request(token, f"channel/{cid}/segment/{mux.generation}.1.ts") as response:
            self.assertEqual(response.read(), b"PRIMARY-100")

    def test_rename_is_instant_and_does_not_restart_workers(self):
        with patch("iptv_profiles.download_playlist", return_value=OTHER):
            row, _ = self.store.update(2, "Old", "https://example.org/m3u")
        before = self.registry.resolve(row["token"])[0]
        self.store.update(2, "New")
        after = self.registry.resolve(row["token"])[0]
        self.assertIs(before, after)
        self.assertEqual(self.store.get(2)["name"], "New")

    def test_wrong_or_unconfigured_profile_token_rejected(self):
        token2 = self.store.get(2)["token"]
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(token2, "channels.m3u")
        self.assertEqual(error.exception.code, 404)
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("wrong-token", "channels.m3u")
        self.assertEqual(error.exception.code, 404)

    def test_private_source_not_changed_if_new_playlist_invalid(self):
        with patch("iptv_profiles.download_playlist", return_value="not a playlist"):
            with self.assertRaises(ProfileError):
                self.store.update(2, "Untrusted", "https://example.org/private")
        self.assertEqual(self.store.get(2)["source_url"], "")
        self.assertFalse(self.store.snapshot_path(2).exists())

    def test_epg_dry_run_compares_without_publishing_or_changing_error_marker(self):
        import contextlib
        import io
        from iptv_profile_jobs import run_update
        ids = [c.id for c in channels_from_text(PLAYLIST)]

        def guide(channel_ids):
            return gzip.compress(("<tv>" + "".join(
                f'<programme channel="{cid}" start="20200101000000 +0000" '
                f'stop="20990101000000 +0000"><title>News</title><desc>Details</desc></programme>'
                for cid in channel_ids) + "</tv>").encode())

        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            self.store.update(2, "Trial", "https://example.org/playlist")
        live = self.store.epg_path(2)
        previous = guide(ids[:1])
        live.write_bytes(previous)
        marker = self.store.epg_error_path(2)
        marker.write_text("old marker")
        config = self.store.path.read_bytes()
        snapshot = self.store.snapshot_path(2).read_bytes()

        def candidate(playlist, sources, destination, aliases, **kwargs):
            Path(destination).write_bytes(guide(ids[1:]))
            return {"channels_with_epg": 1}

        output = io.StringIO()
        with patch.object(self.store, "guide_source", return_value="https://example.org/guide"), \
             patch("iptv_profile_jobs.validate_source_url", side_effect=lambda url: url), \
             patch("iptv_epg_stream.build_epg", side_effect=candidate), \
             contextlib.redirect_stdout(output):
            result = run_update(self.store, [2], dry_run=True)
        self.assertEqual(result[2], "dry_run_complete")
        report = json.loads(output.getvalue())
        self.assertFalse(report["published"])
        self.assertEqual(report["baseline"]["channels_current"], 1)
        self.assertEqual(report["candidate"]["channels_current"], 1)
        self.assertEqual(report["changes"]["epg"]["added"], 1)
        self.assertEqual(report["changes"]["epg"]["lost"], 1)
        self.assertEqual(report["changes"]["epg"]["lost_examples"], ["Channel A"])
        self.assertEqual(live.read_bytes(), previous)
        self.assertEqual(marker.read_text(), "old marker")
        self.assertEqual(self.store.path.read_bytes(), config)
        self.assertEqual(self.store.snapshot_path(2).read_bytes(), snapshot)
        with patch.object(self.store, "guide_source", return_value="https://example.org/guide"), \
             patch("iptv_profile_jobs.validate_source_url", side_effect=lambda url: url), \
             patch("iptv_epg_stream.build_epg", side_effect=OSError("failed")):
            failed = run_update(self.store, [2], dry_run=True)
        self.assertEqual(failed[2], "failed")
        self.assertEqual(live.read_bytes(), previous)
        self.assertEqual(marker.read_text(), "old marker")
        self.assertFalse(list(self.store.directory.glob(".epg-2-*.gz")))
        with self.assertRaises(ValueError):
            run_update(self.store, [2], dry_run=True, refresh_m3u=True)

    def test_epg_is_generated_for_the_correct_cabinet_only(self):
        xml = (b'<tv><channel id="guide-c">'
               b'<display-name>Channel C</display-name></channel>'
               b'<programme channel="guide-c" start="20261122110000 +0000" '
               b'stop="20261122120000 +0000">'
               b'<title>Sample programme</title></programme></tv>')
        epg_source = Path(self.temp.name) / "provider-epg.xml.gz"
        epg_source.write_bytes(gzip.compress(xml))
        with patch("iptv_profiles.download_playlist", return_value=OTHER), \
             patch("iptv_profiles.validate_source_url", side_effect=lambda value: value):
            row, _ = self.store.update(
                2, "EPG Source", "https://provider.example/m3u",
                str(epg_source))
        with patch("iptv_profile_jobs.validate_source_url", side_effect=lambda value: value):
            status = generate_for_slot(self.store, 2)
        self.assertEqual(status, "updated")
        with gzip.open(self.store.epg_path(2), "rb") as source:
            result = source.read().decode()
        self.assertIn("Sample programme", result)
        self.assertIn(channels_from_text(OTHER)[0].id, result)
        self.assertNotIn(channels_from_text(PLAYLIST)[0].id, result)
        self.assertTrue(self.store.legacy_epg.is_file())
        self.assertEqual(self.registry.resolve(row["token"])[2], self.store.epg_path(2))

    def test_epg_is_generated_for_fourth_cabinet_only(self):
        xml = (b'<tv><channel id="guide-c">'
               b'<display-name>Channel C</display-name></channel>'
               b'<programme channel="guide-c" start="20261122110000 +0000" '
               b'stop="20261122120000 +0000">'
               b'<title>Sample programme</title></programme></tv>')
        epg_source = Path(self.temp.name) / "provider-epg.xml.gz"
        epg_source.write_bytes(gzip.compress(xml))
        with patch("iptv_profiles.download_playlist", return_value=OTHER), \
             patch("iptv_profiles.validate_source_url", side_effect=lambda value: value):
            row, _ = self.store.update(
                4, "EPG Source", "https://provider.example/m3u",
                str(epg_source))
        with patch("iptv_profile_jobs.validate_source_url", side_effect=lambda value: value):
            status = generate_for_slot(self.store, 4)
        self.assertEqual(status, "updated")
        with gzip.open(self.store.epg_path(4), "rb") as source:
            result = source.read().decode()
        self.assertIn("Sample programme", result)
        self.assertIn(channels_from_text(OTHER)[0].id, result)
        self.assertNotIn(channels_from_text(PLAYLIST)[0].id, result)
        self.assertTrue(self.store.legacy_epg.is_file())
        self.assertEqual(self.registry.resolve(row["token"])[2], self.store.epg_path(4))

    def test_supplemental_sources_are_deduplicated_and_scoped_to_cabinet(self):
        from iptv_profile_jobs import supplemental_feeds
        from iptv_profiles import extract_epg_sources
        primary = "https://example.org/primary.xml"
        secondary = "https://example.org/secondary.xml"
        extra = "https://example.org/extra.xml"
        playlist = '#EXTM3U x-tvg-url="' + primary + ',' + secondary + ',' + primary + '"\n'
        self.assertEqual(extract_epg_sources(playlist, validate=False), [primary, secondary])
        (self.store.directory / "epg-supplements.json").write_text(json.dumps({"2": [extra, secondary]}))
        self.assertEqual(supplemental_feeds(self.store, 2, {"epg_url": ""}, playlist, primary), [extra, secondary])
        self.assertEqual(supplemental_feeds(self.store, 3, {"epg_url": ""}, playlist, primary), [secondary])
        self.assertEqual(supplemental_feeds(self.store, 3, {"epg_url": primary}, playlist, primary), [])
        with self.assertRaises(ProfileError):
            supplemental_feeds(self.store, 3, {"epg_url": primary}, playlist, primary, ["/etc/passwd"])

    def test_first_profile_switches_source_without_changing_url(self):
        before = self.store.public_profiles("https://tv.example.test")[0]["m3u"]
        with patch("iptv_profiles.download_playlist", return_value=OTHER):
            row, changed = self.store.update(1, "Мой ТВ",
                "https://example.test/new_playlist")
        self.assertTrue(changed)
        self.assertEqual(self.registry.resolve(row["token"])[0].max_streams, 2)
        with self.request(row["token"], "channels.m3u") as response:
            body = response.read().decode()
        self.assertIn("Channel C", body)
        self.assertNotIn("Channel A", body)
        self.assertEqual(self.store.public_profiles("https://tv.example.test")[0]["m3u"], before)
        self.assertEqual(self.legacy.read_text(), PLAYLIST)
        self.assertEqual(self.legacy_token.read_text(), "stable-original-token-abcdef")


    def test_cdn_diagnostics_explain_empty_monitor_before_pilot_activation(self):
        owner_token = self.store.get(1)["token"]
        diagnostics = self.registry.pilot_diagnostics(owner_token)
        self.assertIsNotNone(diagnostics)
        self.assertTrue(diagnostics["enabled"])
        self.assertTrue(diagnostics["primary_channel_found"])
        self.assertFalse(diagnostics["pilot_active"])
        self.assertIsNone(self.registry.pilot_diagnostics("invalid-token"))

        # All channels are eligible; merely listing a channel never
        # starts workers or exposes private source URLs.
        near_match = ("#EXTM3U\n"
                      "#EXTINF:-1,VF Теория большого взрыва HD\n"
                      "https://provider.example/PRIVATE_KEY\n")
        with patch("iptv_profiles.download_playlist", return_value=near_match):
            self.store.update(1, "Основной", "https://provider.example/catalog")
        self.registry.resolve(owner_token)
        diagnostics = self.registry.pilot_diagnostics(owner_token)
        self.assertTrue(diagnostics["primary_channel_found"])
        self.assertFalse(diagnostics["pilot_active"])
        self.assertEqual(diagnostics["possible_names"], [])
        with self.request(owner_token, "status") as response:
            status = json.load(response)
        self.assertIn("multi_cdn_diagnostics", status)
        cabins = status["multi_cdn_diagnostics"]["cabins"]
        self.assertEqual([cabin["name"] for cabin in cabins], ["Основной", "Кабинет 2", "Кабинет 3", "Кабинет 4", "Кабинет 5"])
        self.assertNotIn("PRIVATE_KEY", json.dumps(status))
        self.assertNotIn("provider.example", json.dumps(status))
        self.assertTrue(status["multi_cdn_diagnostics"]["primary_channel_found"])
        self.assertEqual(status["multi_cdn_diagnostics"]["possible_names"], [])

    def test_cdn_diagnostics_show_configured_pilot_without_active_viewer(self):
        playlist = ("#EXTM3U\n"
                    "#EXTINF:-1,VF Теория большого взрыва\n"
                    "https://provider.example/SECRET_CDN\n")
        with patch("iptv_profiles.download_playlist", return_value=playlist):
            self.store.update(1, "Основной", "https://provider.example/catalog")
        owner_token = self.store.get(1)["token"]
        self.registry.resolve(owner_token)
        diagnostic = self.registry.pilot_diagnostics(owner_token)
        self.assertTrue(diagnostic["primary_channel_found"])
        self.assertFalse(diagnostic["pilot_active"])
        self.assertFalse(diagnostic["cabins"][0]["playing"])
        first_manager = self.registry.resolve(owner_token)[0]
        channel = next(iter(first_manager.channels))
        self.registry.failover_for(owner_token, channel)
        diagnostic = self.registry.pilot_diagnostics(owner_token)
        self.assertTrue(diagnostic["pilot_active"])
        self.assertTrue(diagnostic["cabins"][0]["playing"])
        self.assertNotIn("SECRET_CDN", json.dumps(diagnostic))

    def test_manifest_head_leaves_guest_place_for_first_get(self):
        tokens = []
        playlist = "#EXTM3U\n#EXTINF:-1,VF Теория большого взрыва\nhttps://cdn.example/vf\n"
        for slot in (1, 2, 3):
            with patch("iptv_profiles.download_playlist", return_value=playlist):
                row, _ = self.store.update(slot, f"TV {slot}", f"https://provider.example/list/{slot}")
            tokens.append(row["token"])
        third = self.registry.resolve(tokens[2])[0]
        cid = third.order[0]
        gateway = third.start(cid, standby=True).gateway
        for seq in range(100, 106):
            gateway.cache[seq] = (6.0, b"third")
        gateway.latest = 105
        gateway.last_progress = gateway.last_segment_download = time.time()
        gateway._fast_start_at = 0
        path = f"channel/{cid}/index.m3u8"
        probe = urllib.request.Request(f"{self.base}/{tokens[0]}/{path}", method="HEAD")
        with urllib.request.urlopen(probe) as response:
            self.assertEqual(response.status, 200)
            self.assertEqual(response.read(), b"")
        self.assertIsNone(self.registry.existing_failover(tokens[0], cid))
        self.assertFalse(self.registry.resolve(tokens[0])[0].active)
        with self.request(tokens[1], path) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.registry.existing_failover(tokens[1], cid).source_slot, 3)

    def test_duplicate_pilot_uses_requested_home_id(self):
        playlist = "#EXTM3U\n" + "".join(
            f"#EXTINF:-1,VF Теория большого взрыва\nhttps://cdn.example/{n}\n"
            for n in (1, 2))
        for slot in (2, 3):
            with patch("iptv_profiles.download_playlist", return_value=playlist):
                row, _ = self.store.update(slot, f"TV {slot}", f"https://provider.example/list/{slot}")
            manager = self.registry.resolve(row["token"])[0]
            requested = manager.order[1]
            mux, sources = self.registry.failover_for(row["token"], requested)
            source = dict(sources)[slot]
            self.assertEqual(source.channel.id, requested)
            self.assertIs(manager.start(requested), source)
            gw = source.gateway
            for seq in range(3):
                gw.cache[seq] = (6.0, b"second entry")
            gw.latest = 2
            gw.last_progress = gw.last_segment_download = time.time()
            gw._fast_start_at = 0
            with self.request(row["token"], f"channel/{requested}/index.m3u8") as response:
                self.assertEqual(response.status, 200)
            self.assertEqual(mux.segment(1), b"second entry")

    def test_tv_status_only_reports_its_own_playing_flag(self):
        tokens = []
        for slot in (2, 3):
            with patch("iptv_profiles.download_playlist", return_value=OTHER.replace(
                    "Channel C", "VF Теория большого взрыва")):
                row, _ = self.store.update(slot, f"TV {slot}", "https://provider.example/list")
            tokens.append(row["token"])
        manager = self.registry.resolve(tokens[0])[0]
        manager.start(manager.order[0])
        for viewer, token in enumerate(tokens, start=2):
            with self.request(token, "status") as response:
                rows = json.load(response)["multi_cdn_diagnostics"]["cabins"]
            self.assertEqual({r["slot"]: r["playing"] for r in rows if "playing" in r},
                             {viewer: viewer == 2})

    def test_warmup_timeout_logs_missing_and_unconfigured_reserves(self):
        telemetry = Telemetry(Path(self.temp.name) / "diagnostics.db")
        self.addCleanup(telemetry.close)
        self.base_manager.telemetry = telemetry
        with patch("iptv_profiles.download_playlist", return_value=OTHER):
            self.store.update(2, "Second", "https://provider.invalid/PRIVATE")
        token = self.legacy_token.read_text()
        channel_id = self.base_manager.order[0]
        with self.assertRaises(urllib.error.HTTPError) as failed:
            self.request(token, f"channel/{channel_id}/index.m3u8")
        self.assertEqual(failed.exception.code, 503)
        telemetry.flush()
        rows = query_incidents(telemetry.path, kind="startup_timeout")["events"]
        context = rows[0]["diagnostics"]
        self.assertEqual(context["startup_wait_seconds"], 0)
        self.assertIsNone(context["selected_slot"])
        self.assertEqual(context["sources"]["2"]["state"], "NO_UNIQUE_CHANNEL_MATCH")
        self.assertEqual(context["sources"]["3"]["state"], "NOT_CONFIGURED")
        self.assertNotIn(token, json.dumps(rows))

    def test_busy_backup_exports_occupants_at_the_time_of_refusal(self):
        telemetry = Telemetry(Path(self.temp.name) / "diagnostics.db")
        self.addCleanup(telemetry.close)
        self.base_manager.telemetry = telemetry
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            row, _ = self.store.update(2, "Second", "https://provider.invalid/PRIVATE")
        backup = self.registry.resolve(row["token"])[0]
        occupant = backup.start(backup.order[1], pinned=True)
        occupant.pending_requests = 2
        token = self.legacy_token.read_text()
        with self.assertRaises(urllib.error.HTTPError):
            self.request(token, f"channel/{self.base_manager.order[0]}/index.m3u8")
        occupant.pending_requests = 0
        telemetry.flush()
        [event] = export_incident_rows(telemetry.path, kind="startup_timeout")
        source = event["diagnostics"]["sources"]["2"]
        self.assertEqual(source["state"], "STREAM_LIMIT")
        self.assertEqual(source["max_streams"], 1)
        [active] = source["active"]
        self.assertEqual(active["channel_id"], backup.telemetry_channel_id(backup.order[1]))
        self.assertTrue(active["pinned"])
        self.assertFalse(active["standby"])
        self.assertEqual(active["pending_requests"], 2)
        self.assertGreaterEqual(active["idle_seconds"], 0)
        self.assertNotIn("PRIVATE", json.dumps(source))

        # Start the home stream, then stall it while the same backup remains busy.
        cid = self.base_manager.order[0]
        home = self.base_manager.active[cid].gateway
        for seq in range(100, 106):
            home.cache[seq] = (6.0, b"video")
        home.latest = 105
        home._fast_start_at = 0
        home.last_progress = home.last_segment_download = time.time()
        with self.request(token, f"channel/{cid}/index.m3u8"):
            pass
        home.last_segment_download -= 90
        self.registry.existing_failover(token, cid).last_switch -= 25
        self.registry.existing_failover(token, cid).last_progress -= 30
        for _ in range(2):
            occupant.accessed -= 1
            with self.request(token, f"channel/{cid}/index.m3u8"):
                pass
        telemetry.flush()
        blocked = [e for e in export_incident_rows(telemetry.path, kind="cdn_decision")
                   if e["detail"] == "NO_READY_BACKUP"]
        self.assertEqual(len(blocked), 1)
        backup_info = blocked[0]["diagnostics"]["sources"]["2"]
        self.assertEqual(backup_info["active"][0]["pending_requests"], 0)
        self.assertEqual(backup_info["active"][0]["channel_id"], active["channel_id"])

    def test_three_viewers_start_on_own_sources_and_one_may_fail_over(self):
        """Each TV keeps its own token and begins on its own Edem CDN."""
        from collections import OrderedDict
        telemetry = Telemetry(Path(self.temp.name) / "events.db")
        self.addCleanup(telemetry.close)
        self.registry.options["telemetry"] = telemetry
        tokens = {}
        ids = {}
        for slot in (1, 2, 3):
            playlist = ('#EXTM3U\n'
                        '#EXTINF:-1,VF Теория большого взрыва\n'
                        f'https://cdn{slot}.example/PRIVATE_CDN_{slot}\n')
            with patch("iptv_profiles.download_playlist", return_value=playlist):
                row, _ = self.store.update(
                    slot, f"TV-{slot}", f"https://provider.example/PRIVATE_M3U_{slot}")
            tokens[slot] = row["token"]
        self.registry.resolve(tokens[1])
        for slot in (1, 2, 3):
            manager = self.registry.resolve(tokens[slot])[0]
            ids[slot] = next(iter(manager.channels))
        muxes = {}
        for slot in (1, 2, 3):
            mux, candidates = self.registry.failover_for(tokens[slot], ids[slot])
            muxes[slot] = mux
            self.assertEqual(mux.home_slot, slot)
            self.assertEqual([item for item, _ in candidates], [slot] +
                             [other for other in (1, 2, 3) if other != slot])
            for source_slot, worker in candidates:
                gw = worker.gateway
                with gw.lock:
                    gw.cache = OrderedDict(
                        (seq, (6.0, f"CDN_{source_slot}_{seq}".encode()))
                        for seq in range(100, 106))
                    gw.latest = 105
                    gw.target = 6.0
                    gw.last_progress = gw.last_segment_download = time.time()
                    gw._fast_start_at = time.monotonic() - 2
        for slot in (1, 2, 3):
            with self.request(tokens[slot], f"channel/{ids[slot]}/index.m3u8") as response:
                playlist = response.read().decode()
            self.assertIn(f"/{tokens[slot]}/channel/{ids[slot]}/segment/{muxes[slot].generation}.1.ts", playlist)
            with self.request(tokens[slot], f"channel/{ids[slot]}/segment/{muxes[slot].generation}.1.ts") as response:
                self.assertEqual(response.read(), f"CDN_{slot}_100".encode())
            self.assertEqual(muxes[slot].source_slot, slot)
            with self.request(tokens[slot], "status") as response:
                status = json.load(response)
            self.assertEqual(status["multi_cdn"][0]["home_cabinet"], slot)
            self.assertEqual(status["multi_cdn"][0]["selected_cabinet"], slot)
            self.assertEqual(status["multi_cdn"][0]["switches"], 0)
            self.assertNotIn("PRIVATE_CDN_", json.dumps(status))
            self.assertNotIn("PRIVATE_M3U_", json.dumps(status))

        # Cabinet 1 fails. Its own viewers 2 and 3 remain on their home
        # accounts, while viewer 1 can move to one of the ready backups.
        first = self.registry.resolve(tokens[1])[0].active[ids[1]]
        with first.gateway.lock:
            first.gateway.last_progress -= 90
            first.gateway.last_segment_download -= 90
        muxes[1].last_switch -= 25
        muxes[1].last_progress -= 30
        with self.request(tokens[1], f"channel/{ids[1]}/index.m3u8") as response:
            self.assertEqual(response.status, 200)
        self.assertIn(muxes[1].source_slot, (2, 3))
        self.assertEqual(muxes[2].source_slot, 2)
        self.assertEqual(muxes[3].source_slot, 3)
        telemetry.flush()
        switches = [e for e in query_incidents(telemetry.path)["events"]
                    if e["kind"] == "cdn_decision" and e["detail"] == "SOURCE_UNAVAILABLE"]
        self.assertEqual(len(switches), 1)
        switch = switches[0]
        self.assertEqual(switch["channel_id"], ids[1])
        self.assertEqual(switch["diagnostics"]["from_slot"], 1)
        self.assertEqual(switch["diagnostics"]["selected_slot"], muxes[1].source_slot)
        self.assertFalse(switch["diagnostics"]["sources"]["1"]["fresh"])
        # No alternative can contribute fresh video. Repeated polls log one decision.
        for slot in (2, 3):
            gw = self.registry.resolve(tokens[slot])[0].active[ids[slot]].gateway
            gw.last_segment_download -= 90
        muxes[1].last_switch -= 25
        muxes[1].last_progress -= 30
        for _ in range(3):
            self.registry.publish_failover(muxes[1], tokens[1])
        telemetry.flush()
        blocked = [e for e in query_incidents(telemetry.path)["events"]
                   if e["detail"] == "NO_READY_BACKUP"]
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]["diagnostics"]["sources"]["3"]["fresh"], False)
        self.assertNotIn("PRIVATE_", json.dumps(switches + blocked))
        # A third TV requesting a different token cannot retrieve segments
        # from someone else's virtual stream.
        self.assertIsNot(muxes[1], muxes[2])
        self.assertIsNot(muxes[2], muxes[3])
        self.assertNotIn("PRIVATE_", json.dumps(muxes[1].status()))

    def test_non_vf_channel_gets_virtual_hls_and_segments_over_original_tv_token(self):
        """All-channel path works even if only the home Edem account is active."""
        from collections import OrderedDict
        token = self.store.get(1)["token"]
        manager = self.registry.resolve(token)[0]
        cid = manager.order[1]  # Channel B, not the former VF pilot.
        mux, candidates = self.registry.failover_for(token, cid)
        self.assertEqual(mux.channel_name, "Channel B")
        self.assertEqual([slot for slot, _ in candidates], [1])
        gw = candidates[0][1].gateway
        with gw.lock:
            gw.cache = OrderedDict(
                (seq, (6.0, f"CHANNEL_B_{seq}".encode())) for seq in range(100, 106))
            gw.latest = 105
            gw.target = 6.0
            gw.last_progress = gw.last_segment_download = time.time()
            gw._fast_start_at = time.monotonic() - 2
        with self.request(token, f"channel/{cid}/index.m3u8") as response:
            manifest = response.read().decode()
        self.assertIn("#EXT-X-MEDIA-SEQUENCE:1", manifest)
        self.assertIn(f"/{token}/channel/{cid}/segment/{mux.generation}.1.ts", manifest)
        with self.request(token, f"channel/{cid}/segment/{mux.generation}.1.ts") as response:
            self.assertEqual(response.read(), b"CHANNEL_B_100")
        with self.request(token, "status") as response:
            report = json.load(response)["multi_cdn"][0]
        self.assertEqual(report["channel"], "Channel B")
        self.assertEqual(report["channel_id"], cid)
        self.assertEqual(report["selected_cabinet"], 1)

    def test_dedicated_cabin_can_switch_channels_without_waiting_for_old_stream(self):
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            profile, _ = self.store.update(
                2, "Вадим", "https://provider.example/private")
        manager = self.registry.resolve(profile["token"])[0]
        self.assertTrue(manager.prefer_owner_tuning)
        self.assertEqual(manager.max_streams, 1)
        first = manager.start(manager.order[0])
        self.assertIsNotNone(first)
        second = manager.start(manager.order[1])
        self.assertIsNotNone(second)
        self.assertTrue(first.gateway.stop.is_set())
        self.assertNotIn(manager.order[0], manager.active)
        self.assertIs(manager.active[manager.order[1]], second)

    def fetch_manifest(self, token, cid, player="living-room"):
        return self.fetch_tv_url(f"{self.base}/{token}/channel/{cid}/index.m3u8?device={player}")

    def fetch_tv_url(self, url):
        request = urllib.request.Request(url, headers={"User-Agent": "Identical TV"})
        try:
            with urllib.request.urlopen(request, timeout=4) as response:
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def wait_for_pending_manifest(self, manager, cid, response):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if response.done():
                self.fail(f"Manifest finished before warming: {response.result()}")
            with manager.lock:
                worker = manager.active.get(cid)
                if worker is not None and worker.pending_requests:
                    return worker
            time.sleep(0.01)
        self.fail("Manifest did not begin warming")

    def test_rapid_retune_supersedes_same_player_startup_with_one_slot(self):
        token = self.configure_backup(2, PLAYLIST + OTHER.split("\n", 1)[1])
        manager = self.registry.resolve(token)[0]
        manager.startup_wait = 3
        first, second, third = manager.order

        with ThreadPoolExecutor(max_workers=3) as requests:
            a = requests.submit(self.fetch_manifest, token, first)
            old = self.wait_for_pending_manifest(manager, first, a)
            b = requests.submit(self.fetch_manifest, token, second)
            interim = self.wait_for_pending_manifest(manager, second, b)
            c = requests.submit(self.fetch_manifest, token, third)
            newest = self.wait_for_pending_manifest(manager, third, c)
            self.fill_cache(newest, "latest")

            self.assertEqual(a.result(timeout=2)[0], 409)
            self.assertEqual(b.result(timeout=2)[0], 409)
            status, manifest = c.result(timeout=2)
            self.assertEqual(status, 200)
            self.assertIn(f"/channel/{third}/segment/", manifest)

        self.assertTrue(old.gateway.stop.is_set())
        self.assertTrue(interim.gateway.stop.is_set())
        self.assertEqual(list(manager.active), [third])
        self.assertEqual(manager.stream_limit_denials, 0)
        self.assertEqual(manager.warmup_timeouts, 0)

    def test_allocated_home_warming_does_not_hide_stable_reserve(self):
        for multi in (False, True):
            with self.subTest(multi=multi):
                tokens, managers = self.single_reserve_setup(multi)
                self.store.update(4, "Sergey", max_streams=1)
                self.registry.resolve(tokens[4])
                cid = managers[4].order[0]
                mux, sources = self.registry.failover_for(tokens[4], cid)
                slot, reserve = next((slot, worker) for slot, worker in sources if slot != 4)
                self.fill_cache(reserve, "fast")
                reserve.gateway.recent_segment_ratios.extend((0.3, 0.4, 0.5))
                self.assertEqual(self.fetch_manifest(tokens[4], cid)[0], 200)
                self.assertEqual(mux.source_slot, slot)
                self.fill_cache(dict(sources)[4], "home")
                self.assertEqual(self.fetch_manifest(tokens[4], cid)[0], 200)
                self.assertEqual(mux.source_slot, slot)

    def test_allocated_anonymous_retune_waits_for_own_permit_without_503(self):
        for multi in (False, True):
            with self.subTest(multi=multi):
                if multi:
                    (self.store.directory / "multi-output-1.enabled").touch()
                with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
                    main, _ = self.store.update(1, "Main", "https://provider.example/allocated", max_streams=1)
                    other, _ = self.store.update(4, "Sergey", "https://provider.example/allocated", max_streams=1)
                self.reopen_gateway()
                manager = self.registry.resolve(main["token"])[0]
                neighbor = self.registry.resolve(other["token"])[0]
                manager.startup_wait = 0.3
                first, second = manager.order
                blocked = threading.Event()
                release = threading.Event()
                self.addCleanup(release.set)

                def run(gateway):
                    if not blocked.is_set():
                        blocked.set()
                        release.wait(3)
                    else:
                        gateway.stop.wait(3)

                with patch("iptv_multi.Gateway.run", run):
                    old = manager.start(first)
                    self.assertTrue(blocked.wait(1))
                    self.fill_cache(old, "old")
                    self.fill_cache(neighbor.start(first), "neighbor")
                    url = lambda row, cid: f"{self.base}/{row['token']}/channel/{cid}/index.m3u8"
                    self.assertEqual(self.fetch_tv_url(url(main, first))[0], 200)
                    self.assertEqual(self.fetch_tv_url(url(other, first))[0], 200)
                    neighbor_worker = neighbor.active[first]
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        pending = pool.submit(self.fetch_tv_url, url(main, second))
                        try:
                            new = self.wait_for_pending_manifest(manager, second, pending)
                            time.sleep(0.45)
                            self.assertFalse(pending.done())
                            self.assertFalse(new.finished.is_set())
                            self.assertIsNone(new.upstream_started_at)
                            self.assertEqual(manager.session_slots.in_use, 2)
                            self.assertEqual(self.fetch_tv_url(url(other, first))[0], 200)
                        finally:
                            release.set()
                        self.assertTrue(old.finished.wait(1))
                        self.fill_cache(new, "new")
                        self.assertEqual(pending.result(timeout=2)[0], 200)
                    self.assertIs(neighbor.active[first], neighbor_worker)
                    self.assertFalse(neighbor_worker.gateway.stop.is_set())
                    self.assertEqual(manager.stream_limit_denials, 0)
                    self.assertEqual(manager.warmup_timeouts, 0)

    def test_pending_manifest_of_another_player_keeps_its_slot(self):
        token = self.configure_backup(2)
        manager = self.registry.resolve(token)[0]
        manager.startup_wait = 3
        first, second = manager.order

        with ThreadPoolExecutor(max_workers=1) as requests:
            a = requests.submit(self.fetch_manifest, token, first)
            owner = self.wait_for_pending_manifest(manager, first, a)
            self.assertEqual(self.fetch_manifest(token, second, "kitchen")[0], 503)
            self.assertFalse(owner.gateway.stop.is_set())
            self.fill_cache(owner, "owner")
            self.assertEqual(a.result(timeout=2)[0], 200)
        self.assertEqual(manager.stream_limit_denials, 1)

    def test_identical_legacy_signatures_cannot_cancel_an_inflight_warmup(self):
        token = self.configure_backup(2)
        manager = self.registry.resolve(token)[0]
        manager.startup_wait = 3
        first, second = manager.order
        first_url = f"{self.base}/{token}/channel/{first}/index.m3u8"
        second_url = f"{self.base}/{token}/channel/{second}/index.m3u8"
        with ThreadPoolExecutor(max_workers=1) as requests:
            pending = requests.submit(self.fetch_tv_url, first_url)
            owner = self.wait_for_pending_manifest(manager, first, pending)
            self.assertEqual(self.fetch_tv_url(second_url)[0], 503)
            self.assertFalse(owner.gateway.stop.is_set())
            self.fill_cache(owner, "owner")
            self.assertEqual(pending.result(timeout=2)[0], 200)

    def test_a_former_second_player_does_not_block_the_continuing_player(self):
        token = self.configure_backup(2)
        backup_token = self.configure_backup(3)
        manager = self.registry.resolve(token)[0]
        backup = self.registry.resolve(backup_token)[0]
        first, second = manager.order
        self.fill_cache(manager.start(first), "first")
        base = time.monotonic()
        elapsed = 0

        with patch("iptv_profile_gateway.time", SimpleNamespace(monotonic=lambda: base + elapsed)):
            self.assertEqual(self.fetch_manifest(token, first)[0], 200)
            self.assertEqual(self.fetch_manifest(token, first, "kitchen")[0], 200)
            self.assertEqual(self.fetch_manifest(token, second)[0], 503)
            elapsed = 35
            self.assertEqual(self.fetch_manifest(token, first)[0], 200)
            elapsed = 46
            self.fill_cache(backup.start(second), "reserve")
            self.assertEqual(self.fetch_manifest(token, second)[0], 200)

    def test_ready_backup_serves_manifest_and_segments_if_home_slot_is_busy(self):
        token = self.configure_backup(2)
        backup_token = self.configure_backup(3)
        manager = self.registry.resolve(token)[0]
        backup = self.registry.resolve(backup_token)[0]
        first, second = manager.order
        occupant = manager.start(first, pinned=True)
        self.fill_cache(backup.start(second), "reserve")

        status, manifest = self.fetch_manifest(token, second)
        self.assertEqual(status, 200)
        segment = next(line for line in manifest.splitlines() if line.startswith("/"))
        with urllib.request.urlopen(self.base + segment, timeout=3) as response:
            self.assertEqual(response.read(), b"reserve-3")
        self.assertIs(manager.active[first], occupant)
        self.assertFalse(occupant.gateway.stop.is_set())
        self.assertNotIn(second, manager.active)
        self.assertEqual(manager.stream_limit_denials, 0)

    def test_device_catalog_carries_identity_and_old_requests_cannot_retune(self):
        token = self.configure_backup(2)
        manager = self.registry.resolve(token)[0]
        manager.startup_wait = 3
        first, second = manager.order
        with self.request(token, "channels.m3u?device=living-room") as response:
            paths = [line for line in response.read().decode().splitlines() if line.startswith("https://")]
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(path.endswith("?device=living-room") for path in paths))
        self.fill_cache(manager.start(first), "first")
        first_url = f"{self.base}/{token}/channel/{first}/index.m3u8?device=living-room"
        with urllib.request.urlopen(first_url, timeout=3) as response:
            old_session = response.geturl()
        self.assertIn("&session=", old_session)
        self.assertEqual(self.fetch_tv_url(old_session.replace("device=living-room", "device=kitchen"))[0], 409)

        with ThreadPoolExecutor(max_workers=1) as requests:
            next_channel = requests.submit(self.fetch_manifest, token, second)
            newest = self.wait_for_pending_manifest(manager, second, next_channel)
            self.assertEqual(self.fetch_tv_url(old_session)[0], 409)
            self.fill_cache(newest, "second")
            self.assertEqual(next_channel.result(timeout=2)[0], 200)
        self.assertEqual(list(manager.active), [second])
        self.assertEqual(manager.stream_limit_denials, 0)
        with ThreadPoolExecutor(max_workers=1) as requests:
            reopen = requests.submit(self.fetch_tv_url, first_url)
            newest = self.wait_for_pending_manifest(manager, first, reopen)
            self.assertEqual(self.fetch_tv_url(old_session)[0], 409)
            self.fill_cache(newest, "reopened")
            self.assertEqual(reopen.result(timeout=2)[0], 200)
        self.assertEqual(list(manager.active), [first])

    def reopen_gateway(self):
        self.registry.close()
        self.registry = create_profile_registry(self.store, self.base_manager, self.legacy_token.read_text(),
                                        self.legacy_epg, dict(max_streams=2, startup_wait=3))
        self.server.RequestHandlerClass = make_multi_handler(
            self.base_manager, self.legacy_token.read_text(), profile_registry=self.registry)

    def test_corrupt_checkpoint_does_not_block_other_cabinets_or_a_new_selection(self):
        token = self.configure_backup(2)
        owner = self.registry.resolve(token)[0]
        channel = owner.order[0]
        self.fill_cache(owner.start(channel), "backup")
        with self.request(token, f"channel/{channel}/index.m3u8?device=tv") as response:
            saved_url = response.geturl()
        primary = self.store.get(1)["token"]
        primary_channel = self.base_manager.order[0]
        self.fill_cache(self.base_manager.start(primary_channel), "primary")
        launch = f"channel/{primary_channel}/index.m3u8?device=primary"
        with self.request(primary, launch) as response:
            lost_url = response.geturl()
        damaged = self.store.directory / "manifest-session-1.json"
        damaged.write_bytes(b'["truncated"')

        self.reopen_gateway()
        self.assertEqual(self.fetch_tv_url(lost_url)[0], 409)
        self.fill_cache(self.registry.resolve(token)[0].start(channel), "resumed")
        self.assertEqual(self.fetch_tv_url(saved_url)[0], 200)
        with self.request(primary, launch) as response:
            self.assertEqual(response.status, 200)
            self.assertNotEqual(response.geturl(), lost_url)
        self.assertEqual(ManifestCheckpoint.load(damaged).channel_id, primary_channel)

    def test_invalid_or_unreadable_manifest_checkpoint_is_ignored(self):
        path = Path(self.temp.name) / "checkpoint.json"
        channel = self.base_manager.order[0]
        key = "ab" * 32
        for data in (None, {}, [channel], [channel, None, 1025], [channel, "zz" * 32, 1025],
                     [channel, "ab", 1025], [None, key, 1025], [channel, key, "1025"],
                     [channel, key, True], [channel, key, -1]):
            with self.subTest(data=data):
                path.write_text(json.dumps(data), encoding="ascii")
                self.assertIsNone(ManifestCheckpoint.load(path))
        for payload in (b"\xff", b"[" * 5000):
            path.write_bytes(payload)
            self.assertIsNone(ManifestCheckpoint.load(path))
        self.assertIsNone(ManifestCheckpoint.load(path.parent))  # directory read raises OSError

    def test_redirected_manifest_resumes_after_idle_and_gateway_restart(self):
        token = self.configure_backup(2)
        manager = self.registry.resolve(token)[0]
        first, second = manager.order
        self.fill_cache(manager.start(first), "original")
        with self.request(token, f"channel/{first}/index.m3u8?device=tv") as response:
            obsolete = response.geturl()
        self.assertEqual(self.fetch_manifest(token, second, "tv")[0], 503)
        self.fill_cache(manager.active[second], "second")
        with self.request(token, f"channel/{second}/index.m3u8?device=tv") as response:
            current = response.geturl()
            old_manifest = response.read().decode()

        # Expire both the tuning and its cached video. The player only has its final URL.
        self.registry.failovers[2, second].last_request -= 90
        self.fill_cache(manager.active[second], "after-idle")
        self.assertEqual(self.fetch_tv_url(obsolete)[0], 409)
        status, resumed = self.fetch_tv_url(current)
        self.assertEqual(status, 200)

        # A new registry and HTTP handler share only the on-disk profile directory.
        self.reopen_gateway()
        manager = self.registry.resolve(token)[0]
        self.assertEqual(self.fetch_tv_url(obsolete)[0], 409)
        self.assertEqual(self.fetch_tv_url(current.replace("device=tv", "device=other"))[0], 409)
        self.assertFalse(manager.active)
        with ThreadPoolExecutor(max_workers=1) as requests:
            pending = requests.submit(self.fetch_tv_url, current)
            worker = self.wait_for_pending_manifest(manager, second, pending)
            self.fill_cache(worker, "after-restart")
            status, recovered = pending.result(timeout=2)
        self.assertEqual(status, 200)

        def window(manifest):
            start = int(next(line.split(":")[1] for line in manifest.splitlines()
                             if line.startswith("#EXT-X-MEDIA-SEQUENCE:")))
            return range(start, start + manifest.count("#EXTINF:"))

        self.assertGreater(window(resumed).start, window(old_manifest)[-1])
        self.assertGreater(window(recovered).start, window(resumed)[-1])
        segment = next(line for line in recovered.splitlines() if line.endswith(".ts"))
        with urllib.request.urlopen(self.base + segment, timeout=3) as response:
            self.assertTrue(response.read())

    def test_disabling_multicdn_allows_the_native_launch_of_an_old_channel(self):
        token = self.configure_backup(2)
        manager = self.registry.resolve(token)[0]
        first, second = manager.order
        self.fill_cache(manager.start(first), "first")
        self.assertEqual(self.fetch_manifest(token, first)[0], 200)
        self.assertEqual(self.fetch_manifest(token, second)[0], 503)

        (self.store.directory / "multicdn.disabled").touch()
        status, message = self.fetch_manifest(token, first)
        self.assertEqual(status, 503)
        self.assertIn("Buffer warming up", message)
        self.assertEqual(list(manager.active), [first])

    def test_owner_can_reclaim_standby_after_guest_switches_away(self):
        primary = self.store.get(1)["token"]
        guest = self.configure_backup(2)
        owner = self.configure_backup(3, PLAYLIST + OTHER.split("\n", 1)[1])
        manager = self.registry.resolve(owner)[0]
        first, second, third = manager.order
        mux, sources = self.registry.failover_for(guest, first)
        workers = dict(sources)
        borrowed = workers[3]
        self.fill_cache(borrowed, "borrowed")
        guest_url = f"{self.base}/{guest}/channel/{first}/index.m3u8"
        with urllib.request.urlopen(guest_url, timeout=3) as response:
            original = response.read().decode()
        self.assertEqual(mux.source_slot, 3)
        cached_segment = next(line for line in original.splitlines() if line.endswith(".ts"))
        self.assertEqual(json.loads(manager.status())["active_streams"], 0)
        self.assertTrue(borrowed.standby)

        self.fill_cache(workers[2], "guest-home")
        self.fill_cache(workers[1], "primary-home")
        self.assertEqual(self.fetch_manifest(primary, first)[0], 200)
        # A serving guest may not be evicted merely because its home recovers.
        self.assertEqual(self.fetch_tv_url(guest_url)[0], 200)
        self.assertEqual(mux.source_slot, 3)
        # Only a real source failure permits a switch. Then the no-longer
        # selected standby can be reclaimed without interrupting playback.
        borrowed.gateway.last_segment_download -= 90
        mux.last_switch -= 25
        mux.last_progress -= 30
        self.assertEqual(self.fetch_tv_url(guest_url)[0], 200)
        self.assertEqual(mux.source_slot, 2)
        manager.startup_wait = 3

        for cid in (second, third, second):
            with ThreadPoolExecutor(max_workers=1) as requests:
                # MSX clients can open the original URL without a device parameter.
                url = f"{self.base}/{owner}/channel/{cid}/index.m3u8"
                pending = requests.submit(self.fetch_tv_url, url)
                worker = self.wait_for_pending_manifest(manager, cid, pending)
                self.fill_cache(worker, "owner")
                status, manifest = pending.result(timeout=2)
            self.assertEqual(status, 200)
            segment = next(line for line in manifest.splitlines() if line.endswith(".ts"))
            with urllib.request.urlopen(self.base + segment, timeout=3) as response:
                self.assertTrue(response.read().startswith(b"owner"))
            self.assertEqual(list(manager.active), [cid])
            self.assertEqual(worker.pending_requests, 0)

        self.assertTrue(borrowed.gateway.stop.is_set())
        self.assertEqual(manager.stream_limit_denials, 0)
        with urllib.request.urlopen(self.base + cached_segment, timeout=3) as response:
            self.assertTrue(response.read().startswith(b"borrowed"))
        status, manifest = self.fetch_tv_url(guest_url)
        self.assertEqual(status, 200)
        self.assertEqual(mux.source_slot, 2)
        self.assertIn("#EXT-X-DISCONTINUITY", manifest)
        segment = [line for line in manifest.splitlines() if line.endswith(".ts")][-1]
        with urllib.request.urlopen(self.base + segment, timeout=3) as response:
            self.assertTrue(response.read().startswith(b"guest-home"))
        self.assertEqual(self.fetch_manifest(primary, first)[0], 200)
        self.assertEqual(self.registry.existing_failover(primary, first).source_slot, 1)

    def test_retune_preserves_a_home_worker_serving_another_cabinet(self):
        token = self.configure_backup(2)
        backup_token = self.configure_backup(3)
        primary = self.store.get(1)["token"]
        manager = self.registry.resolve(token)[0]
        backup = self.registry.resolve(backup_token)[0]
        first, second = manager.order
        old = manager.start(first)
        self.fill_cache(old, "shared")

        self.assertEqual(self.fetch_manifest(token, first)[0], 200)
        self.assertEqual(self.fetch_manifest(primary, first)[0], 200)
        self.assertEqual(self.registry.existing_failover(primary, first).source_slot, 2)
        self.fill_cache(backup.start(second), "reserve")

        self.assertEqual(self.fetch_manifest(token, second)[0], 200)
        self.assertEqual(self.registry.existing_failover(token, second).source_slot, 3)
        self.assertIs(manager.active[first], old)
        self.assertFalse(old.gateway.stop.is_set())

        # A viewer on another cabinet still renews the borrowed worker even
        # after the home TV has switched away from it.
        with manager.lock:
            old.accessed -= manager.idle_seconds + 1
        self.assertEqual(self.fetch_manifest(primary, first)[0], 200)
        manager.sweep()
        self.assertIs(manager.active.get(first), old)
        self.assertEqual(self.registry.existing_failover(primary, first).source_slot, 2)

    def test_unadvanced_reserve_does_not_replace_a_playing_channel(self):
        token = self.configure_backup(2, PLAYLIST + OTHER.split("\n", 1)[1])
        manager = self.registry.resolve(token)[0]
        first, second, pinned = manager.order
        manager.start(pinned, pinned=True)
        self.fill_cache(self.base_manager.start(first), "first")
        self.fill_cache(self.base_manager.start(second), "second")

        self.assertEqual(self.fetch_manifest(token, first)[0], 200)
        self.assertEqual(self.fetch_manifest(token, second)[0], 200)
        self.assertEqual(self.fetch_manifest(token, first)[0], 503)
        self.assertEqual(self.registry.tunings[2].mux.channel_id, second)
        self.assertEqual(self.fetch_manifest(token, second)[0], 200)

    def test_reserve_cache_reset_during_retune_keeps_the_playing_channel(self):
        token = self.configure_backup(2, PLAYLIST + OTHER.split("\n", 1)[1])
        manager = self.registry.resolve(token)[0]
        first, second, pinned = manager.order
        manager.start(pinned, pinned=True)
        self.fill_cache(self.base_manager.start(first), "playing")
        reserve = self.base_manager.start(second)
        self.fill_cache(reserve, "reserve")
        self.assertEqual(self.fetch_manifest(token, first)[0], 200)

        candidates = self.registry._reserves

        def reset_cache_after_discovery(*args, **kwargs):
            result = candidates(*args, **kwargs)
            with reserve.gateway.lock:
                reserve.gateway.cache.clear()
                reserve.gateway.cache_epoch += 1
            return result

        with patch.object(self.registry, "_reserves", side_effect=reset_cache_after_discovery):
            self.assertEqual(self.fetch_manifest(token, second)[0], 503)
        self.assertEqual(self.registry.tunings[2].mux.channel_id, first)
        self.assertEqual(self.fetch_manifest(token, first)[0], 200)

    def test_guest_keeps_playing_a_worker_after_the_home_tuning_expired(self):
        token = self.configure_backup(2)
        primary = self.store.get(1)["token"]
        manager = self.registry.resolve(token)[0]
        first = manager.order[0]
        old = manager.start(first)
        self.fill_cache(old, "shared")
        self.assertEqual(self.fetch_manifest(token, first)[0], 200)
        with self.registry.lock:
            self.registry.tunings[2].mux.last_request -= 46

        self.assertEqual(self.fetch_manifest(primary, first)[0], 200)
        self.assertNotIn(2, self.registry.tunings)
        self.assertEqual(self.registry.existing_failover(primary, first).source_slot, 2)
        with manager.lock:
            old.accessed -= manager.idle_seconds + 1
        self.assertEqual(self.fetch_manifest(primary, first)[0], 200)
        manager.sweep()
        self.assertIs(manager.active.get(first), old)

    def test_every_channel_is_eligible_and_uses_matching_backup_only(self):
        """A movie, news and UHD channel are equal citizens of failover."""
        primary = ("#EXTM3U\n"
                   "#EXTINF:-1,Первый канал UHD\nhttps://cdn1.example/uhd\n"
                   "#EXTINF:-1,Кинокомедия HD\nhttps://cdn1.example/movies\n"
                   "#EXTINF:-1,Channel Not Shared\nhttps://cdn1.example/unique\n")
        second = ("#EXTM3U\n"
                  "#EXTINF:-1,Первый канал UHD\nhttps://cdn2.example/uhd\n"
                  "#EXTINF:-1,Кинокомедия HD\nhttps://cdn2.example/movies\n"
                  "#EXTINF:-1,Channel Not Shared (not same show)\nhttps://cdn2.example/unique\n")
        third = ("#EXTM3U\n"
                 "#EXTINF:-1,Первый канал UHD\nhttps://cdn3.example/uhd\n"
                 "#EXTINF:-1,Кинокомедия HD (SD)\nhttps://cdn3.example/movies\n")
        for slot, playlist in enumerate((primary, second, third), start=1):
            with patch("iptv_profiles.download_playlist", return_value=playlist):
                self.store.update(slot, f"TV {slot}", f"https://provider.example/account{slot}")
        token = self.store.get(1)["token"]
        manager = self.registry.resolve(token)[0]
        by_name = {channel.name: channel.id for channel in manager.channels.values()}

        # All channels, not just VF, receive a private virtual HLS timeline.
        for name, slots in (("Первый канал UHD", [1, 2, 3]), ("Кинокомедия HD", [1, 2]),
                            ("Channel Not Shared", [1])):
            cid = by_name[name]
            mux, candidate_streams = self.registry.failover_for(token, cid)
            self.assertEqual(mux.channel_name, name)
            self.assertEqual(mux.channel_id, cid)
            self.assertEqual(mux.home_slot, 1)
            self.assertEqual([slot for slot, _ in candidate_streams], slots)
            self.assertTrue(all(worker.channel.name == name for _, worker in candidate_streams))
        # No upstream URL leaves the status interface.
        with self.request(token, "status") as response:
            data = json.load(response)
        self.assertEqual({row["channel"] for row in data["multi_cdn"]},
                         {"Первый канал UHD", "Кинокомедия HD", "Channel Not Shared"})
        self.assertNotIn("cdn1.example", json.dumps(data))

    def test_duplicate_names_with_different_groups_never_select_random_backup(self):
        from iptv_multi import channels_from_entries
        source = channels_from_entries([
            ("Кино", "HD", "https://example.org/1"),
            ("Кино", "SD", "https://example.org/2"),
        ])
        target = source[0]
        ambiguous = channels_from_entries([
            ("Кино", "Other", "https://example.org/3"),
            ("Кино", "Other", "https://example.org/4"),
        ])
        owner = MultiGateway(source, self.legacy)
        backup = MultiGateway(ambiguous, self.legacy)
        self.assertIsNone(self.registry._matching_channel_id(owner, backup, target))
        self.assertEqual(self.registry._matching_channel_id(owner, owner, target), target.id)

    def configure_backup(self, slot, playlist=PLAYLIST):
        with patch("iptv_profiles.download_playlist", return_value=playlist):
            row, _ = self.store.update(slot, f"TV {slot}", f"https://provider.example/{slot}")
        self.registry.resolve(row["token"])
        return row["token"]

    @staticmethod
    def fill_cache(worker, prefix):
        gw = worker.gateway
        with gw.lock:
            gw.cache.clear()
            for seq in range(6):
                gw.cache[seq] = (6.0, f"{prefix}-{seq}".encode())
            gw.latest = 5
            gw.delay = gw.startup_reserve = 0
            gw.last_progress = gw.last_segment_download = time.time()
            gw._fast_start_at = 0

    def test_existing_three_cabinets_migrate_without_changing_tokens_or_settings(self):
        self.configure_backup(2)
        self.configure_backup(3, OTHER)
        original = json.loads(self.store.path.read_text())
        original["profiles"] = original["profiles"][:3]
        data = json.dumps(original, ensure_ascii=False).encode()
        self.store.path.write_bytes(data)
        snapshots = {slot: self.store.snapshot_path(slot).read_bytes() for slot in (2, 3)}
        migrated = ProfileStore(self.store.directory, self.legacy,
                                self.legacy_epg, self.legacy_token)
        self.assertEqual(migrated.all()[:3], original["profiles"])
        self.assertEqual(migrated.monitor_token, original["monitor_token"])
        backup = self.store.directory / "profiles.pre-cabinet-4.json"
        self.assertEqual(backup.read_bytes(), data)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        fourth = migrated.get(4)
        self.assertNotIn(fourth["token"], {row["token"] for row in original["profiles"]})
        self.assertFalse(migrated.configured(fourth))
        for slot, previous in snapshots.items():
            self.assertEqual(migrated.snapshot_path(slot).read_bytes(), previous)
        reopened = ProfileStore(self.store.directory, self.legacy,
                                self.legacy_epg, self.legacy_token)
        self.assertEqual(reopened.all(), migrated.all())
        self.assertEqual(backup.read_bytes(), data)

    def check_fourth_isolation(self):
        fourth = self.configure_backup(4)
        primary = self.store.get(1)["token"]
        backup = self.configure_backup(2)
        cid = self.base_manager.order[0]
        owner = self.registry.resolve(fourth)[0]
        first_mux, first_workers = self.registry.failover_for(primary, cid)
        self.assertNotIn(4, dict(first_workers))
        self.assertEqual(len(owner.active), 0)
        self.fill_cache(dict(first_workers)[1], "parents")
        self.assertEqual(self.fetch_manifest(primary, cid)[0], 200)
        fourth_mux, fourth_workers = self.registry.failover_for(fourth, cid)
        self.assertEqual([slot for slot, _ in fourth_workers], [4])
        self.fill_cache(dict(fourth_workers)[4], "mine")
        code, manifest = self.fetch_manifest(fourth, cid)
        self.assertEqual(code, 200)
        segment = next(line for line in manifest.splitlines() if line.startswith("/"))
        with urllib.request.urlopen(self.base + segment, timeout=3) as response:
            self.assertTrue(response.read().startswith(b"mine-"))
        self.assertEqual(fourth_mux.source_slot, 4)
        self.assertIs(self.registry.existing_failover(primary, cid), first_mux)
        self.assertEqual(self.fetch_manifest(primary, cid)[0], 200)
        self.assertFalse(dict(first_workers)[1].gateway.stop.is_set())
        self.assertEqual(owner.telemetry_channel_id(cid), "p4:" + cid)
        with self.request(fourth, "channels.m3u") as response:
            playlist = response.read().decode()
        self.assertIn(fourth, playlist)
        self.assertNotIn(primary, playlist)
        self.assertNotIn(backup, playlist)
        status = self.admin_state().gateway_status()
        self.assertTrue(any(x["profile_slot"] == 4 for x in status["streams"]))
        self.assertTrue(any(x["home_cabinet"] == 4 and x["selected_cabinet"] == 4
                            for x in status["multi_cdn"]))

    def test_fourth_cabinet_has_independent_playback_and_no_cross_cabinet_mirrors(self):
        self.check_fourth_isolation()

    def test_fourth_cabinet_isolated_with_primary_multi_output_enabled(self):
        self.enable_primary_multi_output()
        self.check_fourth_isolation()

    def single_reserve_setup(self, multi=False):
        (self.store.directory / "single-reserve.enabled").touch()
        (self.store.directory / "two-streams-per-cabinet.enabled").touch()
        if multi:
            (self.store.directory / "multi-output-1.enabled").touch()
        self.reopen_gateway()
        tokens = {slot: self.configure_backup(slot) for slot in (1, 2, 3, 4)}
        managers = {slot: self.registry.resolve(token)[0] for slot, token in tokens.items()}
        return tokens, managers

    def adaptive_setup(self, multi=False):
        (self.store.directory / "adaptive-cdn.enabled").touch()
        tokens, managers = self.single_reserve_setup(multi)
        for slot in tokens:
            self.store.update(slot, f"TV {slot}", max_streams=1)
            self.registry.resolve(tokens[slot])
        return tokens, managers

    def check_adaptive_seven_slots_and_legacy_retune(self, multi):
        tokens, managers = self.adaptive_setup(multi)
        tokens[5] = self.configure_backup(5)
        managers[5] = self.registry.resolve(tokens[5])[0]
        for slot, limit in ((1, 1), (2, 2), (3, 2), (4, 1), (5, 1)):
            self.store.update(slot, self.store.get(slot)["name"], max_streams=limit)
            self.registry.resolve(tokens[slot])
        self.assertEqual(sum(m.session_slots.limit for m in managers.values()), 7)
        owner = managers[1]
        first, second = owner.order
        legacy = ("127.0.0.1", "first-UA")
        mux, sources = self.registry.failover_for(tokens[1], first, player=legacy)
        self.assertEqual(len(sources), 3)
        for _, worker in sources:
            self.fill_cache(worker, "old")
        self.assertIsNotNone(self.registry.publish_failover(mux, tokens[1], player=legacy))
        # One logical output: a changed anonymous signature during a retune
        # must not reject the selection before scanning physical capacity.
        next_mux, new_sources = self.registry.failover_for(
            tokens[1], second, player=("127.0.0.1", "second-UA"))
        self.assertIsNotNone(next_mux)
        self.assertNotEqual(next_mux, mux)
        self.assertTrue(new_sources)
        for _, worker in new_sources:
            self.fill_cache(worker, "new")
        self.assertIsNotNone(self.registry.publish_failover(next_mux, tokens[1]))
        tuning = next(t for t in self.registry.tunings.values() if t.mux is next_mux)
        stale = self.registry.begin_manifest(tokens[1], first, legacy)
        self.assertTrue(stale.superseded)
        self.assertFalse(tuning.ended.is_set())
        self.assertIsNotNone(self.registry.publish_failover(next_mux, tokens[1]))
        pool = self.registry.adaptive_pool.snapshot(1, owner, owner.channels[second], tuning)
        self.assertEqual(pool["pool_capacity"], 7)
        self.assertEqual(set(pool["pool_slots"]), set("12345"))
        # Explicit independent devices must not be silently evicted.
        tuning.note_player("known-tv", time.monotonic())
        denial = {}
        denied, _ = self.registry.failover_for(tokens[1], first, player="different-tv", denial=denial)
        self.assertIsNone(denied)
        self.assertEqual(denial["admission_reason"], "LOGICAL_OUTPUT_LIMIT")
        self.assertEqual(denial["pool_capacity"], 7)
        self.assertFalse(next_mux.source_stream.gateway.stop.is_set())

    def test_adaptive_seven_slots_legacy_retune_default(self):
        self.check_adaptive_seven_slots_and_legacy_retune(False)

    def test_adaptive_seven_slots_legacy_retune_multi_output(self):
        self.check_adaptive_seven_slots_and_legacy_retune(True)

    def test_adaptive_scans_last_cabinets_before_rejecting(self):
        tokens, managers = self.adaptive_setup(True)
        tokens[5] = self.configure_backup(5)
        managers[5] = self.registry.resolve(tokens[5])[0]
        first, second = managers[1].order
        for slot in (1, 2, 3):
            worker = managers[slot].start(first, pinned=True)
            self.assertIsNotNone(worker)
        mux, sources = self.registry.failover_for(tokens[1], second, player="parents")
        self.assertIsNotNone(mux)
        self.assertEqual(set(dict(sources)), {4, 5})
        for _, worker in sources:
            self.fill_cache(worker, "free")
        self.assertEqual(self.fetch_manifest(tokens[1], second, "parents")[0], 200)

    def check_adaptive_shared_drain_wait(self, multi, expire=False):
        from iptv_profiles import atomic_private_write
        atomic_private_write(self.store.directory / "shared-subscriptions.json", "[[1, 4]]")
        (self.store.directory / "adaptive-cdn.enabled").touch()
        if multi:
            (self.store.directory / "multi-output-1.enabled").touch()
        first_only = "\n".join(PLAYLIST.splitlines()[:3]) + "\n"
        with patch("iptv_profiles.download_playlist", side_effect=[PLAYLIST, first_only]):
            main, _ = self.store.update(1, "Parents", "https://provider.example/main", max_streams=1)
            alias, _ = self.store.update(4, "Alias", "https://provider.example/alias", max_streams=1)
        with patch("iptv_profiles.download_playlist", return_value=first_only):
            viewer, _ = self.store.update(2, "Viewer", "https://provider.example/two", max_streams=1)
            self.store.update(3, "Spare", "https://provider.example/three", max_streams=1)
        self.reopen_gateway()
        owner = self.registry.resolve(main["token"])[0]
        neighbor = self.registry.resolve(alias["token"])[0]
        owner.startup_wait = 0.3
        if expire:
            owner.timeout = 0.1
            owner.telemetry = Mock()
            owner.telemetry.viewer.return_value = "viewer"

        first, second = owner.order
        blocked, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def run(gateway):
            if not blocked.is_set():
                blocked.set()
                release.wait(3)
            else:
                gateway.stop.wait(3)

        with patch("iptv_multi.Gateway.run", run):
            old = neighbor.start(first, standby=True)
            self.assertIsNotNone(old)
            self.assertTrue(blocked.wait(1))
            self.registry._release_unused([(neighbor, old)])
            self.assertEqual(owner.session_slots.in_use, 1)
            url = f"{self.base}/{main['token']}/channel/{second}/index.m3u8"
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.fetch_tv_url, url)
                try:
                    deadline = time.monotonic() + 1
                    tuning = None
                    while time.monotonic() < deadline:
                        with self.registry.lock:
                            tuning = next(iter(self.registry.tunings.values()), None)
                            if tuning is not None and tuning.adaptive_waiting:
                                break
                        time.sleep(0.01)
                    self.assertIsNotNone(tuning)
                    self.assertTrue(tuning.adaptive_waiting)
                    self.assertFalse(pending.done())
                    time.sleep(0.4)
                    self.assertFalse(pending.done())
                    self.assertEqual(owner.session_slots.in_use, 1)
                    self.assertNotIn(second, owner.active)
                    if expire:
                        status, body = pending.result(timeout=2)
                        self.assertEqual(status, 503)
                        self.assertIn("capacity", body)
                        self.assertEqual(owner.stream_limit_denials, 1)
                        self.assertEqual(owner.warmup_timeouts, 0)
                        event = next(c for c in owner.telemetry.incident.call_args_list
                                     if c.args[1] == "client_error")
                        self.assertEqual(event.args[2], "HTTP_503_POOL_ADMISSION_TIMEOUT")
                        self.assertEqual(event.kwargs["diagnostics"]["pool_slots"]["1"]["state"], "DRAINING")
                        return
                    # Slot 3 cannot serve the waiting channel. It must still be
                    # usable to replenish an unrelated viewer's reserve.
                    self.registry.failover_for(viewer["token"], first, player="viewer")
                    with self.registry.lock:
                        other = next(t for t in self.registry.tunings.values() if t.mux.home_slot == 2)
                        self.registry.adaptive_pool._drop(other, 3, "WORKER_STOPPED")
                        self.registry.adaptive_pool.refresh(other, time.monotonic())
                        self.assertIn(3, other.sources)
                    release.set()
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        with owner.lock:
                            worker = owner.active.get(second)
                            if worker is not None:
                                self.fill_cache(worker, "next")
                                break
                        time.sleep(0.005)
                    else:
                        self.fail("Released shared permit was not admitted")
                    status, manifest = pending.result(timeout=2)
                    self.assertEqual(status, 200)
                    self.assertIn(f"/channel/{second}/segment/", manifest)
                    self.assertLessEqual(owner.session_slots.in_use, owner.session_slots.limit)
                finally:
                    release.set()

    def test_adaptive_shared_drain_wait_default(self):
        self.check_adaptive_shared_drain_wait(False)

    def test_adaptive_shared_drain_wait_multi_output(self):
        self.check_adaptive_shared_drain_wait(True)

    def test_adaptive_admission_timeout(self):
        self.check_adaptive_shared_drain_wait(False, expire=True)

    def test_multi_output_adaptive_admission_timeout(self):
        self.check_adaptive_shared_drain_wait(True, expire=True)

    def check_adaptive_cold_probe_rotation(self, multi):
        tokens, managers = self.adaptive_setup(multi)
        # Reproduce production: cabinets 1 and 4 share one provider URL;
        # two other subscriptions hold two permits each, cabinet 5 holds one.
        with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
            self.store.update(4, "Alias", self.store.get(1)["source_url"], max_streams=1)
        managers[4] = self.registry.resolve(tokens[4])[0]
        tokens[5] = self.configure_backup(5)
        managers[5] = self.registry.resolve(tokens[5])[0]
        for slot in (2, 3):
            self.store.update(slot, self.store.get(slot)["name"], max_streams=2)
            self.registry.resolve(tokens[slot])
        owner = managers[1]
        admin = self.admin_state()
        admin.telemetry_db = Path(self.temp.name) / "rotations.db"
        owner.telemetry = Telemetry(admin.telemetry_db)
        self.addCleanup(owner.telemetry.close)
        owner.startup_wait = 18
        cid = owner.order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        self.assertEqual(set(dict(candidates)), {1, 2, 3})
        self.assertIs(managers[1].session_slots, managers[4].session_slots)
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        initial = dict(candidates)
        old = initial[1]
        # An empty old probe and two still progressing (not yet ready) probes.
        now = time.monotonic()
        old.upstream_started_at = now - 20
        for slot in (2, 3):
            initial[slot].upstream_started_at = now - 20
            with initial[slot].gateway.lock:
                initial[slot].gateway.cache[0] = (6.0, b"partial")
                initial[slot].gateway.latest = 0
                initial[slot].gateway.last_segment_download = time.time()
        # Keep the old physical request counted until it finishes.
        # The later, healthy alternative must not take a fourth permit.
        with self.registry.lock, patch.object(old.finished, "is_set", return_value=False):
            self.registry.adaptive_pool.playlist(tuning, tokens[1], now)
            self.assertNotIn(5, tuning.sources)
            self.assertTrue(tuning.adaptive_rotation_delayed)
        self.assertTrue(old.gateway.stop.is_set())
        self.assertFalse(initial[2].gateway.stop.is_set())
        self.assertFalse(initial[3].gateway.stop.is_set())
        self.assertEqual(tuning.adaptive_startup_rotations, 1)
        owner.telemetry.flush()
        exported = admin.incident_csv(kind="cdn_probe_rotated").decode("utf-8-sig")
        row, = csv.DictReader(io.StringIO(exported))
        self.assertEqual(row["event"], "cdn_probe_rotated")
        self.assertEqual(row["cabinet_slot"], "1")
        diagnostics = json.loads(row["diagnostics_json"])
        self.assertEqual(diagnostics["from_cabinet"], 1)
        self.assertEqual(diagnostics["available_replacements"], [5])
        self.assertTrue(old.finished.wait(1))
        with self.registry.lock:
            self.registry.adaptive_pool.playlist(tuning, tokens[1], time.monotonic())
        self.assertEqual(set(tuning.sources), {2, 3, 5})
        self.assertNotIn(4, tuning.sources)
        self.assertEqual(len(tuning.adaptive_startup_draining), 0)
        winner = tuning.sources[5][1]
        # An original probe admitted late cannot start the replacement clock.
        tuning.adaptive_rotation_upstream_at = None
        initial[2].upstream_started_at = now + .01
        winner.upstream_started_at = now + .02
        self.fill_cache(winner, "winner")
        raw = self.registry.publish_failover(mux, tokens[1], player="parents")
        self.assertIsNotNone(raw)
        self.assertIs(mux.source_stream, winner)
        self.assertEqual(tuning.adaptive_rotation_upstream_at, now + .02)
        first_window = {s.number: s.content for s in mux.history}
        for slot, (_, worker) in tuning.sources.items():
            if slot != 5:
                self.fill_cache(worker, "faster")
        # A faster reserve appearing after the first manifest must not cause
        # a source switch or alter previously delivered virtual segment bytes.
        mux.last_switch -= 30
        self.assertIsNotNone(self.registry.publish_failover(mux, tokens[1], player="parents"))
        self.assertIs(mux.source_stream, winner)
        self.assertEqual(mux.switches, 0)
        self.assertEqual({s.number: s.content for s in mux.history}, first_window)
        self.assertFalse(winner.gateway.stop.is_set())
        self.assertEqual(tuning.adaptive_startup_rotations, 1)
        self.assertTrue(all(m.session_slots.in_use <= m.session_slots.limit
                            for m in managers.values()))

    @staticmethod
    def mark_manifest_rejection(worker, code, count=2):
        gw = worker.gateway
        label = "MANIFEST_HTTP_" + str(code)
        with gw.lock:
            gw.manifest_failure_streak = count
            gw.last_error = label
            gw.recent_upstream_failures.clear()
            for _ in range(count):
                gw.recent_upstream_failures.append({"type": label})

    def check_rejected_cold_probe_rotates_early(self, code):
        tokens, managers = self.adaptive_setup()
        owner = managers[1]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="viewer")
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        pool = self.registry.adaptive_pool
        workers = dict(candidates)
        failed = workers[2]
        now = time.monotonic()
        for worker in workers.values():
            worker.upstream_started_at = now - 1
        with self.registry.lock:
            self.mark_manifest_rejection(failed, code, count=1)
            pool._rotate_cold_probe(tuning, now, set())
            self.assertIn(2, tuning.sources)
            self.mark_manifest_rejection(failed, code)
            with patch.object(pool, "snapshot", return_value={"pool_slots": {"4": {"state": "CHANNEL_IN_USE"}}}):
                pool._rotate_cold_probe(tuning, now, set())
            self.assertIn(2, tuning.sources)
            pool._rotate_cold_probe(tuning, now, set())
            self.assertNotIn(2, tuning.sources)
            self.assertGreater(tuning.reserve_retry_after[2], now)
            self.assertTrue(failed.gateway.stop.is_set())
            self.assertFalse(workers[1].gateway.stop.is_set())
            self.assertFalse(workers[3].gateway.stop.is_set())
        self.assertTrue(failed.finished.wait(2))
        with self.registry.lock:
            pool.refresh(tuning, time.monotonic())
            self.assertEqual(set(tuning.sources), {1, 3, 4})
            self.assertEqual(tuning.adaptive_startup_rotations, 1)

    def test_adaptive_repeated_401_rotates_empty_probe_early(self):
        self.check_rejected_cold_probe_rotates_early(401)

    def test_adaptive_repeated_404_rotates_empty_probe_early(self):
        self.check_rejected_cold_probe_rotates_early(404)

    def test_adaptive_rejected_reserve_keeps_selected_and_cached_video(self):
        tokens, managers = self.adaptive_setup()
        owner = managers[1]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="viewer")
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        pool = self.registry.adaptive_pool
        primary, rejected = (dict(candidates)[slot] for slot in (1, 2))
        now = time.monotonic()
        self.fill_cache(primary, "primary")
        mux.playlist(tokens[1], [(1, primary)], now=now, align_switch=True)
        before = mux.next_sequence
        with self.registry.lock:
            for slot in set(tuning.sources) - {1, 2}:
                worker = tuning.sources[slot][1]
                tuning.reserve_retry_after[slot] = now + 120
                pool._drop(tuning, slot, "PROBE_LOST")
                self.assertTrue(worker.finished.wait(2))
            tuning.adaptive_probe_until = now
            rejected.upstream_started_at = now - 2
            self.mark_manifest_rejection(primary, 404)
            self.mark_manifest_rejection(rejected, 401)
            with patch.object(pool, "snapshot", return_value={"pool_slots": {"4": {"state": "CHANNEL_IN_USE"}}}):
                self.assertFalse(pool._rotate_rejected_reserve(tuning, now))
            self.assertEqual(set(tuning.sources), {1, 2})
            # A reserve with buffered media must not be discarded by this fast path.
            with rejected.gateway.lock:
                rejected.gateway.cache[1] = (6.0, b"cached")
            self.assertFalse(pool._rotate_rejected_reserve(tuning, now))
            with rejected.gateway.lock:
                rejected.gateway.cache.clear()
            pool._probe_continuity_recovery(tuning, now)
            self.assertEqual(set(tuning.sources), {1, 4})
            self.assertIs(mux.source_stream, primary)
            self.assertEqual(mux.next_sequence, before)
            self.assertFalse(primary.gateway.stop.is_set())
            self.assertTrue(rejected.gateway.stop.is_set())
            self.assertGreater(tuning.reserve_retry_after[2], now)

    def check_rejected_probe_drop_excludes_concurrent_recovery(self, *, cold):
        tokens, managers = self.adaptive_setup()
        owner = managers[1]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="viewer")
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        pool = self.registry.adaptive_pool
        primary, rejected = (dict(candidates)[slot] for slot in (1, 2))
        now = time.monotonic()
        drop = pool._drop
        recovered = threading.Event()
        stopped = []

        def recover_if_unlocked():
            gw = rejected.gateway
            if gw.lock.acquire(blocking=False):
                try:
                    gw.last_error = None
                    gw.manifest_failure_streak = 0
                    gw.cache[1] = (6.0, b"recovered")
                    gw.last_segment_download = time.time()
                    recovered.set()
                finally:
                    gw.lock.release()

        def drop_with_competing_downloader(current, slot, reason):
            if slot == 2:
                downloader = threading.Thread(target=recover_if_unlocked)
                downloader.start()
                downloader.join(timeout=2)
                self.assertFalse(downloader.is_alive())
                stopped.append(reason)
            return drop(current, slot, reason)

        if not cold:
            self.fill_cache(primary, "primary")
            mux.playlist(tokens[1], [(1, primary)], now=now, align_switch=True)
        with self.registry.lock:
            if not cold:
                for slot in set(tuning.sources) - {1, 2}:
                    worker = tuning.sources[slot][1]
                    tuning.reserve_retry_after[slot] = now + 120
                    pool._drop(tuning, slot, "PROBE_LOST")
                    self.assertTrue(worker.finished.wait(2))
            rejected.upstream_started_at = now - 1
            self.mark_manifest_rejection(rejected, 401)
            with patch.object(pool, "_drop", side_effect=drop_with_competing_downloader):
                if cold:
                    pool._rotate_cold_probe(tuning, now, set())
                else:
                    self.assertTrue(pool._rotate_rejected_reserve(tuning, now))
            self.assertTrue(stopped, "The rejected worker must reach the drop path")
            self.assertFalse(recovered.is_set(), "Recovery must not interleave with stopping")
            self.assertTrue(rejected.gateway.stop.is_set())
            self.assertFalse(primary.gateway.stop.is_set())

    def test_adaptive_rejected_cold_probe_stop_is_atomic(self):
        self.check_rejected_probe_drop_excludes_concurrent_recovery(cold=True)

    def test_adaptive_rejected_warm_probe_stop_is_atomic(self):
        self.check_rejected_probe_drop_excludes_concurrent_recovery(cold=False)

    def test_adaptive_cold_probe_rotation_default(self):
        self.check_adaptive_cold_probe_rotation(False)

    def test_adaptive_cold_probe_rotation_multi_output(self):
        self.check_adaptive_cold_probe_rotation(True)

    def test_adaptive_cold_probe_kept_without_free_alternative(self):
        tokens, managers = self.adaptive_setup()
        cid = managers[1].order[0]
        managers[4].start(managers[4].order[1], pinned=True)
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        self.assertEqual(len(candidates), 3)
        tuning = self.registry.tunings[1]
        now = time.monotonic()
        for _, worker in candidates:
            worker.upstream_started_at = now - 20
        with self.registry.lock:
            self.registry.adaptive_pool.playlist(tuning, tokens[1], now)
        self.assertEqual(tuning.adaptive_startup_rotations, 0)
        self.assertTrue(all(not w.gateway.stop.is_set() for _, w in candidates))

    def test_adaptive_switch_aligns_identical_boundary_without_replay(self):
        from iptv_cdn_failover import FailoverMux
        tokens, managers = self.adaptive_setup()
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        main, backup = dict(candidates)[1], dict(candidates)[2]
        self.fill_cache(main, "same")
        self.assertIsNotNone(mux.playlist(tokens[1], [(1, main)], align_switch=True))
        anchor = mux.history[-1]
        # Deliberately different upstream sequence numbers. The last three
        # segments of the backup include an old duplicate followed by new video.
        gw = backup.gateway
        self.fill_cache(backup, "other")
        with gw.lock:
            gw.cache.clear()
            for i, payload in enumerate((b"old-a", b"old-b", anchor.content, b"new-a", b"new-b", b"new-c"), 100):
                gw.cache[i] = (anchor.duration, payload)
            gw.latest = 105
        now = time.monotonic()
        mux.last_progress = now - 100
        mux.last_switch = now - 100
        before = mux.next_sequence
        self.assertIsNotNone(mux.playlist(tokens[1], [(2, backup)], now=now, align_switch=True))
        self.assertIs(mux.source_stream, backup)
        appended = [s for s in mux.history if s.number >= before]
        self.assertEqual([s.content for s in appended], [b"new-a", b"new-b", b"new-c"])
        self.assertTrue(appended[0].discontinuity)
        self.assertEqual([s.number for s in appended], list(range(before, before + 3)))

    def test_adaptive_switch_bridges_cached_video_before_backup_manifest(self):
        tokens, managers = self.adaptive_setup()
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        main, backup = dict(candidates)[1], dict(candidates)[2]
        self.fill_cache(main, "original")
        # Pick an exact deadline across a binary clock boundary. Adding
        # six seconds then subtracting the old timestamp rounds below six.
        now = 2 ** 20 - 3 * 2 ** -33
        mux.playlist(tokens[1], [(1, main)], now=now - 1, align_switch=True)
        anchor = mux.history[-1]
        self.fill_cache(backup, "backup")
        gw = backup.gateway
        with gw.lock:
            gw.cache.clear()
            for seq in range(100, 121):
                gw.cache[seq] = (6, anchor.content if seq == 100 else str(seq).encode())
            gw.latest = 120
            self.assertEqual(gw.published(commit=False)[0][0], 113)
            missing = gw.cache.pop(107)
            self.assertEqual(mux._aligned_switch_window(gw, gw.published(commit=False)), [(101, 6)])
            gw.cache[107] = missing
            for seq in range(108, 121):
                gw.cache.move_to_end(seq)
        mux.last_progress = mux.last_switch = now - 100
        sequence = mux.next_sequence
        for seq in range(101, 114):
            if seq == 102:
                mux.playlist(tokens[1], [(2, backup)], now=now - 0.01, align_switch=True)
                self.assertIsNone(mux.segment_record(sequence))
            mux.playlist(tokens[1], [(2, backup)], now=now, align_switch=True)
            record = mux.segment_record(sequence)
            self.assertIsNotNone(record, f"Missing expected bridge segment {seq}")
            self.assertEqual(record.content, str(seq).encode())
            self.assertEqual(record.discontinuity, seq == 101)
            sequence += 1
            now += 6
        self.assertIs(mux.source_stream, backup)

    def test_adaptive_keeps_proven_reserve_over_faster_unaligned_candidate(self):
        tokens, managers = self.adaptive_setup()
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        primary, fast, aligned = (dict(candidates)[i] for i in (1, 2, 3))
        self.fill_cache(primary, "home")
        t = time.monotonic()
        mux.playlist(tokens[1], [(1, primary)], now=t, align_switch=True)
        anchor = mux.history[-1]
        self.fill_cache(fast, "unrelated")
        self.fill_cache(aligned, "continuation")
        with aligned.gateway.lock:
            aligned.gateway.cache[0] = (anchor.duration, anchor.content)
        tuning = next(tuning for tuning in self.registry.tunings.values() if tuning.mux is mux)
        pool = self.registry.adaptive_pool
        with self.registry.lock, patch.object(pool, "_quality", side_effect=lambda slot, w, h: (
                True, True, slot == 2)):  # Both are ready and stable; slot 2 is faster.
            tuning.adaptive_probe_until = t
            pool._settle(tuning, t)
        self.assertEqual(set(tuning.sources), {1, 3})
        self.assertIs(tuning.sources[3][1], aligned)
        self.assertFalse(aligned.gateway.stop.is_set())

    def test_adaptive_failover_preserves_segments_and_other_tv_over_http(self):
        tokens, managers = self.adaptive_setup(multi=True)
        self.store.update(1, "TV 1", max_streams=2)
        owner = self.registry.resolve(tokens[1])[0]
        first, second = owner.order
        east, east_workers = self.registry.failover_for(tokens[1], first, player="east")
        west, west_workers = self.registry.failover_for(tokens[1], second, player="west")
        main, reserve = dict(east_workers)[1], dict(east_workers)[2]
        other = dict(west_workers)[1]
        self.assertTrue(all(w.gateway.verify_sequence_restarts for w in (main, reserve, other)))
        self.fill_cache(main, "east")
        self.fill_cache(other, "west")
        first_status, first_manifest = self.fetch_manifest(tokens[1], first, "east")
        second_status, second_manifest = self.fetch_manifest(tokens[1], second, "west")
        self.assertEqual((first_status, second_status), (200, 200))
        self.assertIs(east.source_stream, main)
        self.assertIs(west.source_stream, other)
        before = east.next_sequence
        old_segment = next(row for row in first_manifest.splitlines() if row.startswith("/"))
        old_status, old_video = self.fetch_tv_url(self.base + old_segment)
        self.assertEqual(old_status, 200)
        self.assertTrue(old_video.startswith("east-"))
        self.fill_cache(reserve, "unrelated")
        now = time.monotonic()
        east.last_progress = east.last_switch = now - 20
        self.assertEqual(self.fetch_manifest(tokens[1], first, "east"), (200, first_manifest))
        self.assertEqual(east.next_sequence, before)
        self.assertIs(east.source_stream, main)
        anchor = east.history[-1]
        self.fill_cache(reserve, "after")
        with reserve.gateway.lock:
            reserve.gateway.cache[0] = (anchor.duration, anchor.content)
            reserve.gateway.recent_segment_ratios.extend([0.3, 0.4, 0.3])
        self.assertTrue(east._health(reserve)["stable"])
        self.assertFalse(east._health(reserve)["switch_ready"])
        def manifest_rows(manifest):
            return [row for row in manifest.splitlines() if row.startswith("/")]
        with ThreadPoolExecutor(max_workers=2) as requests:
            results = list(requests.map(lambda args: self.fetch_manifest(tokens[1], *args),
                                        [(first, "east"), (second, "west")]))
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[1][1], second_manifest)
        self.assertIs(west.source_stream, other)
        self.assertFalse(other.gateway.stop.is_set())
        self.assertIs(east.source_stream, reserve)
        self.assertEqual(manifest_rows(results[0][1])[:len(manifest_rows(first_manifest))],
                         manifest_rows(first_manifest))
        appended = [self.fetch_tv_url(self.base + row)
                    for row in manifest_rows(results[0][1])[len(manifest_rows(first_manifest)):]]
        self.assertEqual(appended, [(200, f"after-{n}") for n in range(1, 6)])
        self.assertEqual(self.fetch_tv_url(self.base + old_segment), (200, old_video))

    def test_adaptive_warms_independent_aligned_reserve_before_output_stalls(self):
        tokens, _ = self.adaptive_setup()
        owner = self.registry.resolve(tokens[1])[0]
        owner.telemetry = Mock()
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="viewer")
        primary, unrelated = (dict(candidates)[slot] for slot in (1, 2))
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        pool = self.registry.adaptive_pool
        t = time.monotonic()
        self.fill_cache(primary, "primary")
        self.fill_cache(unrelated, "unrelated")
        unrelated.upstream_started_at = t - 60
        mux.playlist(tokens[1], [(1, primary)], now=t, align_switch=True)
        before = mux.next_sequence
        with self.registry.lock:
            for slot in set(tuning.sources) - {1, 2}:
                worker = tuning.sources[slot][1]
                tuning.reserve_retry_after[slot] = t + 120
                pool._drop(tuning, slot, "PROBE_LOST")
                self.assertTrue(worker.finished.wait(timeout=2))
            tuning.adaptive_probe_until = t

            def poll(offset):
                # The primary still publishes on time; only its reserve is wrong.
                mux.last_progress = t + offset
                return pool.playlist(tuning, tokens[1], t + offset)

            poll(0)
            poll(24)
            self.assertEqual(set(tuning.sources), {1, 2})
            with patch.object(pool, "snapshot", return_value={
                    "pool_slots": {"4": {"state": "CHANNEL_IN_USE"}}}) as capacity:
                poll(25.1)
                poll(26)
                poll(29)
                self.assertEqual(capacity.call_count, 1)
            self.assertEqual(set(tuning.sources), {1, 2})
            self.assertFalse(unrelated.gateway.stop.is_set())
            poll(31)
            self.assertEqual(set(tuning.sources), {1, 4})
            self.assertIs(mux.source_stream, primary)
            self.assertEqual(mux.next_sequence, before)
            [probe] = [call for call in owner.telemetry.incident.call_args_list
                       if call.args[1] == "cdn_probe_rotated"]
            self.assertEqual(probe.args[2], "WARM_RESERVE_PROBE")
            warmed = tuning.sources[4][1]
            self.fill_cache(warmed, "exact-next")
            anchor = mux.history[-1]
            with warmed.gateway.lock:
                warmed.gateway.cache[0] = (anchor.duration, anchor.content)
            poll(32)
            self.assertTrue(mux.has_aligned_reserve(warmed))
            self.assertIs(mux.source_stream, primary)
            primary.gateway.last_progress = primary.gateway.last_segment_download = time.time() - 70
            mux.last_progress = t + 32
            pool.playlist(tuning, tokens[1], t + 55)
        self.assertIs(mux.source_stream, warmed)
        self.assertEqual([x.content for x in mux.history if x.number >= before],
                         [f"exact-next-{i}".encode() for i in range(1, 6)])

    def test_warm_reserve_keeps_sync_at_live_edge_before_next_fragment_exists(self):
        tokens, _ = self.adaptive_setup()
        owner = self.registry.resolve(tokens[1])[0]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="viewer")
        primary, reserve = (dict(candidates)[slot] for slot in (1, 2))
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        pool = self.registry.adaptive_pool
        t = time.monotonic()
        for worker in (primary, reserve):
            self.fill_cache(worker, "synced")
            worker.upstream_started_at = t - 60
        mux.playlist(tokens[1], [(1, primary)], now=t, align_switch=True)
        with self.registry.lock:
            for slot in set(tuning.sources) - {1, 2}:
                worker = tuning.sources[slot][1]
                tuning.reserve_retry_after[slot] = t + 120
                pool._drop(tuning, slot, "PROBE_LOST")
                self.assertTrue(worker.finished.wait(timeout=2))
            tuning.adaptive_probe_until = t
            for i in range(1, 17):
                seq = 5 + i
                # Sample the second half immediately after primary arrival:
                # matching reserve payload arrives slightly later in the cycle.
                for worker, latest in ((primary, seq), (reserve, seq if i <= 8 else seq - 1)):
                    with worker.gateway.lock:
                        worker.gateway.cache[latest] = (6., f"synced-{latest}".encode())
                        worker.gateway.latest = latest
                with patch("iptv_gateway.time.monotonic", return_value=t + 6.1 * i):
                    pool.playlist(tuning, tokens[1], t + 6.1 * i)
                    self.assertEqual(mux.history[-1].content, f"synced-{seq}".encode())
                    self.assertFalse(mux.has_aligned_reserve(reserve))
                    self.assertEqual(set(tuning.sources), {1, 2})
            self.assertFalse(reserve.gateway.stop.is_set())
            before = mux.next_sequence
            with reserve.gateway.lock:
                for seq in range(21, 25):
                    reserve.gateway.cache[seq] = (6., f"synced-{seq}".encode())
                reserve.gateway.latest = 24
            primary.gateway.last_progress = primary.gateway.last_segment_download = time.time() - 70
            with patch("iptv_gateway.time.monotonic", return_value=t + 120):
                pool.playlist(tuning, tokens[1], t + 120)
            self.assertIs(mux.source_stream, reserve)
            self.assertEqual(mux.segment_record(before).content, b"synced-22")

    def test_warm_reserve_leaves_a_second_viewers_playing_source_alone(self):
        tokens, _ = self.adaptive_setup()
        owner = self.registry.resolve(tokens[1])[0]
        other_owner = self.registry.resolve(tokens[4])[0]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="first")
        primary, unrelated = (dict(candidates)[slot] for slot in (1, 2))
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        pool = self.registry.adaptive_pool
        t = time.monotonic()
        self.fill_cache(primary, "first")
        self.fill_cache(unrelated, "unrelated")
        unrelated.upstream_started_at = t - 60
        mux.playlist(tokens[1], [(1, primary)], now=t, align_switch=True)
        other, workers = self.registry.failover_for(tokens[4], other_owner.order[0], player="second")
        second = dict(workers)[4]
        self.fill_cache(second, "second")
        second_manifest = other.playlist(tokens[4], [(4, second)], now=t, align_switch=True)
        self.assertIsNotNone(second_manifest)

        with self.registry.lock:
            for slot in set(tuning.sources) - {1, 2}:
                worker = tuning.sources[slot][1]
                tuning.reserve_retry_after[slot] = t + 120
                pool._drop(tuning, slot, "PROBE_LOST")
                self.assertTrue(worker.finished.wait(timeout=2))
            tuning.adaptive_probe_until = t
            for offset in range(0, 51, 5):
                mux.last_progress = t + offset
                pool.playlist(tuning, tokens[1], t + offset)
                self.assertEqual(other.playlist(tokens[4], [(4, second)], now=t + offset,
                                                align_switch=True), second_manifest)
        self.assertEqual(set(tuning.sources), {1, 2})
        self.assertIs(mux.source_stream, primary)
        self.assertIs(other.source_stream, second)
        self.assertFalse(unrelated.gateway.stop.is_set())
        self.assertFalse(second.gateway.stop.is_set())

    def test_adaptive_lost_probe_counts_until_its_upstream_request_finishes(self):
        tokens, _ = self.adaptive_setup()
        owner = self.registry.resolve(tokens[1])[0]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="viewer")
        primary, unrelated, loser = (dict(candidates)[slot] for slot in (1, 2, 3))
        tuning = next(tuning for tuning in self.registry.tunings.values() if tuning.mux is mux)
        pool = self.registry.adaptive_pool
        t = time.monotonic()
        self.fill_cache(primary, "primary")
        self.fill_cache(unrelated, "unrelated")
        unrelated.upstream_started_at = t
        mux.playlist(tokens[1], [(1, primary)], now=t, align_switch=True)
        before = mux.next_sequence
        with self.registry.lock, patch.object(loser.finished, "is_set", return_value=False):
            tuning.reserve_retry_after[3] = t + 120
            pool._drop(tuning, 3, "PROBE_LOST")
            tuning.adaptive_probe_until = t + 12
            pool.playlist(tuning, tokens[1], t + 18.1)
            self.assertEqual(set(tuning.sources), {1, 2})
            self.assertIn(loser, tuning.adaptive_startup_draining)
            self.assertIs(mux.source_stream, primary)
            self.assertEqual(mux.next_sequence, before)
        self.assertTrue(loser.finished.wait(timeout=2))
        with self.registry.lock:
            pool.playlist(tuning, tokens[1], t + 19)
            self.assertEqual(set(tuning.sources), {1, 4})
            self.assertIs(mux.source_stream, primary)
            self.assertEqual(mux.next_sequence, before)

    def test_adaptive_stall_probes_free_cdn_without_dropping_playing_worker(self):
        tokens, _ = self.adaptive_setup()
        owner = self.registry.resolve(tokens[1])[0]
        owner.telemetry = Mock()
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="parents")
        primary, unrelated = (dict(candidates)[slot] for slot in (1, 2))
        tuning = next(tuning for tuning in self.registry.tunings.values() if tuning.mux is mux)
        pool = self.registry.adaptive_pool
        now = time.monotonic()
        self.fill_cache(primary, "primary")
        self.fill_cache(unrelated, "unrelated")
        mux.playlist(tokens[1], [(1, primary)], now=now, align_switch=True)
        before = mux.next_sequence
        with self.registry.lock:
            for slot in list(tuning.sources):
                if slot not in (1, 2):
                    removed = tuning.sources[slot][1]
                    tuning.reserve_retry_after[slot] = now + 120
                    pool._drop(tuning, slot, "PROBE_LOST")
                    # These assertions isolate the simulated stall clock
                    # after capacity is free, not the real thread's drain.
                    self.assertTrue(removed.finished.wait(timeout=2))
            tuning.adaptive_probe_until = now
            tuning.adaptive_warm_probe_after = now + 120  # Does not delay outage recovery.
            unrelated.upstream_started_at = now
            pool.playlist(tuning, tokens[1], now)
            self.assertEqual(set(tuning.sources), {1, 2})
            pool.playlist(tuning, tokens[1], now + 17.9)
            self.assertEqual(set(tuning.sources), {1, 2})
            with patch.object(pool, "snapshot", return_value={
                    "pool_slots": {"4": {"state": "CHANNEL_IN_USE"}}}):
                pool.playlist(tuning, tokens[1], now + 18.05)
                self.assertEqual(set(tuning.sources), {1, 2})
                self.assertFalse(unrelated.gateway.stop.is_set())
            pool.playlist(tuning, tokens[1], now + 18.1)
            self.assertEqual(set(tuning.sources), {1, 4})
            pool.playlist(tuning, tokens[1], now + 18.1)
            [probe] = [call for call in owner.telemetry.incident.call_args_list
                       if call.args[1] == "cdn_probe_rotated"]
            self.assertEqual(probe.args[2], "UNALIGNED_RESERVE_PROBE")
            self.assertEqual(probe.kwargs["diagnostics"]["from_cabinet"], 2)
            self.assertEqual(probe.kwargs["diagnostics"]["available_replacements"], [4])
            self.assertTrue(unrelated.gateway.stop.is_set())
            self.assertFalse(primary.gateway.stop.is_set())
            self.assertEqual(mux.next_sequence, before)
            backup = tuning.sources[4][1]
            self.fill_cache(backup, "continuation")
            with backup.gateway.lock:
                anchor = mux.history[-1]
                backup.gateway.cache[0] = (anchor.duration, anchor.content)
            pool.playlist(tuning, tokens[1], now + 19)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual([x.content for x in mux.history if x.number >= before],
                         [f"continuation-{i}".encode() for i in range(1, 6)])

    def test_adaptive_recovers_from_stopped_source_with_two_unaligned_reserves(self):
        tokens, _ = self.adaptive_setup()
        tokens[5] = self.configure_backup(5)
        owner = self.registry.resolve(tokens[1])[0]
        mux, candidates = self.registry.failover_for(tokens[1], owner.order[0], player="parents")
        primary = dict(candidates)[1]
        tuning = next(tuning for tuning in self.registry.tunings.values() if tuning.mux is mux)
        pool = self.registry.adaptive_pool
        t = time.monotonic()
        self.fill_cache(primary, "primary")
        mux.playlist(tokens[1], [(1, primary)], now=t, align_switch=True)
        before = mux.next_sequence
        anchor = mux.history[-1]
        for slot in (2, 3):
            self.fill_cache(dict(candidates)[slot], f"unrelated-{slot}")
            dict(candidates)[slot].upstream_started_at = t
        with self.registry.lock:
            tuning.adaptive_probe_until = t
            tuning.reserve_retry_after[1] = t + 120
            tuning.reserve_retry_after[4] = t + 120
            pool._drop(tuning, 1, "WORKER_STOPPED")
            self.assertTrue(primary.finished.wait(timeout=2))
            pool.playlist(tuning, tokens[1], t + 30)
            self.assertIn(5, tuning.sources)
            self.assertEqual(len(tuning.sources), 2)
            self.assertEqual(mux.next_sequence, before)
            backup = tuning.sources[5][1]
            self.fill_cache(backup, "continuity")
            with backup.gateway.lock:
                backup.gateway.cache[0] = (anchor.duration, anchor.content)
            pool.playlist(tuning, tokens[1], t + 31)
        self.assertIs(mux.source_stream, backup)
        self.assertEqual([x.content for x in mux.history if x.number >= before],
                         [f"continuity-{i}".encode() for i in range(1, 6)])

    def test_adaptive_small_sequence_reset_cannot_skip_footage_over_http(self):
        tokens, managers = self.adaptive_setup(multi=True)
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        gw = dict(candidates)[1].gateway
        gw.delay = gw.startup_reserve = 0

        def update(stream, start, end):
            manifest = (f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:{start}\n"
                        + "".join(f"#EXTINF:6,\n{stream}-{i}.ts\n" for i in range(start, end + 1)))
            with patch.object(gw, "_upstream", side_effect=lambda operation, url, *_: (
                    (manifest, "https://provider.invalid/live/index.m3u8")
                    if operation.__name__ == "media_manifest"
                    else (url.rsplit("/", 1)[-1].removesuffix(".ts").encode(), 0.02))):
                gw.cycle()

        update("old", 0, 5)
        status, original = self.fetch_manifest(tokens[1], cid, "parents")
        self.assertEqual(status, 200)
        prior_edge = next(row for row in reversed(original.splitlines()) if row.startswith("/"))
        self.assertEqual(self.fetch_tv_url(self.base + prior_edge), (200, "old-5"))
        before = mux.next_sequence
        update("reset", 1, 3)
        self.assertEqual(gw.cache_epoch, 0)
        self.assertEqual(self.fetch_manifest(tokens[1], cid, "parents"), (200, original))
        update("reset", 1, 6)
        self.assertEqual(gw.cache_epoch, 1)
        self.assertEqual(self.fetch_manifest(tokens[1], cid, "parents"), (200, original))
        self.assertEqual(mux.next_sequence, before)
        self.assertEqual(self.fetch_tv_url(self.base + prior_edge), (200, "old-5"))

    def test_adaptive_restart_drains_buffer_before_aligned_reserve_over_http(self):
        self.check_adaptive_restart_reserve_handoff(align_immediately=False)

    def test_adaptive_restart_uses_available_handoff_before_draining_over_http(self):
        self.check_adaptive_restart_reserve_handoff(align_immediately=True)

    def check_adaptive_restart_reserve_handoff(self, *, align_immediately):
        tokens, managers = self.adaptive_setup(multi=True)
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        home, reserve = (dict(candidates)[slot] for slot in (1, 2))
        gw = home.gateway
        gw.delay, gw.startup_reserve = 18, 0

        def update(stream, start, end):
            manifest = (f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:{start}\n"
                        + "".join(f"#EXTINF:6,\n{stream}-{i}.ts\n" for i in range(start, end + 1)))
            with patch.object(gw, "_upstream", side_effect=lambda operation, url, *_: (
                    (manifest, "https://provider.invalid/live/index.m3u8")
                    if operation.__name__ == "media_manifest"
                    else (url.rsplit("/", 1)[-1].removesuffix(".ts").encode(), 0.02))):
                gw.cycle()

        def last_video():
            status, manifest = self.fetch_manifest(tokens[1], cid, "parents")
            self.assertEqual(status, 200)
            path = next(row for row in reversed(manifest.splitlines()) if row.startswith("/"))
            return self.fetch_tv_url(self.base + path)

        update("old", 0, 11)
        self.assertEqual(last_video(), (200, "old-8"))
        self.fill_cache(reserve, "next")
        with reserve.gateway.lock:
            reserve.gateway.cache[0] = (6, b"old-8" if align_immediately else b"old-11")
        update("restart", 1, 6)
        update("restart", 7, 12)
        self.assertEqual(gw.cache_epoch, 1)
        # Another reset occurs before the TV polls the first new epoch.
        update("restart-again", 1, 6)
        update("restart-again", 7, 13)
        self.assertEqual(gw.cache_epoch, 2)
        if align_immediately:
            self.assertEqual(last_video(), (200, "next-5"))
            self.assertIs(mux.source_stream, reserve)
            self.assertEqual([seg.content for seg in mux.history],
                             [f"old-{i}".encode() for i in range(6, 9)]
                             + [f"next-{i}".encode() for i in range(1, 6)])
            return
        self.assertEqual(last_video(), (200, "old-8"))
        for seq in (9, 10, 11):
            mux.last_progress -= 6.1
            self.assertEqual(last_video()[0], 200)
            self.assertIn(f"old-{seq}".encode(), [seg.content for seg in mux.history])
        mux.last_progress -= 25
        mux.last_switch -= 25
        self.assertEqual(last_video(), (200, "next-5"))
        self.assertEqual([seg.content for seg in mux.history],
                         [f"old-{i}".encode() for i in range(6, 12)]
                         + [f"next-{i}".encode() for i in range(1, 6)])

    def test_adaptive_delay_retains_next_tv_fragment_not_live_tail(self):
        tokens, managers = self.adaptive_setup(multi=True)
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        home, reserve = (dict(candidates)[slot] for slot in (1, 2))
        gw = home.gateway
        gw.delay, gw.startup_reserve, gw.require_startup_reserve = 90, 30, True
        pad = b"x" * (5 * 1024 * 1024 // 2)

        def update(stream, start, end):
            manifest = (f"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXT-X-MEDIA-SEQUENCE:{start}\n"
                        + "".join(f"#EXTINF:6,\n{stream}-{i}.ts\n" for i in range(start, end + 1)))

            def upstream(op, url, *_):
                if op.__name__ == "media_manifest":
                    return manifest, "https://provider.invalid/live/index.m3u8"
                name = url.rsplit("/", 1)[-1].removesuffix(".ts").encode()
                return name + (pad if stream == "old" else b""), 0.02

            with patch.object(gw, "_upstream", side_effect=upstream):
                gw.cycle()

        update("old", 0, 20)
        self.assertEqual(self.fetch_manifest(tokens[1], cid, "parents")[0], 200)
        self.assertTrue(mux.history[-1].content.startswith(b"old-5"))
        self.fill_cache(reserve, "next")
        with reserve.gateway.lock:
            reserve.gateway.cache[0] = (6, b"old-6" + pad)
        update("restart", 12, 16)
        update("restart", 16, 21)
        self.assertEqual(gw.cache_epoch, 1)
        mux.last_progress -= 6.1
        self.assertEqual(self.fetch_manifest(tokens[1], cid, "parents")[0], 200)
        self.assertTrue(any(seg.content.startswith(b"old-6") for seg in mux.history))

    def test_adaptive_retry_only_extends_for_rotation_during_manifest(self):
        tokens, managers = self.adaptive_setup()
        owner = managers[1]
        owner.startup_wait = 1
        cid = owner.order[0]
        url = f"{self.base}/{tokens[1]}/channel/{cid}/index.m3u8"
        self.registry.failover_for(tokens[1], cid)
        tuning = next(iter(self.registry.tunings.values()))
        clock = [time.monotonic()]
        def wait(seconds):
            clock[0] += seconds
            return False
        with patch("iptv_multi.time", wraps=time) as http_time, patch.object(tuning.ended, "wait", wait):
            http_time.monotonic.side_effect = lambda: clock[0]
            begin = self.registry.begin_manifest
            def rotate(*args, **kwargs):
                selection = begin(*args, **kwargs)
                tuning.adaptive_startup_rotations += 1
                tuning.adaptive_last_rotation_at = clock[0]
                return selection
            started = clock[0]
            with patch.object(self.registry, "begin_manifest", side_effect=rotate):
                self.assertEqual(self.fetch_tv_url(url)[0], 503)
            self.assertEqual(clock[0] - started, 2)
            started = clock[0]
            self.assertEqual(self.fetch_tv_url(url)[0], 503)
            self.assertEqual(clock[0] - started, 1)

    def test_rotated_manifest_waits_for_replacement_admission_with_a_hard_cap(self):
        for arrived, admitted, expected_elapsed in (
                (0, True, 3.25), (0, False, 3.75),
                (1, True, 3.25), (1, False, 3.75), (3.5, False, 3.75), (4, False, 5)):
            with self.subTest(arrived=arrived, admitted=admitted):
                tokens, managers = self.adaptive_setup()
                owner = managers[1]
                owner.startup_wait = owner.timeout = 1
                cid = owner.order[0]
                url = f"{self.base}/{tokens[1]}/channel/{cid}/index.m3u8"
                self.registry.failover_for(tokens[1], cid)
                tuning = next(iter(self.registry.tunings.values()))
                started = time.monotonic()
                clock = [started + arrived]
                if arrived:
                    tuning.adaptive_startup_rotations = 1
                    tuning.adaptive_last_rotation_at = started + .75
                    tuning.adaptive_rotation_delayed = True

                def wait(seconds):
                    clock[0] += seconds
                    return False

                def publish(*args, **kwargs):
                    elapsed = clock[0] - started
                    if elapsed >= .75 and not tuning.adaptive_startup_rotations:
                        tuning.adaptive_startup_rotations = 1
                        tuning.adaptive_last_rotation_at = clock[0]
                        tuning.adaptive_rotation_delayed = True
                    if admitted and elapsed >= 2.5:
                        if getattr(tuning, "adaptive_rotation_upstream_at", None) is None:
                            tuning.adaptive_rotation_upstream_at = clock[0]
                        if elapsed >= expected_elapsed:
                            return b"#EXTM3U\n"
                    return None

                with patch("iptv_multi.time", wraps=time) as http_time, \
                     patch.object(tuning.ended, "wait", wait), \
                     patch.object(self.registry, "publish_failover", publish):
                    http_time.monotonic.side_effect = lambda: clock[0]
                    self.assertEqual(self.fetch_tv_url(url)[0], 200 if admitted else 503)
                self.assertAlmostEqual(clock[0] - started, expected_elapsed)

    def test_adaptive_pressure_cannot_switch_to_unaligned_reserve(self):
        tokens, managers = self.adaptive_setup()
        cid = managers[1].order[0]
        mux, candidates = self.registry.failover_for(tokens[1], cid, player="parents")
        main, backup = dict(candidates)[1], dict(candidates)[2]
        self.fill_cache(main, "main")
        self.assertIsNotNone(mux.playlist(tokens[1], [(1, main)], align_switch=True))
        self.fill_cache(backup, "different")
        with main.gateway.lock:
            main.gateway.recent_segment_ratios.extend([1.2] * 3)
        now = time.monotonic()
        mux.last_switch = now - 30
        self.assertIsNotNone(mux.playlist(tokens[1], [(1, main), (2, backup)], now=now, align_switch=True))
        self.assertIs(mux.source_stream, main)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_CDN_BOUNDARY")
        self.assertEqual(mux.switches, 0)
        # Even a genuine outage must not publish an unknown programme offset.
        mux.last_progress = now - 100
        before = mux.next_sequence
        previous = list(mux.history)
        self.assertIsNotNone(mux.playlist(tokens[1], [(2, backup)], now=now, align_switch=True))
        self.assertIs(mux.source_stream, main)
        self.assertEqual(mux.switches, 0)
        self.assertEqual(mux.next_sequence, before)
        self.assertEqual(mux.history, previous)
        self.assertEqual(mux.backup_blocker, "UNVERIFIED_CDN_BOUNDARY")

    def check_adaptive_race_and_reclaim(self, multi):
        tokens, managers = self.adaptive_setup(multi)
        cid, second = managers[4].order
        mux, candidates = self.registry.failover_for(tokens[4], cid, player="first")
        self.assertEqual(len(candidates), 3)
        sources = dict(candidates)
        home = sources[4]
        fast, medium = [worker for slot, worker in candidates if slot != 4]
        for worker, ratio, name in ((home, 0.9, "slow"), (fast, 0.2, "fast"), (medium, 0.4, "medium")):
            self.fill_cache(worker, name)
            with worker.gateway.lock:
                # The last published window has 18 seconds of contiguous
                # headroom, enough to qualify as a measured reserve.
                worker.gateway.delay = 18
                worker.gateway.recent_segment_ratios.extend([ratio] * 3)
        status, _ = self.fetch_manifest(tokens[4], cid, "first")
        self.assertEqual(status, 200)
        self.assertIs(mux.source_stream, fast)
        tuning = self.registry.tunings[4]
        self.assertEqual(len(tuning.sources), 2)
        self.assertTrue(home.gateway.stop.is_set())
        self.assertIn(medium, [w for _, w in tuning.sources.values()])
        # Consume all free physical slots (different channels), then admit a
        # new viewer. Only the unused medium lease may be reclaimed.
        for slot, manager in managers.items():
            if manager not in [m for m, _ in tuning.sources.values()]:
                worker = manager.start(second, standby=True, count_denial=False)
                if worker is not None:
                    worker.pinned = True
        donor_slot = next(slot for slot, (_, w) in tuning.sources.items() if w is medium)
        new_mux, new_sources = self.registry.failover_for(tokens[donor_slot], second, player="second")
        self.assertIsNotNone(new_mux)
        self.assertTrue(medium.gateway.stop.is_set())
        self.assertFalse(fast.gateway.stop.is_set())
        self.assertIs(mux.source_stream, fast)
        self.assertNotIn(fast, [w for _, w in new_sources])
        self.assertEqual(len(tuning.sources), 1)
        for manager in managers.values():
            self.assertLessEqual(manager.session_slots.in_use, manager.session_slots.limit)

    def test_adaptive_race_reclaims_only_unused_reserve_default(self):
        self.check_adaptive_race_and_reclaim(False)

    def test_adaptive_race_reclaims_only_unused_reserve_multi_output(self):
        self.check_adaptive_race_and_reclaim(True)

    def check_single_reserve_limit(self, multi=False):
        tokens, managers = self.single_reserve_setup(multi)
        cid = managers[4].order[0]
        mux, sources = self.registry.failover_for(tokens[4], cid)
        self.assertEqual(len(sources), 2)
        self.assertIn(4, dict(sources))
        reserve, worker = next((slot, worker) for slot, worker in sources if slot != 4)
        self.assertEqual(sum(len(m.active) for m in managers.values()), 2)
        self.fill_cache(dict(sources)[4], "home")
        self.fill_cache(worker, "reserve")
        self.assertEqual(self.fetch_manifest(tokens[4], cid)[0], 200)
        self.assertEqual(mux.source_slot, 4)
        # An alternative becoming ready must not replace a healthy assignment.
        other = next(slot for slot in (1, 2, 3) if slot != reserve)
        self.fill_cache(managers[other].start(cid), "other")
        for _ in range(3):
            _, current = self.registry.failover_for(tokens[4], cid)
            self.assertIs(dict(current)[reserve], worker)
            self.assertEqual(set(dict(current)), {4, reserve})
        self.assertFalse(worker.gateway.stop.is_set())

    def test_single_reserve_including_fourth_cabinet_default_registry(self):
        self.check_single_reserve_limit()

    def test_single_reserve_including_fourth_cabinet_multi_output_registry(self):
        self.check_single_reserve_limit(multi=True)

    def test_single_reserve_prefers_clean_warm_source_and_rotates_only_after_sustained_failure(self):
        from iptv_profile_gateway import RESERVE_BAD_SECONDS, RESERVE_WARMUP_SECONDS
        tokens, managers = self.single_reserve_setup(True)
        cid = managers[4].order[0]
        bad = managers[1].start(cid)
        good = managers[2].start(cid, standby=True)
        self.fill_cache(bad, "bad")
        self.fill_cache(good, "good")
        bad.gateway.errors = 5
        bad.gateway.slow_segments = 3
        mux, workers = self.registry.failover_for(tokens[4], cid)
        self.assertEqual(set(dict(workers)), {4, 2})
        tuning = self.registry.tunings[4]
        self.fill_cache(dict(workers)[4], "home")
        self.assertEqual(self.fetch_manifest(tokens[4], cid)[0], 200)
        self.assertEqual(mux.source_slot, 4)
        good.gateway.last_segment_download -= 100
        # The warmup and failure grace periods are independent of manifest count.
        _, workers = self.registry.failover_for(tokens[4], cid)
        self.assertEqual(set(dict(workers)), {4, 2})
        tuning.reserve_since -= max(RESERVE_WARMUP_SECONDS, managers[2].startup_reserve + 20) + 1
        _, workers = self.registry.failover_for(tokens[4], cid)
        self.assertEqual(set(dict(workers)), {4, 2})
        self.assertIsNotNone(tuning.reserve_bad_since)
        tuning.reserve_bad_since -= RESERVE_BAD_SECONDS + 1
        self.fill_cache(bad, "other")
        # Historical errors do not disqualify a recovered, measured source.
        bad.gateway.recent_segment_ratios.extend((0.3, 0.4, 0.5))
        _, workers = self.registry.failover_for(tokens[4], cid)
        self.assertEqual(set(dict(workers)), {4, 1})
        self.assertTrue(good.gateway.stop.is_set())
        self.assertNotIn(cid, managers[2].active)
        self.assertGreater(tuning.reserve_retry_after[2], time.monotonic())
        self.assertEqual(mux.source_slot, 4)

    def start_on_single_reserve(self, multi):
        tokens, managers = self.single_reserve_setup(multi)
        cid = managers[4].order[0]
        mux, workers = self.registry.failover_for(tokens[4], cid)
        slot, reserve = next((slot, worker) for slot, worker in workers if slot != 4)
        self.fill_cache(reserve, "reserve")
        self.assertEqual(self.fetch_manifest(tokens[4], cid)[0], 200)
        self.assertEqual(mux.source_slot, slot)
        tuning = self.registry.tunings[4]
        tuning.reserve_since -= 300
        return tokens[4], cid, managers, tuning, reserve

    def test_stale_serving_reserve_publishes_cached_video_before_cold_replacement(self):
        token, cid, _, tuning, reserve = self.start_on_single_reserve(False)
        gw = reserve.gateway
        with gw.lock:
            gw.cache[6] = (6.0, b"still playable")
            gw.latest = 6
            gw.last_segment_download -= 100
        tuning.mux.last_progress -= 100
        tuning.reserve_bad_since = time.monotonic() - 100
        status, playlist = self.fetch_manifest(token, cid)
        self.assertEqual(status, 200)
        segment = next(line for line in reversed(playlist.splitlines()) if line.startswith("/"))
        with urllib.request.urlopen(self.base + segment, timeout=4) as reply:
            self.assertEqual(reply.read(), b"still playable")
        self.assertIs(tuning.mux.source_stream, reserve)
        self.assertFalse(gw.stop.is_set())

    def test_fresh_download_with_frozen_playlist_rotates_to_advancing_reserve(self):
        token, cid, managers, tuning, reserve = self.start_on_single_reserve(True)
        mux = tuning.mux
        next_number = mux.next_sequence
        other_slot = next(slot for slot in managers if slot not in (4, mux.source_slot))
        self.fill_cache(managers[other_slot].start(cid), "replacement")
        mux.last_progress -= 100
        self.assertEqual(self.fetch_manifest(token, cid)[0], 200)
        self.assertIs(mux.source_stream, reserve)
        self.assertIsNotNone(tuning.reserve_bad_since)
        tuning.reserve_bad_since -= 100
        # A proven replacement may be admitted before the switch cooldown ends.
        mux.last_switch = time.monotonic()
        replacement = managers[other_slot].active[cid]
        status, playlist = self.fetch_manifest(token, cid)
        self.assertEqual(status, 200)
        self.assertNotIn("#EXT-X-DISCONTINUITY\n", playlist)
        self.assertIs(mux.source_stream, reserve)
        self.assertIs(tuning.sources[other_slot][1], replacement)
        self.assertFalse(reserve.gateway.stop.is_set())
        status, _ = self.fetch_manifest(token, cid)
        self.assertEqual(status, 200)
        self.assertIs(tuning.sources[other_slot][1], replacement)
        self.assertFalse(replacement.gateway.stop.is_set())
        mux.last_switch -= 30
        status, playlist = self.fetch_manifest(token, cid)
        self.assertEqual(status, 200)
        self.assertIn("#EXT-X-DISCONTINUITY\n", playlist)
        self.assertTrue(reserve.gateway.stop.is_set())
        self.assertGreater(mux.next_sequence, next_number)
        self.assertEqual(mux.source_slot, other_slot)
        segment = next(line for line in reversed(playlist.splitlines()) if line.startswith("/"))
        with urllib.request.urlopen(self.base + segment, timeout=4) as reply:
            self.assertTrue(reply.read().startswith(b"replacement-"))

    def test_single_reserve_keeps_owner_priority_and_limits_foreign_claims(self):
        tokens, managers = self.single_reserve_setup(True)
        first, second = managers[1].order
        _, first_workers = self.registry.failover_for(tokens[1], first)
        first_reserve = next(slot for slot, _ in first_workers if slot != 1)
        _, second_workers = self.registry.failover_for(tokens[1], second)
        self.assertEqual(len(second_workers), 2)
        self.assertNotIn(first_reserve, dict(second_workers))
        self.assertEqual(len(managers[1].active), 2)
        # An owner can still play its own channel when both slots are occupied.
        owner = managers[first_reserve]
        self.assertIsNotNone(owner.start(first))
        self.assertFalse(owner.active[first].standby)
        self.assertIsNotNone(owner.start(second))
        self.assertLessEqual(len(owner.active), 2)
        self.assertFalse(owner.active[first].gateway.stop.is_set())
        self.assertEqual(len(managers[1].active), 2)

    def test_single_reserve_can_play_with_no_matching_backup(self):
        (self.store.directory / "single-reserve.enabled").touch()
        self.reopen_gateway()
        token = self.configure_backup(4, OTHER)
        self.configure_backup(2, PLAYLIST)
        manager = self.registry.resolve(token)[0]
        cid = manager.order[0]
        _, workers = self.registry.failover_for(token, cid)
        self.assertEqual([slot for slot, _ in workers], [4])
        self.fill_cache(dict(workers)[4], "isolated")
        self.assertEqual(self.fetch_manifest(token, cid)[0], 200)

    def test_existing_four_cabinets_migrate_preserving_every_setting(self):
        fourth = self.configure_backup(4)
        self.store.update(4, "Sergey", max_streams=1)
        original = json.loads(self.store.path.read_text())
        original["profiles"] = original["profiles"][:4]
        data = json.dumps(original, ensure_ascii=False).encode()
        self.store.path.write_bytes(data)
        migrated = ProfileStore(self.store.directory, self.legacy,
                                self.legacy_epg, self.legacy_token)
        self.assertEqual(migrated.all()[:4], original["profiles"])
        self.assertEqual(migrated.monitor_token, original["monitor_token"])
        self.assertEqual(migrated.get(4)["token"], fourth)
        self.assertEqual((self.store.directory / "profiles.pre-cabinet-5.json").read_bytes(), data)
        fifth = migrated.get(5)
        self.assertEqual(fifth["max_streams"], 1)
        self.assertFalse(migrated.configured(fifth))
        self.assertNotIn(fifth["token"], {row["token"] for row in original["profiles"]})

    def test_five_configurable_cabinets_have_seven_total_slots(self):
        tokens, managers = self.single_reserve_setup(True)
        tokens[5] = self.configure_backup(5)
        managers[5] = self.registry.resolve(tokens[5])[0]
        self.assertEqual(managers[5].upstream_slots.limit, 1)
        for slot, limit in ((1, 1), (2, 2), (3, 2), (4, 1), (5, 1)):
            before = self.store.get(slot)
            self.store.update(slot, before["name"], max_streams=limit)
            manager = self.registry.resolve(tokens[slot])[0]
            self.assertIs(manager, managers[slot])
            self.assertEqual(manager.upstream_slots.limit, limit)
            self.assertEqual(self.store.get(slot)["revision"], before["revision"])
            self.assertEqual(self.store.get(slot)["token"], before["token"])
        self.assertEqual(self.admin_state().gateway_status()["upstream_request_limit"], 7)
        cid = managers[5].order[0]
        mux, workers = self.registry.failover_for(tokens[5], cid)
        self.assertEqual(len(workers), 2)
        self.assertIn(5, dict(workers))
        self.fill_cache(dict(workers)[5], "fifth")
        self.assertEqual(self.fetch_manifest(tokens[5], cid)[0], 200)
        self.assertEqual(mux.source_slot, 5)
        self.assertEqual(managers[5].telemetry_channel_id(cid), "p5:" + cid)
        self.assertIsNone(managers[5].start(managers[5].order[1], standby=True))
        self.assertFalse(dict(workers)[5].gateway.stop.is_set())

    def test_live_limit_reduction_keeps_both_existing_primary_tvs(self):
        tokens, managers = self.single_reserve_setup(True)
        token, manager = tokens[1], managers[1]
        first, second = manager.order
        self.store.update(1, self.store.get(1)["name"], max_streams=2)
        self.registry.resolve(token)
        self.assertEqual(manager.session_slots.limit, 2)
        for channel, device in ((first, "tv1"), (second, "tv2")):
            self.fill_cache(manager.start(channel), device)
            self.assertEqual(self.fetch_manifest(token, channel, device)[0], 200)
        self.store.update(1, self.store.get(1)["name"], max_streams=1)
        self.registry.resolve(token)
        self.assertEqual(manager.session_slots.limit, 1)
        for channel, device in ((first, "tv1"), (second, "tv2")):
            self.assertIn((1, channel), self.registry.tunings)
            self.assertEqual(self.fetch_manifest(token, channel, device)[0], 200)

    def test_duplicate_cdn_cabinets_each_keep_their_allocated_slot(self):
        for multi in (False, True):
            with self.subTest(multi=multi):
                with patch("iptv_profiles.download_playlist", return_value=PLAYLIST):
                    one, _ = self.store.update(1, "Main", "https://provider.example/shared", max_streams=1)
                    two, _ = self.store.update(4, "Sergey", "https://provider.example/shared", max_streams=1)
                if multi:
                    (self.store.directory / "multi-output-1.enabled").touch()
                self.reopen_gateway()
                first = self.registry.resolve(one["token"])[0]
                second = self.registry.resolve(two["token"])[0]
                self.assertIs(first.session_slots, second.session_slots)
                self.assertEqual(first.session_slots.limit, 2)
                self.assertEqual(first.max_streams, 1)
                self.assertEqual(second.max_streams, 1)
                for manager, row, index in ((first, one, 0), (second, two, 1)):
                    cid = manager.order[index]
                    self.fill_cache(manager.start(cid), str(index))
                    self.assertEqual(self.fetch_manifest(row["token"], cid, "tv" + str(index))[0], 200)
                self.assertEqual(first.session_slots.in_use, 2)
                self.assertIsNone(first.start(first.order[1], standby=True))
                self.assertEqual(self.fetch_manifest(one["token"], first.order[0], "tv0")[0], 200)
                self.assertEqual(self.fetch_manifest(two["token"], second.order[1], "tv1")[0], 200)

    def check_explicit_subscription_aliases(self, multi):
        from iptv_profiles import atomic_private_write
        atomic_private_write(self.store.directory / "shared-subscriptions.json", "[[1, 4]]")
        tokens, managers = self.single_reserve_setup(multi)
        self.store.update(1, self.store.get(1)["name"], max_streams=1)
        self.store.update(4, self.store.get(4)["name"], max_streams=2)
        self.registry.resolve(tokens[1])
        owner, alias = managers[1], managers[4]
        self.assertIs(owner.session_slots, alias.session_slots)
        self.assertIs(owner.upstream_slots, alias.upstream_slots)
        self.assertIsNot(owner.session_slots, managers[2].session_slots)
        self.assertEqual(owner.session_slots.limit, 1)
        cid = owner.order[0]
        worker = owner.start(cid)
        self.assertIsNotNone(worker)
        self.assertIsNone(alias.start(alias.order[1]))
        self.assertFalse(worker.gateway.stop.is_set())
        reserves, unavailable = self.registry._single_reserve(1, owner, owner.channels[cid])
        self.assertNotIn(4, reserves)
        self.assertEqual(unavailable[4]["state"], "SAME_SUBSCRIPTION")
        self.assertTrue(reserves)
        worker.close()
        worker.worker.join(timeout=2)
        self.assertIsNotNone(alias.start(alias.order[1]))

    def test_explicit_alias_group_default_registry(self):
        self.check_explicit_subscription_aliases(False)

    def test_explicit_alias_group_multi_output_registry(self):
        self.check_explicit_subscription_aliases(True)

    def check_shared_owner_reclaims_background_reserve(self, multi):
        from iptv_profiles import atomic_private_write
        atomic_private_write(self.store.directory / "shared-subscriptions.json", "[[1, 4]]")
        tokens, managers = self.single_reserve_setup(multi)
        self.store.update(1, self.store.get(1)["name"], max_streams=1)
        self.registry.resolve(tokens[1])
        owner, alias = managers[1], managers[4]
        first, second = owner.order
        # The alias holds the only permit in a background reserve. An
        # independent cabinet has an active viewer using its own subscription.
        foreign = managers[2].start(first)
        self.fill_cache(foreign, "foreign-home")
        mux, _ = self.registry.failover_for(tokens[2], first, player="foreign-tv")
        self.assertEqual(self.fetch_manifest(tokens[2], first, "foreign-tv")[0], 200)
        self.assertEqual(mux.source_slot, 2)
        # Ensure this exact alias is the unused reserve, irrespective of
        # the reserve ranking of otherwise identical fixture sources.
        tuning = next(t for t in self.registry.tunings.values() if t.mux is mux)
        prior = {pair for slot, pair in tuning.sources.items() if slot != 2}
        tuning.sources = {2: (managers[2], foreign)}
        self.registry._release_unused(prior)
        # Drain any old reservation of the shared group before setting up
        # the deterministic donor.
        for _, worker in prior:
            if worker.standby:
                worker.worker.join(2)
        donor = alias.start(first, standby=True)
        self.assertIsNotNone(donor)
        tuning.sources[4] = (alias, donor)
        self.assertEqual(owner.session_slots.in_use, 1)
        _, sources = self.registry.failover_for(tokens[1], second, player="owner-tv")
        own = dict(sources)[1]
        self.assertTrue(donor.gateway.stop.is_set())
        self.assertNotIn(first, alias.active)
        self.assertNotIn(4, tuning.sources)
        self.assertFalse(foreign.gateway.stop.is_set())
        self.assertEqual(owner.session_slots.in_use, 1)
        self.fill_cache(own, "owner")
        self.assertEqual(self.fetch_manifest(tokens[1], second, "owner-tv")[0], 200)
        self.assertEqual(self.registry.existing_failover(tokens[1], second).source_slot, 1)
        self.assertEqual(self.fetch_manifest(tokens[2], first, "foreign-tv")[0], 200)

    def test_shared_owner_reclaims_background_reserve_default(self):
        self.check_shared_owner_reclaims_background_reserve(False)

    def test_shared_owner_reclaims_background_reserve_multi_output(self):
        self.check_shared_owner_reclaims_background_reserve(True)

    def check_busy_primary_uses_ready_independent_reserve(self, multi):
        from iptv_profiles import atomic_private_write
        atomic_private_write(self.store.directory / "shared-subscriptions.json", "[[1, 4]]")
        tokens, managers = self.single_reserve_setup(multi)
        self.store.update(1, self.store.get(1)["name"], max_streams=1)
        self.registry.resolve(tokens[1])
        first, second = managers[1].order
        # A real viewer on the alias consumes the shared subscription.
        busy = managers[4].start(first)
        self.fill_cache(busy, "alias-owner")
        # A different subscription already has the desired channel cached.
        backup = managers[2].start(second)
        self.fill_cache(backup, "independent")
        self.assertEqual(self.fetch_manifest(tokens[1], second, "primary-tv")[0], 200)
        mux = self.registry.existing_failover(tokens[1], second)
        self.assertEqual(mux.source_slot, 2)
        self.assertFalse(busy.gateway.stop.is_set())
        self.assertFalse(backup.gateway.stop.is_set())
        self.assertEqual(managers[1].session_slots.in_use, 1)
        self.assertEqual(self.fetch_manifest(tokens[1], second, "primary-tv")[0], 200)

    def check_allocated_owner_uses_free_guest_without_eviction(self, multi):
        from iptv_profiles import atomic_private_write
        atomic_private_write(self.store.directory / "shared-subscriptions.json", "[[1, 4]]")
        tokens, managers = self.single_reserve_setup(multi)
        for slot in (1, 2):
            self.store.update(slot, self.store.get(slot)["name"], max_streams=1)
        self.registry.resolve(tokens[1])
        first, second = managers[1].order
        # Occupy the shared alias with the *other* channel so it cannot
        # accidentally be selected as a ready mirror for the owner.
        busy = managers[4].start(second)
        self.fill_cache(busy, "alias-owner")
        reserve = managers[2].start(second, standby=True)
        self.fill_cache(reserve, "selected-reserve")
        self.assertEqual(self.fetch_manifest(tokens[1], second, "primary-tv")[0], 200)
        mux = self.registry.existing_failover(tokens[1], second)
        self.assertEqual(mux.source_slot, 2)
        self.assertIs(mux.source_stream, reserve)
        self.assertTrue(reserve.standby)
        # The owner must not interrupt the guest already watching. Cabinet
        # 3 is free but cold, so the new selection must start it on demand.
        self.assertIsNone(self.registry.start_home(managers[2], first))
        owner_mux, candidates = self.registry.failover_for(tokens[2], first, player="owner-tv")
        self.assertIsNotNone(owner_mux)
        self.assertNotIn(2, dict(candidates))
        alternate = dict(candidates)[3]
        self.fill_cache(alternate, "owner-alternate")
        self.assertEqual(self.fetch_manifest(tokens[2], first, "owner-tv")[0], 200)
        self.assertEqual(owner_mux.source_slot, 3)
        self.assertIs(managers[2].active[second], reserve)
        self.assertFalse(reserve.gateway.stop.is_set())
        self.assertEqual(self.fetch_manifest(tokens[1], second, "primary-tv")[0], 200)
        self.assertIs(mux.source_stream, reserve)
        self.assertFalse(busy.gateway.stop.is_set())

        # The guest leaves. The owner continues on its current good source
        # until selecting a different channel, then prefers its own CDN.
        guest_key = next(key for key, value in self.registry.tunings.items() if value.mux is mux)
        self.registry._end_tuning(guest_key)
        self.assertTrue(reserve.finished.wait(2))
        self.assertEqual(self.fetch_manifest(tokens[2], first, "owner-tv")[0], 200)
        self.assertEqual(owner_mux.source_slot, 3)
        self.assertNotIn(first, managers[2].active)
        new_mux, candidates = self.registry.failover_for(tokens[2], second, player="owner-tv")
        home = dict(candidates)[2]
        self.fill_cache(home, "owner-home")
        self.assertEqual(self.fetch_manifest(tokens[2], second, "owner-tv")[0], 200)
        self.assertEqual(new_mux.source_slot, 2)
        self.assertFalse(busy.gateway.stop.is_set())

    def test_allocated_owner_uses_free_guest_without_eviction_default(self):
        self.check_allocated_owner_uses_free_guest_without_eviction(False)

    def test_allocated_owner_uses_free_guest_without_eviction_multi_output(self):
        self.check_allocated_owner_uses_free_guest_without_eviction(True)

    def test_busy_primary_uses_ready_independent_reserve_default(self):
        self.check_busy_primary_uses_ready_independent_reserve(False)

    def test_busy_primary_uses_ready_independent_reserve_multi_output(self):
        self.check_busy_primary_uses_ready_independent_reserve(True)

    def test_capacity_change_does_not_replace_manager_or_existing_worker(self):
        token = self.configure_backup(4)
        manager = self.registry.resolve(token)[0]
        first, second = manager.order
        worker = manager.start(first)
        self.fill_cache(worker, "live")
        self.assertEqual(self.fetch_manifest(token, first)[0], 200)
        self.store.update(4, "Sergey", max_streams=2)
        self.assertIs(self.registry.resolve(token)[0], manager)
        self.assertIs(manager.active[first], worker)
        self.assertEqual(manager.upstream_slots.limit, 2)
        self.assertIsNotNone(manager.start(second, standby=True))
        self.store.update(4, "Sergey", max_streams=1)
        self.assertIs(self.registry.resolve(token)[0], manager)
        self.assertEqual(manager.upstream_slots.limit, 1)
        self.assertFalse(worker.gateway.stop.is_set())
        self.assertEqual(self.fetch_manifest(token, first)[0], 200)

    def test_live_limit_change_for_legacy_primary(self):
        token = self.store.get(1)["token"]
        worker = self.base_manager.start(self.base_manager.order[0])
        self.store.update(1, "Основной", max_streams=1)
        self.assertIs(self.registry.resolve(token)[0], self.base_manager)
        self.assertEqual(self.base_manager.upstream_slots.limit, 1)
        self.assertFalse(worker.gateway.stop.is_set())
        self.assertIsNone(self.base_manager.start(self.base_manager.order[1], standby=True))

    def test_uniform_capacity_two_streams_in_every_cabinet(self):
        (self.store.directory / "two-streams-per-cabinet.enabled").touch()
        (self.store.directory / "multi-output-1.enabled").touch()
        self.reopen_gateway()
        tokens = [self.configure_backup(slot) for slot in (1, 2, 3, 4)]
        for token in tokens:
            manager = self.registry.resolve(token)[0]
            self.assertEqual(manager.max_streams, 2)
            first, second = manager.order
            self.assertIsNotNone(manager.start(first))
            self.assertIsNotNone(manager.start(second))
            self.assertEqual(len(manager.active), 2)
        status = self.admin_state().gateway_status()
        self.assertEqual(status["max_streams"], 8)
        self.assertEqual(status["active_streams"], 8)

    def test_uniform_capacity_keeps_other_viewer_on_dedicated_cabinet(self):
        (self.store.directory / "two-streams-per-cabinet.enabled").touch()
        self.reopen_gateway()
        token = self.configure_backup(2)
        manager = self.registry.resolve(token)[0]
        first, second = manager.order
        self.fill_cache(manager.start(first), "one")
        self.assertEqual(self.fetch_manifest(token, first, "first-tv")[0], 200)
        self.assertEqual(self.fetch_manifest(token, second, "another-tv")[0], 503)
        self.assertEqual(self.fetch_manifest(token, first, "first-tv")[0], 200)
        self.assertFalse(manager.active[first].gateway.stop.is_set())

    def test_registry_factory_preserves_proven_default(self):
        self.reopen_gateway()
        self.assertIs(type(self.registry), ProfileRegistry)

    def enable_primary_multi_output(self):
        (self.store.directory / "multi-output-1.enabled").touch()
        self.reopen_gateway()
        self.assertTrue(self.registry.multi_output)
        return self.store.get(1)["token"]

    def test_primary_multi_output_isolates_two_channels_and_shares_identical_channel(self):
        token = self.enable_primary_multi_output()
        first, second = self.base_manager.order
        self.fill_cache(self.base_manager.start(first), "parents")
        self.fill_cache(self.base_manager.start(second), "mine")
        with self.request(token, f"channel/{first}/index.m3u8?device=parents") as response:
            parents_url = response.geturl()
            parents_segment = next(line for line in response.read().decode().splitlines()
                                   if line.startswith("/"))
        with self.request(token, f"channel/{second}/index.m3u8?device=mine") as response:
            mine_url = response.geturl()
            mine_segment = next(line for line in response.read().decode().splitlines()
                                if line.startswith("/"))
        with ThreadPoolExecutor(max_workers=2) as requests:
            results = list(requests.map(self.fetch_tv_url, [parents_url, mine_url]))
        self.assertEqual([status for status, _ in results], [200, 200])
        for segment, prefix in ((parents_segment, b"parents-"), (mine_segment, b"mine-")):
            with urllib.request.urlopen(self.base + segment) as response:
                self.assertTrue(response.read().startswith(prefix))
        original_mux = self.registry.existing_failover(token, first)
        with self.request(token, f"channel/{first}/index.m3u8?device=third") as response:
            self.assertEqual(response.status, 200)
        self.assertIs(self.registry.existing_failover(token, first), original_mux)
        self.assertEqual(len(self.base_manager.active), 2)
        reports = self.registry.monitor_snapshot()[1]["multi_cdn"]
        self.assertEqual({r["channel_id"]: r["viewer_count"] for r in reports if r["tuned"]},
                         {first: 2, second: 1})
        # An explicitly identified TV switching channels cannot invalidate the
        # other viewers or reclaim its old session through a delayed request.
        self.assertEqual(self.fetch_manifest(token, first, "mine")[0], 200)
        self.assertEqual(self.fetch_tv_url(mine_url)[0], 409)
        self.assertEqual(self.fetch_tv_url(parents_url)[0], 200)
        self.assertEqual(len([r for r in self.registry.monitor_snapshot()[1]["multi_cdn"]
                              if r["tuned"]]), 1)

    def check_passive_preview(self, multi):
        token = self.enable_primary_multi_output() if multi else self.store.get(1)["token"]
        first, second = self.base_manager.order
        self.fill_cache(self.base_manager.start(first), "first")
        status, original = self.fetch_manifest(token, first, "preview-test-tv")
        self.assertEqual(status, 200)
        report = next(r for r in self.registry.monitor_snapshot()[1]["multi_cdn"] if r["tuned"])
        preview_id = report["viewer_devices"][0]["preview_id"]
        tuning = next(t for t in self.registry.tunings.values() if preview_id in t.viewer_previews.values())
        mux = tuning.mux
        state = self.admin_state()
        # A TV token alone or a guessed preview ID is not a monitor credential.
        for url in (f"{self.base}/_admin-preview/{preview_id}/index.m3u8",
                    f"{self.base}/{token}/_admin-preview/{preview_id}/index.m3u8"):
            with self.assertRaises(urllib.error.HTTPError) as denied:
                urllib.request.urlopen(url, timeout=3)
            self.assertEqual(denied.exception.code, 404)
        with self.request(token, "status") as response:
            self.assertNotIn("preview_id", json.dumps(json.load(response)))
        before = (mux.last_request, mux.last_progress, mux.next_sequence,
                  mux.source_stream, mux.switches, dict(tuning.players),
                  dict(tuning.sources), dict(self.base_manager.active))
        code, manifest = state.preview(preview_id + "/index.m3u8")
        self.assertEqual(code, 200)
        self.assertNotIn(token.encode(), manifest)
        self.assertIn(b"#EXT-X-MEDIA-SEQUENCE:", manifest)
        tv_entries = [line for line in original.splitlines() if line.startswith("/")]
        paths = [line for line in manifest.decode().splitlines() if line.startswith("segment/")]
        self.assertEqual(len(paths), len(tv_entries))
        for path, tv_path in zip(paths, tv_entries):
            code, payload = state.preview(preview_id + "/" + path)
            self.assertEqual(code, 200)
            number = int(path.split("/")[-1].split(".")[0])
            self.assertEqual(payload, mux.segment(number))
            self.assertTrue(payload.startswith(b"first-"))
            self.assertTrue(tv_path.endswith("." + str(number) + ".ts"))
        after = (mux.last_request, mux.last_progress, mux.next_sequence,
                 mux.source_stream, mux.switches, dict(tuning.players),
                 dict(tuning.sources), dict(self.base_manager.active))
        self.assertEqual(before, after)
        # Preview must not keep an abandoned TV alive.
        with mux.lock:
            mux.last_request = time.monotonic() - 50
        self.assertEqual(state.preview(preview_id + "/index.m3u8")[0], 404)
        self.assertEqual(state.preview(preview_id + "/" + paths[0])[0], 404)
        self.assertLess(mux.last_request, time.monotonic() - 45)
        # Once the TV starts another channel, old preview URLs cannot attach to it.
        self.fill_cache(self.base_manager.start(second), "second")
        self.assertEqual(self.fetch_manifest(token, second, "preview-test-tv")[0], 200)
        self.assertEqual(state.preview(preview_id + "/index.m3u8")[0], 404)
        new = next(r for r in self.registry.monitor_snapshot()[1]["multi_cdn"] if r["tuned"])
        self.assertNotEqual(new["viewer_devices"][0]["preview_id"], preview_id)

    def test_shared_channel_preview_expires_for_retuned_viewer_only(self):
        token = self.enable_primary_multi_output()
        first, second = self.base_manager.order
        self.fill_cache(self.base_manager.start(first), "first")

        def previews(channel):
            reports = self.registry.monitor_snapshot()[1]["multi_cdn"]
            devices = next(r["viewer_devices"] for r in reports if r["tuned"] and r["channel_id"] == channel)
            return {d["id"]: d["preview_id"] for d in devices}

        self.assertEqual(self.fetch_manifest(token, first, "first-tv")[0], 200)
        viewer, = previews(first)
        self.assertEqual(self.fetch_manifest(token, first, "second-tv")[0], 200)
        before = previews(first)
        other, = before.keys() - {viewer}
        state = self.admin_state()
        manifest = state.preview(before[viewer] + "/index.m3u8")[1]
        segment = next(line for line in manifest.decode().splitlines() if line.startswith("segment/"))
        self.fill_cache(self.base_manager.start(second), "second")
        self.assertEqual(self.fetch_manifest(token, second, "first-tv")[0], 200)
        self.assertEqual(previews(first), {other: before[other]})
        for path in ("index.m3u8", segment):
            self.assertEqual(state.preview(before[viewer] + "/" + path)[0], 404)
            self.assertEqual(state.preview(before[other] + "/" + path)[0], 200)
        self.assertEqual(state.preview(previews(second)[viewer] + "/index.m3u8")[0], 200)
        self.assertEqual(self.fetch_manifest(token, first, "first-tv")[0], 200)
        self.assertNotEqual(previews(first)[viewer], before[viewer])
        self.assertEqual(state.preview(before[viewer] + "/index.m3u8")[0], 404)

    def test_passive_preview_default_registry(self):
        self.check_passive_preview(False)

    def test_passive_preview_multi_output_registry(self):
        self.check_passive_preview(True)

    def test_monitor_distinguishes_shared_link_viewers_without_exposing_device_ids(self):
        token = self.enable_primary_multi_output()
        first, second = self.base_manager.order
        self.fill_cache(self.base_manager.start(first), "one")
        self.fill_cache(self.base_manager.start(second), "two")
        for cid, device in ((first, "private-parents-tv"), (second, "private-my-tv"),
                            (first, "private-third-tv")):
            self.assertEqual(self.fetch_manifest(token, cid, device)[0], 200)
        reports = self.registry.monitor_snapshot()[1]["multi_cdn"]
        active = {r["channel_id"]: r for r in reports if r["tuned"]}
        self.assertEqual(len(active[first]["viewer_devices"]), 2)
        self.assertEqual(len(active[second]["viewer_devices"]), 1)
        viewers = active[first]["viewer_devices"] + active[second]["viewer_devices"]
        self.assertEqual(len({v["id"] for v in viewers}), 3)
        self.assertTrue(all(v["identified"] for v in viewers))
        self.assertNotIn("private-parents-tv", json.dumps(reports))
        with self.request(token, "status") as response:
            public = json.load(response)
        self.assertNotIn("viewer_devices", json.dumps(public))
        self.assertNotIn(viewers[0]["id"], json.dumps(public))
        state = self.admin_state()
        renamed = viewers[0]["id"]
        state.rename_viewer({"id": renamed, "name": "Родители"})
        overview = state.overview()
        names = {v["id"]: v["name"] for r in overview["multi_cdn"]
                 for v in r.get("viewer_devices", [])}
        self.assertEqual(names[renamed], "Родители")
        self.assertEqual(self.admin_state()._viewer_labels()[renamed], "Родители")
        self.assertEqual(len(self.base_manager.active), 2)

    def test_primary_multi_output_legacy_shared_link_keeps_both_channels(self):
        token = self.enable_primary_multi_output()
        first, second = self.base_manager.order
        self.fill_cache(self.base_manager.start(first), "one")
        self.fill_cache(self.base_manager.start(second), "two")
        paths = [f"{self.base}/{token}/channel/{cid}/index.m3u8" for cid in (first, second)]
        for _ in range(3):
            with ThreadPoolExecutor(max_workers=2) as requests:
                results = list(requests.map(self.fetch_tv_url, paths))
            self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(len(self.registry.tunings), 2)
        self.assertEqual(len(self.base_manager.active), 2)

    def test_primary_multi_output_never_evicts_an_active_channel_at_capacity(self):
        token = self.enable_primary_multi_output()
        playlist = PLAYLIST + '#EXTINF:-1 group-title="News",Channel C\nhttps://provider.invalid/c\n'
        token = self.configure_backup(1, playlist)
        manager = self.registry.resolve(token)[0]
        first, second, third = manager.order
        for cid, prefix in ((first, "one"), (second, "two")):
            self.fill_cache(manager.start(cid), prefix)
            self.assertEqual(self.fetch_manifest(token, cid, prefix)[0], 200)
        self.assertEqual(self.fetch_manifest(token, third, "three")[0], 503)
        self.assertEqual(set(manager.active), {first, second})
        self.assertEqual(self.fetch_manifest(token, first, "one")[0], 200)
        self.assertEqual(self.fetch_manifest(token, second, "two")[0], 200)
        # A third device cannot evict either viewer, but the first device can
        # deliberately switch its own channel while the second keeps playing.
        with ThreadPoolExecutor(max_workers=1) as requests:
            pending = requests.submit(self.fetch_manifest, token, third, "one")
            worker = self.wait_for_pending_manifest(manager, third, pending)
            self.fill_cache(worker, "three")
            self.assertEqual(pending.result(timeout=2)[0], 200)
        self.assertEqual(set(manager.active), {second, third})
        self.assertEqual(self.fetch_manifest(token, second, "two")[0], 200)

    def test_retune_releases_both_unused_standbys_immediately(self):
        for slot in (2, 3):
            self.configure_backup(slot)
        token = self.store.get(1)["token"]
        first, second = self.base_manager.order
        _, old = self.registry.failover_for(token, first)
        _, new = self.registry.failover_for(token, second)
        self.assertEqual([slot for slot, _ in new], [1, 2, 3])
        self.assertTrue(all(worker.gateway.stop.is_set() for _, worker in old[1:]))

    def test_retune_keeps_shared_standby_and_other_home_viewer(self):
        second_token = self.configure_backup(2)
        self.configure_backup(3)
        token = self.store.get(1)["token"]
        first, second = self.base_manager.order
        _, old = self.registry.failover_for(token, first)
        _, shared = self.registry.failover_for(second_token, first)
        self.assertIs(dict(old)[3], dict(shared)[3])
        _, new = self.registry.failover_for(token, second)
        self.assertEqual([slot for slot, _ in new], [1])
        self.assertFalse(dict(shared)[2].gateway.stop.is_set())
        self.assertFalse(dict(shared)[3].gateway.stop.is_set())
        _, following = self.registry.failover_for(second_token, second)
        self.assertIn(3, dict(following))
        self.assertTrue(dict(shared)[3].gateway.stop.is_set())

    def test_retune_frees_guest_place_for_another_viewer(self):
        second_token = self.configure_backup(2)
        third_token = self.configure_backup(3)
        first, second = self.base_manager.order
        primary = self.store.get(1)["token"]
        third = self.registry.resolve(third_token)[0]
        self.fill_cache(third.start(first), "third")
        route = f"channel/{first}/index.m3u8"
        with self.request(primary, route) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.registry.existing_failover(primary, first).source_slot, 3)
        self.registry.failover_for(primary, second)
        with self.request(second_token, route) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.registry.existing_failover(second_token, first).source_slot, 3)
        report = self.admin_state().gateway_status()["multi_cdn"]
        self.assertEqual(report[0]["source_viewer_load"]["3"], 1)

    def test_expired_segment_url_cannot_read_native_or_reopened_timeline(self):
        token = self.store.get(1)["token"]
        cid = self.base_manager.order[0]
        worker = self.base_manager.start(cid)
        self.fill_cache(worker, "old")
        route = f"channel/{cid}/index.m3u8"

        def first_segment():
            with self.request(token, route) as response:
                return next(line for line in response.read().decode().splitlines()
                            if line.startswith("/"))

        def assert_expired(url):
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(self.base + url)
            self.assertEqual(error.exception.code, 404)
            error.exception.close()

        old_url = first_segment()
        with urllib.request.urlopen(self.base + old_url) as response:
            self.assertEqual(response.read(), b"old-3")
        self.registry.existing_failover(token, cid).last_request -= 100
        with self.request(token, "status"):
            pass
        assert_expired(old_url)
        self.fill_cache(worker, "new")
        new_url = first_segment()
        self.assertNotEqual(new_url, old_url)
        assert_expired(old_url)
        with urllib.request.urlopen(self.base + new_url) as response:
            self.assertEqual(response.read(), b"new-3")
        (self.store.directory / "multicdn.disabled").touch()
        assert_expired(new_url)
        raw_url = first_segment()
        with urllib.request.urlopen(self.base + raw_url) as response:
            self.assertTrue(response.read().startswith(b"new-"))

    def test_idle_tuning_cannot_republish_same_worker_window(self):
        token = self.store.get(1)["token"]
        cid = self.base_manager.order[0]
        worker = self.base_manager.start(cid)
        self.fill_cache(worker, "old")
        route = f"channel/{cid}/index.m3u8"
        with self.request(token, route) as response:
            self.assertEqual(response.status, 200)
        self.registry.existing_failover(token, cid).last_request -= 50
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request(token, route)
        self.assertEqual(error.exception.code, 503)
        error.exception.close()

    def test_inline_regions_match_across_reordered_catalogues_and_keep_public_ids(self):
        from iptv_multi import channels_from_entries
        def regional_playlist(regions):
            return "#EXTM3U\n" + "".join(
                f'#EXTINF:-1 group-title="{region}",News\nhttps://provider.example/{region}\n'
                for region in regions)
        home = self.configure_backup(1, regional_playlist(["East", "West"]))
        self.configure_backup(2, regional_playlist(["West", "East"]))
        manager = self.registry.resolve(home)[0]
        legacy_ids = [c.id for c in channels_from_entries([
            ("News", "", "https://provider.example/East"),
            ("News", "", "https://provider.example/West")])]
        self.assertEqual(manager.order, legacy_ids)
        for cid, region in zip(legacy_ids, ("East", "West")):
            _, sources = self.registry.failover_for(home, cid)
            self.assertEqual(dict(sources)[2].channel.url, f"https://provider.example/{region}")
            self.assertEqual(manager.channels[cid].group, region)

    def test_duplicate_same_name_and_group_in_either_catalogue_skips_backup(self):
        entry = '#EXTINF:-1 group-title="East",News\nhttps://provider.example/news\n'
        for home_count, backup_count in ((2, 1), (1, 2), (2, 2)):
            with self.subTest(home=home_count, backup=backup_count):
                home = self.configure_backup(1, "#EXTM3U\n" + entry * home_count)
                self.configure_backup(2, "#EXTM3U\n" + entry * backup_count)
                manager = self.registry.resolve(home)[0]
                for cid in manager.order:
                    _, sources = self.registry.failover_for(home, cid)
                    self.assertEqual([slot for slot, _ in sources], [1])
                    self.assertEqual(sources[0][1].channel.id, cid)

    def test_refresh_reordering_inline_regions_cannot_reuse_wrong_live_worker(self):
        east = '#EXTINF:-1 group-title="East",News\nhttps://provider.example/east\n'
        west = east.replace("East", "West").replace("east", "west")
        original = "#EXTM3U\n" + east + west
        home = self.configure_backup(1, original)
        second = self.configure_backup(2, original)
        manager = self.registry.resolve(second)[0]
        manager.start(manager.order[0])
        with patch("iptv_profile_jobs.download_playlist", return_value="#EXTM3U\n" + west + east):
            generate_for_slot(self.store, 2, refresh_m3u=True, m3u_only=True)
        owner = self.registry.resolve(home)[0]
        _, sources = self.registry.failover_for(home, owner.order[1])
        self.assertEqual(dict(sources)[2].channel.url, "https://provider.example/west")

    def test_idle_tv_status_hides_standby_that_admin_can_inspect(self):
        home = self.store.get(1)["token"]
        idle = self.configure_backup(2)
        cid = self.base_manager.order[0]
        self.registry.failover_for(home, cid)
        for headers in ({}, {"Authorization": f"Bearer {idle}"}):
            req = urllib.request.Request(f"{self.base}/{idle}/status", headers=headers)
            with urllib.request.urlopen(req) as response:
                report = json.load(response)
            self.assertEqual(report["streams"], [])
            self.assertEqual(report["active_streams"], 0)
            self.assertNotIn(cid, json.dumps(report))
            self.assertNotIn("Channel A", json.dumps(report))
        status = self.admin_state().gateway_status()
        details = [row for row in status["streams"] if row["profile_slot"] == 2]
        self.assertEqual([(row["id"], row["standby"]) for row in details], [(cid, True)])

    def admin_state(self):
        from iptv_admin import AdminState
        return AdminState(self.legacy, self.legacy_epg, self.server.server_port,
                          self.legacy_token, "admin-test-password", profiles_dir=self.store.directory)

    def test_monitor_attributes_shared_source_to_its_viewers_and_respects_guest_place(self):
        tokens = [self.store.get(1)["token"], self.configure_backup(2), self.configure_backup(3)]
        cid = self.base_manager.order[0]
        _, workers = self.registry.failover_for(tokens[1], cid)
        self.fill_cache(dict(workers)[3], "third")
        route = f"channel/{cid}/index.m3u8"
        with self.request(tokens[1], route):
            pass
        self.fill_cache(dict(workers)[1], "first")
        with self.request(tokens[0], route):
            pass
        admin = self.admin_state()
        for expected_viewers in ([2], [2, 3]):
            if 3 in expected_viewers:
                with self.request(tokens[2], route):
                    pass
            data = admin.overview()
            first = next(row for row in data["multi_cdn"] if row["home_cabinet"] == 1)
            third = next(s for s in first["sources"] if s["cabinet"] == 3)
            self.assertTrue(third["guest_full"])
            self.assertTrue(third["fresh"])
            self.assertEqual(first["source_viewer_load"]["3"], len(expected_viewers))
            stream = next(s for s in data["streams"] if s["profile_slot"] == 3)
            self.assertEqual(stream["viewers"], expected_viewers)
            self.assertEqual(stream["standby"], 3 not in expected_viewers)
        with self.request(tokens[0], "status?scope=cabinets") as response:
            private = json.load(response)
        self.assertNotIn("cabinet_statuses", private)
        self.assertNotIn("guest_full", json.dumps(private))

    def test_admin_channel_history_outlives_video_and_resumes_without_duplicate_events(self):
        token = self.store.get(1)["token"]
        self.configure_backup(2)
        cid = self.base_manager.order[0]
        mux, workers = self.registry.failover_for(token, cid)
        for _, worker in workers:
            self.fill_cache(worker, "video")
        route = f"channel/{cid}/index.m3u8"
        with self.request(token, route):
            pass
        workers[0][1].gateway.last_segment_download -= 60
        mux.last_switch -= 30
        mux.last_progress -= 30
        with self.request(token, route):
            pass
        admin = self.admin_state()
        before = admin.overview()["multi_cdn"][0]
        self.assertEqual(before["switches"], 1)
        mux.last_request -= 71
        rows = admin.overview()["multi_cdn"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["switch_history"], before["switch_history"])
        self.assertFalse(rows[0]["tuned"])
        self.assertIsNone(self.registry.existing_failover(token, cid))
        self.fill_cache(workers[0][1], "new")
        with self.request(token, route):
            pass
        current, = admin.overview()["multi_cdn"]
        self.assertEqual(current["switches"], 1)
        self.assertEqual(current["switch_history"][1:], before["switch_history"])

    def test_old_channel_mux_is_reclaimed_to_limit_cache_growth(self):
        playlist = ("#EXTM3U\n"
                    "#EXTINF:-1,News\nhttps://cdn.example/news\n"
                    "#EXTINF:-1,Movies\nhttps://cdn.example/movies\n")
        with patch("iptv_profiles.download_playlist", return_value=playlist):
            self.store.update(1, "Основной", "https://provider.example/playlist")
        token = self.store.get(1)["token"]
        manager = self.registry.resolve(token)[0]
        ids = list(manager.channels)
        old_mux, _ = self.registry.failover_for(token, ids[0])
        old_mux.last_request -= 100
        new_mux, _ = self.registry.failover_for(token, ids[1])
        self.assertIsNot(new_mux, old_mux)
        self.assertIsNone(self.registry.existing_failover(token, ids[0]))
        self.assertIs(self.registry.existing_failover(token, ids[1]), new_mux)

    def test_primary_vf_channel_uses_three_cdns_without_changing_tv_links(self):
        """Real HTTP path keeps one TV link and never exposes CDN URLs."""
        from collections import OrderedDict
        for slot in (1, 2, 3):
            playlist = ("#EXTM3U\n"
                        "#EXTINF:-1 group-title=\"VF\",VF Теория большого взрыва\n"
                        f"https://cdn{slot}.example/PRIVATE_{slot}/index.m3u8\n")
            with patch("iptv_profiles.download_playlist", return_value=playlist):
                row, changed = self.store.update(
                    slot, f"CDN-{slot}", f"https://provider{slot}.example/M3U_KEY_{slot}")
            self.assertTrue(changed)
        owner_token = self.store.get(1)["token"]
        backup_token = self.store.get(2)["token"]
        manager = self.registry.resolve(owner_token)[0]
        cid = next(iter(manager.channels))
        secondary_id = next(iter(self.registry.resolve(backup_token)[0].channels))
        secondary_pilot = self.registry.failover_for(backup_token, secondary_id)
        self.assertIsNotNone(secondary_pilot)
        self.assertEqual(secondary_pilot[0].home_slot, 2)
        pilot = self.registry.failover_for(owner_token, cid)
        self.assertIsNotNone(pilot)
        mux, candidates = pilot
        self.assertEqual([slot for slot, _ in candidates], [1, 2, 3])
        for slot, stream in candidates:
            gateway = stream.gateway
            now = time.time()
            with gateway.lock:
                gateway.cache = OrderedDict(
                    (i, (6.0, f"VIDEO_CDN_{slot}_{i}".encode()))
                    for i in range(100, 106))
                gateway.latest = 105
                gateway.target = 6.0
                gateway.last_progress = now
                gateway.last_segment_download = now
                gateway._fast_start_at = time.monotonic() - 2
        with self.request(owner_token, f"channel/{cid}/index.m3u8") as response:
            first_manifest = response.read().decode()
        self.assertIn(f"/{owner_token}/channel/{cid}/segment/{mux.generation}.1.ts", first_manifest)
        self.assertNotIn("PRIVATE_1", first_manifest)
        self.assertNotIn("M3U_KEY_1", first_manifest)
        with self.request(owner_token, f"channel/{cid}/segment/{mux.generation}.1.ts") as response:
            self.assertEqual(response.read(), b"VIDEO_CDN_1_100")
        self.assertEqual(mux.source_slot, 1)
        # Trigger a source stall and verify a stable virtual media sequence.
        with candidates[0][1].gateway.lock:
            candidates[0][1].gateway.last_progress -= 90
            candidates[0][1].gateway.last_segment_download -= 90
        mux.last_switch = time.monotonic() - 25
        mux.last_progress -= 30
        with self.request(owner_token, f"channel/{cid}/index.m3u8") as response:
            next_manifest = response.read().decode()
        self.assertIn("#EXT-X-DISCONTINUITY", next_manifest)
        self.assertIn(f"/{owner_token}/channel/{cid}/segment/{mux.generation}.4.ts", next_manifest)
        with self.request(owner_token, f"channel/{cid}/segment/{mux.generation}.4.ts") as response:
            self.assertEqual(response.read(), b"VIDEO_CDN_2_100")
        self.assertEqual(mux.source_slot, 2)
        with self.request(owner_token, "status") as response:
            live = json.load(response)
        self.assertEqual(live["multi_cdn"][0]["selected_cabinet"], 2)
        self.assertEqual(live["multi_cdn"][0]["switches"], 1)
        self.assertNotIn("PRIVATE_", json.dumps(live))
        self.assertNotIn("M3U_KEY_", json.dumps(live))
        # Operator can disable the pilot without deleting M3U or changing keys.
        (self.store.directory / "multicdn.disabled").touch()
        self.assertIsNone(self.registry.failover_for(owner_token, cid))
        self.assertIsNone(self.registry.existing_failover(owner_token, cid))


if __name__ == "__main__":
    unittest.main()
