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
        value = self.responses.get(path.split("/")[-1], 404)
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
