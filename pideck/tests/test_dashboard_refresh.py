"""Real dashboard + Chromium, with deterministic endpoint failures and no Docker."""
import os
from pathlib import Path
import shutil
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright


class DashboardRefreshTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            executable_path=os.getenv("PIDECK_TEST_CHROMIUM") or shutil.which("chromium"),
        )

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 375, "height": 812})
        self.addCleanup(self.page.close)
        self.errors = []
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.responses = {
            "system": {"server": {"host": "127.0.0.1", "port": 8090},
                       "runtime": {"engine": "docker"},
                       "metrics": {"model": "Test Pi", "cpu_percent": 9,
                                   "memory": {"percent": 21}, "disk": {"percent": 25},
                                   "temperature_c": 46, "uptime_seconds": 144}},
            "catalog": {"items": [{"id": "wiki", "name": "Wiki"}]},
            "apps": {"items": [{"name": "alpha", "image": "nginx", "status": "running", "category": "web"}]},
        }
        self.page.route("**/*", self.respond)

    def respond(self, route):
        path = urlsplit(route.request.url).path
        if path == "/":
            return route.fulfill(path=Path(__file__).parents[1] / "static" / "index.html",
                                 content_type="text/html; charset=utf-8")
        value = self.responses.get(path.removeprefix("/api/"), 404)
        if isinstance(value, int):
            return route.fulfill(status=value, json={})
        return route.fulfill(json=value)

    def open(self):
        self.page.goto("http://dashboard.test/")
        self.page.wait_for_function("!refreshing")
        self.assertFalse(self.errors)

    def refresh(self):
        self.page.evaluate("refreshAll(true)")
        self.assertFalse(self.errors)

    def text(self, element):
        return self.page.locator("#" + element).text_content()

    def hold_next_responses(self, *names):
        # Pause after the network reply, even if a later refresh aborts its request.
        # This tests stale completions, not just Chromium's cancellation behavior.
        self.page.evaluate("""names => {
            const original = window.fetch;
            const held = new Set(names);
            window.replies = [];
            window.fetch = async (url, options) => {
                if (!held.delete(url.pathname.slice(5))) return original(url, options);
                const response = await original(url, options);
                const body = await response.text();
                await new Promise(resolve => window.replies.push(resolve));
                return new Response(body, {status: response.status});
            };
            window.olderRefresh = refreshAll(true);
        }""", list(names))
        self.page.wait_for_function("n => window.replies.length === n", arg=len(names), timeout=3000)

    def release_responses(self):
        self.page.evaluate("() => { window.replies.forEach(resume => resume()); return window.olderRefresh; }")
        self.assertFalse(self.errors)

    def open_panel(self, view):
        self.page.locator(f'.dock-btn[data-view="{view}"]').click()
        self.page.wait_for_function("!panelController", timeout=2000)

    def wait_for_text(self, element, expected):
        self.page.wait_for_function("([id, value]) => document.getElementById(id).textContent.includes(value)",
                                    arg=[element, expected], timeout=2000)

    panels = [
        ("vpn", "tailscale/status", "tailscaleStatus", lambda name: {"items": [{"node_name": name, "state": "Running"}]}),
        ("security", "security/audit", "securityChecksList", lambda name: {"checks": [{"title": name, "passed": True}]}),
        ("settings", "setup/apps", "initialAppResults", lambda name: {"items": [{"id": name}]}),
    ]

    def test_visible_panel_updates_while_catalog_waits(self):
        self.open()
        for view, path, element, data in self.panels:
            with self.subTest(view=view):
                self.responses[path] = data("first")
                self.open_panel(view)
                self.assertIn("first", self.text(element))
                self.responses[path] = data("eager")
                self.hold_next_responses("catalog")
                self.wait_for_text(element, "eager")
                self.assertTrue(self.page.evaluate("refreshing.pending.has('catalog')"))
                self.release_responses()

    def test_setup_reconciles_pending_unavailable_and_fresh_apps(self):
        self.responses["setup/apps"] = {"items": [{"id": "docs", "status": "failed", "detail": "failed"}]}
        self.open()
        self.open_panel("settings")
        self.responses["apps"] = {"items": [{"name": "docs", "image": "nginx", "status": "running"}]}
        self.responses["catalog"] = {"items": [{"id": "docs", "name": "Documentation"}]}
        self.hold_next_responses("apps", "catalog")
        self.wait_for_text("initialAppResults", "確認中")
        self.assertNotIn("再試行", self.text("initialAppResults"))
        self.release_responses()
        self.assertIn("導入済み", self.text("initialAppResults"))
        self.assertIn("Documentation", self.text("initialAppResults"))
        self.responses["apps"] = 503
        self.refresh()
        self.assertIn("導入状況を確認できません", self.text("initialAppResults"))
        self.assertNotIn("再試行", self.text("initialAppResults"))
        self.assertNotIn("登録されていません", self.text("initialAppResults"))

    def test_superseded_panel_replies_and_401_are_discarded(self):
        self.open()
        for view, path, element, data in self.panels:
            with self.subTest(view=view):
                self.responses[path] = data("initial")
                self.open_panel(view)
                self.responses[path] = 401 if view == "security" else data("outdated")
                self.hold_next_responses(path)
                self.responses[path] = data("newest")
                self.refresh()
                self.release_responses()
                self.assertIn("newest", self.text(element))
                self.assertNotIn("outdated", self.text(element))
                self.assertTrue(self.page.locator("#loginBackdrop").is_hidden())

    def test_late_setup_reply_cannot_repopulate_locked_panel(self):
        self.responses["system"]["server"]["auth_enabled"] = True
        self.responses.update({"auth/logout": {}, "setup/apps": {"items": [{"id": "old"}]}})
        self.open()
        self.open_panel("settings")
        self.hold_next_responses("setup/apps")
        self.page.locator("#lockNowBtn").click()
        self.release_responses()
        self.assertTrue(self.page.locator("#loginBackdrop").is_visible())
        self.assertEqual("", self.text("initialAppResults"))
        self.assertTrue(self.page.evaluate("!panelController && !initialApps"))

    def test_supplement_timeout_is_visible_and_can_retry(self):
        self.open()
        self.page.evaluate("""() => {
            const schedule = window.setTimeout;
            window.setTimeout = (fn, ms, ...args) => schedule(fn, ms === 8000 ? 500 : ms, ...args);
        }""")
        for view, path, element, data in self.panels:
            with self.subTest(view=view):
                self.responses[path] = data("initial")
                self.open_panel(view)
                self.page.evaluate("""path => {
                    const original = window.fetch;
                    let intercept = true;
                    window.fetch = (url, options) => {
                        if (url.pathname === "/api/system") window.systemSignal = options.signal;
                        if (!intercept || url.pathname !== "/api/" + path) return original(url, options);
                        intercept = false;
                        window.panelSignal = options.signal;
                        return new Promise((_, reject) => options.signal.addEventListener("abort", () =>
                            reject(new DOMException("timeout", "AbortError")), {once: true}));
                    };
                }""", path)
                self.responses["system"]["metrics"]["cpu_percent"] += 1
                self.refresh()
                target = "securitySummaryCard" if view == "security" else element
                self.assertIn("タイムアウト", self.text(target))
                self.assertNotIn("initial", self.text(element))
                self.assertIn(str(self.responses["system"]["metrics"]["cpu_percent"]) + "%", self.text("metricsGrid"))
                self.assertTrue(self.page.evaluate("window.panelSignal.aborted && window.panelSignal !== window.systemSignal"))
                self.responses[path] = data("recovered")
                self.refresh()
                self.assertIn("recovered", self.text(element))

    def test_indeterminate_and_mixed_app_counts(self):
        apps = self.responses["apps"]["items"]
        apps[0]["status"] = "unknown"
        apps.append({"name": "vpn", "image": "tailscale", "status": "unknown", "category": "vpn"})
        self.open()
        self.assertIn("稼働数 未確認（2 件）", self.text("refreshSummary"))
        self.assertEqual("—", self.text("runningCountBadge"))
        self.assertIn("稼働数 未確認", self.text("ccGrid"))
        self.assertIn("接続状態 未確認", self.text("ccGrid"))
        self.assertNotIn("稼働中 0", self.text("ccGrid"))
        self.assertNotIn("未設定", self.text("ccGrid"))
        apps.append({"name": "bravo", "image": "nginx", "category": "web", "status": "running"})
        self.refresh()
        self.assertIn("稼働中 1 件・未確認 2 件", self.text("refreshSummary"))
        self.assertIn("稼働中 1 件・未確認 1 件", self.text("ccGrid"))
        self.assertEqual("1+", self.text("runningCountBadge"))
        apps[0]["status"] = "exited"
        apps[1]["status"] = "running"
        self.refresh()
        self.assertEqual("2", self.text("runningCountBadge"))
        self.assertNotIn("暗号化接続オンライン", self.text("ccGrid"))
        self.responses["system"]["metrics"]["tailscale_host"] = {"connected": True, "ip": "100.64.0.1"}
        self.refresh()
        self.assertIn("Tailscale 接続中", self.text("ccGrid"))

    def test_cpu_renders_before_slow_apps_and_catalog(self):
        self.open()
        self.responses["system"]["metrics"]["cpu_percent"] = 64
        self.hold_next_responses("apps", "catalog")
        self.page.wait_for_function("document.getElementById('metricsGrid').textContent.includes('64%')",
                                    timeout=2000)
        self.assertIn("稼働数 確認中", self.text("refreshSummary"))
        self.assertEqual("—", self.text("runningCountBadge"))
        self.assertNotIn("最新状態", self.text("toastStack"))
        self.release_responses()
        self.assertIn("稼働中 1 件", self.text("refreshSummary"))
        self.assertEqual([9, 64], self.page.evaluate("STATE.cpuHistory"))

    def test_superseded_replies_cannot_overwrite_or_lock(self):
        self.open()
        self.responses["system"]["metrics"]["cpu_percent"] = 77
        self.responses["catalog"] = 401
        self.hold_next_responses("system", "apps", "catalog")
        self.responses["system"]["metrics"]["cpu_percent"] = 36
        self.responses.update(apps={"items": []}, catalog={"items": []})
        self.page.set_viewport_size({"width": 1280, "height": 800})
        self.page.locator(".topbar-refresh-btn").click()
        self.page.wait_for_function("!refreshing", timeout=2000)
        self.release_responses()
        self.assertTrue(self.page.locator("#loginBackdrop").is_hidden())
        self.assertIn("36%", self.text("metricsGrid"))
        self.assertEqual([9, 36], self.page.evaluate("STATE.cpuHistory"))
        self.assertNotIn("alpha", self.text("homeAppsGrid"))

    def test_lock_cancels_late_results_and_relogin_starts_clean(self):
        self.responses["system"]["server"]["auth_enabled"] = True
        self.responses.update({"auth/logout": {}, "auth/login": {"token": "new-session"}, "setup/apps": {"items": []}})
        self.open()
        self.responses["system"]["metrics"]["cpu_percent"] = 91
        self.hold_next_responses("system", "apps")
        self.page.locator('.dock-btn[data-view="settings"]').click()
        self.page.locator("#lockNowBtn").click()
        self.release_responses()
        self.assertTrue(self.page.locator("#loginBackdrop").is_visible())
        self.assertEqual("", self.text("metricsGrid"))
        self.assertNotIn("alpha", self.text("homeAppsGrid"))
        self.assertEqual([], self.page.evaluate("STATE.cpuHistory"))
        self.responses["system"]["metrics"]["cpu_percent"] = 48
        self.page.locator("#loginPassword").fill("fixture passphrase")
        self.page.locator('[data-action="submit-login"]').click()
        self.page.wait_for_function("!refreshing && STATE.system?.metrics.cpu_percent === 48", timeout=2000)
        self.assertEqual([48], self.page.evaluate("STATE.cpuHistory"))
        self.assertTrue(self.page.locator("#loginBackdrop").is_hidden())
        self.assertFalse(self.errors)

    def test_mobile_quick_search(self):
        self.open()
        for width in [320, 375, 540, 768]:
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 667})
                button = self.page.get_by_role("button", name="クイック検索")
                self.assertTrue(button.locator("svg").is_visible())
                button.click()
                self.page.locator("#spotlightInput").fill("alpha")
                self.assertIn("alpha", self.text("spotlightResults"))
                self.page.keyboard.press("Escape")
                self.assertFalse(self.page.evaluate("document.body.scrollWidth > innerWidth"))
        self.assertFalse(self.errors)

    def test_secondary_failures_recovery_and_no_duplicate_metrics(self):
        self.open()
        self.assertIn("9%", self.text("metricsGrid"))
        self.responses["catalog"] = 503
        self.responses["system"]["metrics"]["cpu_percent"] = 37
        self.refresh()
        self.assertIn("37%", self.text("metricsGrid"))
        self.assertIn("カタログ", self.text("connectionMessage"))
        self.assertIn("Wiki", self.text("storeGrid"))
        self.assertIn("DOCKER", self.text("engineStatusText"))
        self.assertNotIn("最新状態", self.text("toastStack"))
        self.responses["apps"] = 500
        self.responses["system"]["metrics"]["cpu_percent"] = 42
        self.refresh()
        self.assertIn("42%", self.text("metricsGrid"))
        self.assertIn("alpha", self.text("homeAppsGrid"))
        self.assertIn("稼働数 未確認", self.text("refreshSummary"))
        self.assertEqual(self.text("runningCountBadge"), "—")
        self.assertFalse(self.page.evaluate("document.body.scrollWidth > innerWidth"))
        stamp = self.page.evaluate("STATE.refreshedAt.system")
        self.responses.update(system=503, apps={"items": []}, catalog={"items": []})
        self.refresh()
        self.assertIn("42%", self.text("metricsGrid"))
        self.assertIn(stamp + "（前回値）", self.text("refreshSummary"))
        self.assertIn("稼働中 0 件", self.text("refreshSummary"))
        self.assertEqual(self.page.evaluate("STATE.cpuHistory"), [9, 37, 42])
        self.responses["system"] = {"metrics": {}}
        self.refresh()
        self.assertIn("42%", self.text("metricsGrid"))
        self.responses.update(catalog=503, apps=503)
        self.refresh()
        self.assertIn("接続を再試行中", self.text("engineStatusText"))
        self.responses.update(system={"server": {"host": "localhost"}, "runtime": {"engine": "docker"},
                                      "metrics": {"memory": {}, "disk": {}, "cpu_percent": 63}},
                              apps={"items": []}, catalog={"items": []})
        self.page.locator('#connectionNotice [data-action="refresh"]').click()
        self.page.wait_for_function("!refreshing")
        self.assertIn("63%", self.text("metricsGrid"))
        self.assertTrue(self.page.locator("#connectionNotice").is_hidden())
        self.assertNotIn("前回値", self.text("refreshSummary"))

    def test_home_overview_and_collapsible_history(self):
        system = self.responses["system"]
        system["server"]["host"] = "0.0.0.0"
        system["metrics"].update(model="Raspberry Pi 5 Model B Rev 1.0",
                                 lan_ip="192.168.1.20", arch="aarch64",
                                 memory={"used_gb": 1.68, "total_gb": 8, "percent": 21},
                                 disk={"used_gb": 119.78, "total_gb": 479.12, "percent": 25})
        self.responses["apps"]["items"] *= 12
        self.open()
        self.assertIn("稼働中 12 件", self.text("refreshSummary"))
        self.assertIn("最終更新", self.text("refreshSummary"))
        cards = self.page.locator("#metricsGrid .metric-card")
        self.assertEqual(cards.count(), 4)
        for label in ["9%", "1.68 GB", "119.78 GB", "46 °C"]:
            self.assertIn(label, self.text("metricsGrid"))
        for width, height in [(375, 812), (375, 667), (320, 568), (1280, 800)]:
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": height})
                for selector in ["#refreshSummary", "#metricsGrid"]:
                    box = self.page.locator(selector).bounding_box()
                    self.assertGreaterEqual(box["y"], 0)
                    self.assertLessEqual(box["y"] + box["height"], height - 75)
                self.assertFalse(self.page.evaluate("document.body.scrollWidth > innerWidth"))
        self.page.set_viewport_size({"width": 375, "height": 667})
        details = self.page.locator("#hostDetails")
        self.assertTrue(self.page.locator("#homeLanCopy").is_hidden())
        self.assertTrue(self.page.locator("#sparkSvg").is_hidden())
        details.locator("summary").click()
        self.assertTrue(self.page.locator("#homeLanCopy").is_visible())
        self.assertIn("192.168.1.20:8090", self.text("homeLanCopy"))
        self.assertTrue(self.page.locator("#sparkSvg").is_visible())
        self.assertEqual(self.page.locator("#sparkSvg circle").count(), 2)
        system["metrics"].update(cpu_percent=None, temperature_c=None)
        self.refresh()
        self.assertTrue(details.evaluate("el => el.open"))
        self.assertIn("CPU 取得不可", self.text("sparkSummary"))
        self.assertNotIn("正常範囲", self.text("metricsGrid"))
        self.assertIn("取得不可", cards.filter(has_text="CPU温度").inner_text())
        self.assertFalse(self.page.evaluate("document.body.scrollWidth > innerWidth"))
        details.locator("summary").click()
        self.assertTrue(self.page.locator("#sparkSvg").is_hidden())

    def test_home_shortcuts(self):
        self.open()
        home = self.page.locator("#view-home")
        home.get_by_role("button", name="Web ページを作る", exact=True).first.click()
        self.assertTrue(self.page.locator("#pageForm").is_visible())
        self.page.keyboard.press("Escape")
        with self.page.expect_file_chooser(timeout=3000) as chooser:
            home.get_by_role("button", name="ZIP からサイトを公開", exact=True).click()
        self.assertEqual(chooser.value.element.get_attribute("id"), "deployZipInput")
        home.get_by_role("button", name="アプリを追加", exact=True).click()
        self.assertTrue(self.page.locator("#view-store").is_visible())
        self.assertFalse(self.errors)

    def test_first_failure_and_login_precedence(self):
        self.responses["apps"] = {}
        self.open()
        self.assertIn("未取得", self.text("connectionMessage"))
        self.assertIn("取得できません", self.text("homeAppsGrid"))
        self.assertIn("9%", self.text("metricsGrid"))
        self.responses["system"]["metrics"]["cpu_percent"] = 77
        self.responses.update(apps=503, catalog=401)
        self.refresh()
        self.assertTrue(self.page.locator("#loginBackdrop").is_visible())
        self.assertTrue(self.page.locator("#connectionNotice").is_hidden())
        self.assertIn("ログイン", self.text("engineStatusText"))
        self.assertNotIn("77%", self.text("metricsGrid"))


if __name__ == "__main__":
    unittest.main()
