"""Rendered multi-cabinet dashboard regression, using the local HTTP gateway fixtures."""
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
import shutil
import threading
import unittest

import test_profiles
from iptv_admin import make_admin_handler

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Rendered UI test requires Playwright and Chromium")
class MultiViewUiTests(unittest.TestCase):
    def test_all_admin_views_use_the_same_dark_shell_and_fit_the_viewport(self):
        fixture = test_profiles.ThreeCabinetTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        state = fixture.admin_state()
        state.password = "local-theme-test-password-only"
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_admin_handler(state, secure_cookies=False))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        views = ("overview", "stability", "cdn", "channels", "epg", "tv", "history", "incidents", "system")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=shutil.which("chromium") or shutil.which("google-chrome"))
            page = browser.new_page(viewport={"width": 1140, "height": 830})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            with page.expect_response("**/admin/api/session"):
                page.goto(f"http://127.0.0.1:{server.server_port}/admin/")
            expect(page.locator("body")).to_have_css("background-color", "rgb(27, 38, 47)")
            page.locator("#password").fill(state.password)
            page.locator("#login-button").click()
            expect(page.locator("#app")).to_be_visible()
            expect(page.locator("#overall-status")).to_contain_text("Шлюз")
            expect(page.locator("#topology-map")).to_be_visible()
            expect(page.locator(".nav-button.active")).to_have_css("background-image", "linear-gradient(rgb(82, 126, 152), rgb(49, 91, 118) 55%, rgb(38, 83, 109))")
            for width in (1140, 768, 390, 320):
                page.set_viewport_size({"width": width, "height": 830})
                for name in views:
                    with self.subTest(width=width, view=name):
                        page.locator(f".nav-button[data-target='{name}']").click()
                        view = page.locator(f"#view-{name}")
                        expect(view).to_be_visible()
                        expect(page.locator(".workspace")).to_have_css("background-color", "rgb(27, 38, 47)")
                        self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
                                        f"{name} overflows at {width}px")
                        bounds = view.locator("h1").bounding_box()
                        shell = page.locator(".workspace").bounding_box()
                        self.assertLessEqual(bounds["x"] - shell["x"], 41)
            self.assertEqual(errors, [])
            browser.close()

    def test_overview_separates_stale_playlist_from_fresh_source_and_no_data(self):
        fixture = test_profiles.ThreeCabinetTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        state = fixture.admin_state()
        state.password = "local-overview-test-password"
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_admin_handler(state, secure_cookies=False))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        data = state.overview()
        data.update(gateway_online=True, channels=2774, active_streams=2, max_streams=7,
                    upstream_requests_active=3, upstream_request_limit=7, upstream_requests_waiting=2)
        send_overview = {"status": 200}
        data["resources"] = {"sampled_at": 1000, "vps": {"cpu_percent": 20, "cores": 4,
                             "rx_bytes_per_second": 1024, "tx_bytes_per_second": 2048}}
        data["multi_cdn"] = [
            {"home_cabinet": 1, "selected_cabinet": 1, "channel": "Bridge Hits HD", "tuned": True,
             "last_playlist_progress_seconds": 94, "sources": [{"cabinet": 1, "fresh": True}, {"cabinet": 2, "fresh": True, "guest_full": False}, {"cabinet": 4, "fresh": True, "guest_full": True}, {"cabinet": 5, "fresh": True}],
             "viewer_devices": [{"name": "Кристина", "identified": True}, {"name": "Второй ТВ", "identified": True}]},
            {"home_cabinet": 2, "selected_cabinet": 2, "channel": "Первый канал", "tuned": True,
             "last_playlist_progress_seconds": 4, "sources": [{"cabinet": 2, "fresh": True}]},
            {"home_cabinet": 3, "selected_cabinet": 3, "channel": "Классика", "tuned": True,
             "last_playlist_progress_seconds": None, "sources": [{"cabinet": 3, "fresh": True}]},
        ]
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=shutil.which("chromium") or shutil.which("google-chrome"))
            page = browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.route("**/admin/api/overview", lambda route: route.fulfill(
                status=send_overview["status"], json=data if send_overview["status"] == 200 else {}
            ))
            with page.expect_response("**/admin/api/session"):
                page.goto(f"http://127.0.0.1:{server.server_port}/admin/")
            page.locator("#password").fill(state.password)
            page.locator("#login-button").click()
            expect(page.locator("#overview-delayed")).to_have_text("1")
            expect(page.locator(".viewer-tile[data-delayed='true']")).to_have_count(2)
            expect(page.get_by_text("Плейлист обновляется", exact=True)).to_have_count(1)
            expect(page.get_by_text("Нет замера", exact=True)).to_have_count(1)
            expect(page.locator("#overview-viewers")).to_have_text("4")
            expect(page.locator("#map-sources [data-slot='1']")).to_contain_text("Выбран")
            expect(page.locator("#map-sources [data-slot='2']")).to_contain_text("Резерв")
            expect(page.locator("#map-sources [data-slot='4']")).to_have_attribute("data-health", "unavailable")
            expect(page.locator("#map-sources [data-slot='5']")).to_have_attribute("data-health", "unknown")
            expect(page.locator("#map-viewers .topology-node")).to_have_count(4)
            expect(page.locator("#map-viewers [data-health='delayed']")).to_have_count(2)
            expect(page.locator("#map-viewers [data-health='unknown']")).to_have_count(1)
            expect(page.locator("#cpu-history")).to_have_attribute("data-samples", "1")
            data["resources"]["sampled_at"] = 1015
            data["resources"]["vps"]["cpu_percent"] = 45
            page.locator("#refresh-button").click()
            expect(page.locator("#cpu-history")).to_have_attribute("data-samples", "2")
            expect(page.locator("#cpu-history polyline")).to_have_attribute("points", "0,80 100,55")
            page.locator("#refresh-button").click()
            expect(page.locator("#cpu-history")).to_have_attribute("data-samples", "2")
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertLess(page.locator("#cdn-pilot-panel").bounding_box()["y"],
                            page.locator("#metric-channels").bounding_box()["y"])
            page.locator("#overview-alert").click()
            expect(page.locator("#view-incidents")).to_be_visible()
            page.locator(".nav-button[data-target='overview']").click()
            expect(page.locator("#view-overview")).to_be_visible()
            data["multi_cdn"] = [data["multi_cdn"][-1]]
            page.locator("#refresh-button").click()
            expect(page.locator("#overview-delayed")).to_have_text("—")
            data["multi_cdn"] = []
            page.locator("#refresh-button").click()
            expect(page.get_by_text("Нет активных сессий Multi-CDN", exact=True)).to_be_visible()
            data["streams"] = [{"name": "Обычный HLS", "viewers": [1], "ready": True}]
            page.locator("#refresh-button").click()
            expect(page.get_by_text("Обычный HLS", exact=True)).to_be_visible()
            expect(page.get_by_text("Нет активных сессий Multi-CDN", exact=True)).to_be_visible()
            expect(page.get_by_text("Сейчас никто не смотрит", exact=True)).to_have_count(0)
            expect(page.locator("#overview-viewers")).to_have_text("0")
            expect(page.locator("#metric-streams")).to_have_text("3")
            expect(page.locator("#metric-queue")).to_have_text("2")
            send_overview["status"] = 503
            page.locator("#refresh-button").click()
            expect(page.locator("#connection-error")).to_be_visible()
            expect(page.locator("#overview-viewers")).to_have_text("—")
            expect(page.locator("#overview-delayed")).to_have_text("—")
            expect(page.locator("#metric-streams")).to_have_text("—")
            expect(page.locator("#metric-queue")).to_have_text("—")
            expect(page.locator("#metric-capacity")).to_have_text("")
            expect(page.get_by_text("Текущие просмотры неизвестны", exact=True)).to_be_visible()
            expect(page.locator("#map-gateway")).to_contain_text("Нет связи")
            expect(page.locator("#map-viewers .topology-node")).to_have_count(0)
            expect(page.locator("#map-sources .topology-node")).to_have_count(0)
            expect(page.locator("#cpu-history")).to_have_attribute("data-samples", "0")
            page.set_viewport_size({"width": 320, "height": 780})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertEqual(errors, [])
            browser.close()

    def test_concurrent_viewers_keep_their_channel_and_recover_from_a_failed_poll(self):
        fixture = test_profiles.ThreeCabinetTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        tokens = [fixture.store.get(1)["token"], fixture.configure_backup(2), fixture.configure_backup(3)]
        first, second = fixture.base_manager.order
        requests = list(zip(tokens, (first, first, second)))
        for token, cid in requests:
            worker = fixture.registry.resolve(token)[0].start(cid)
            fixture.fill_cache(worker, "local-video")

        def watch(request):
            token, cid = request
            with fixture.request(token, f"channel/{cid}/index.m3u8") as response:
                return response.status

        with ThreadPoolExecutor(max_workers=3) as pool:
            self.assertEqual(list(pool.map(watch, requests)), [200, 200, 200])

        state = fixture.admin_state()
        state.password = "local-ui-test-password-for-login"
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_admin_handler(state, secure_cookies=False))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)

        with sync_playwright() as playwright:
            chrome = shutil.which("chromium") or shutil.which("google-chrome")
            browser = playwright.chromium.launch(executable_path=chrome)
            page = browser.new_page(viewport={"width": 390, "height": 844})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{server.server_port}/admin/")
            page.locator("#password").fill(state.password)
            page.locator("#login-button").click()
            cards = page.locator("#cdn-sources .cdn-session")
            expect(cards).to_have_count(3)
            for slot, channel in enumerate(("Channel A", "Channel A", "Channel B"), start=1):
                card = page.locator(f"#cdn-sources button[data-home='{slot}']")
                expect(card).to_contain_text(channel)
            cards.nth(2).click()
            expect(page.locator("#cdn-channel-help")).to_contain_text("Сейчас смотрят: Channel B")
            expect(page.locator("#cdn-monitor-selected")).to_have_text("TV 3")
            page.locator("#cdn-cabin-switch [data-slot='2']").click()
            expect(page.locator("#cdn-channel-help")).to_contain_text("Сейчас смотрят: Channel A")
            expect(page.locator("#cdn-monitor-selected")).to_have_text("TV 2")

            endpoint = "**/admin/api/overview"
            page.route(endpoint, lambda route: route.fulfill(status=503, json={}))
            page.locator("#refresh-button").click()
            expect(page.locator("#connection-error")).to_be_visible()
            expect(page.locator("#cdn-monitor-status")).to_contain_text("Нет связи")
            expect(page.locator("#cdn-monitor-selected")).to_have_text("—")
            expect(page.locator(".cdn-cabin-online")).to_have_count(0)
            page.unroute(endpoint)
            page.locator("#refresh-button").click()
            expect(page.locator("#connection-error")).to_be_hidden()
            expect(page.locator("#cdn-monitor-selected")).to_have_text("TV 2")
            expect(page.locator(".cdn-cabin-online")).to_have_count(3)
            expect(page.locator("#cdn-cabin-switch button")).to_have_count(5)
            page.locator("#cdn-cabin-switch [data-slot='5']").click()
            expect(page.locator("#cdn-monitor-selected")).to_have_text("—")
            self.assertEqual(errors, [])
            browser.close()

    def test_shared_cabinet_cards_rename_and_open_the_correct_channel(self):
        fixture = test_profiles.ThreeCabinetTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        token = fixture.enable_primary_multi_output()
        first, second = fixture.base_manager.order
        for cid, device in ((first, "parents"), (second, "mine"), (first, "third")):
            fixture.fill_cache(fixture.base_manager.start(cid), "local-video")
            self.assertEqual(fixture.fetch_manifest(token, cid, device)[0], 200)
        state = fixture.admin_state()
        state.password = "local-ui-test-password-for-login"
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_admin_handler(state, secure_cookies=False))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with sync_playwright() as playwright:
            chrome = shutil.which("chromium") or shutil.which("google-chrome")
            browser = playwright.chromium.launch(executable_path=chrome)
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(f"http://127.0.0.1:{server.server_port}/admin/")
            page.locator("#password").fill(state.password)
            page.locator("#login-button").click()
            expect(page.locator("#cdn-sources .cdn-session")).to_have_count(3)
            expect(page.locator("#cdn-viewer-count")).to_have_text("Телевизоров · 3")
            expect(page.locator("#viewer-summary")).to_contain_text("Входящих потоков: 2")
            expect(page.locator("#metric-streams")).to_have_text("0")
            expect(page.locator("#metric-queue")).to_have_text("0")
            tile = page.locator(f'.viewer-tile:has(button[data-channel="{second}"])')
            expect(tile).to_contain_text("Channel B")
            page.once("dialog", lambda dialog: dialog.accept("Мой телевизор"))
            previews = page.locator("button[data-preview]").evaluate_all("(buttons) => buttons.map(b => b.dataset.preview)")
            self.assertEqual(len(set(previews)), 3)
            tile.locator("button[data-viewer]").click()
            expect(tile.locator(".viewer-name")).to_have_text("Мой телевизор")
            tile.locator(".cdn-session").click()
            expect(page.locator("#cdn-channel-help")).to_contain_text("Сейчас смотрят: Channel B")
            self.assertEqual(errors, [])
            browser.close()
