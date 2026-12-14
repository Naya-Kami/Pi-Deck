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
