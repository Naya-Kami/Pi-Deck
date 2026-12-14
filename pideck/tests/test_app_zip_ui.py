"""Exercise the actual trial HTML in Chromium with simulated admin responses only."""
import io
import json
import os
from pathlib import Path
import shutil
import unittest
from urllib.parse import urlsplit
from zipfile import ZipFile

from playwright.sync_api import expect, sync_playwright

HTML = Path(__file__).parents[1] / "static" / "samples.html"
ADMIN = "http://127.0.0.1:8091/"
PREVIEW = "http://127.0.0.1:51329/"


def status(runtime=None, languages=(), running=False, **kwargs):
    return dict(ok=True, ready=runtime is not None, running=running,
                runtime=runtime, detected_languages=list(languages),
                preview_url=PREVIEW if running else None, **kwargs)


def fixture_zip(*paths):
    payload = io.BytesIO()
    with ZipFile(payload, "w") as archive:
        for path in paths:
            archive.writestr(path, "fixture")
    return {"name": "my-app.zip", "mimeType": "application/zip", "buffer": payload.getvalue()}


class AppZipPanelTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pw = sync_playwright().start()
        cls.browser = cls.pw.chromium.launch(
            executable_path=os.getenv("PIDECK_TEST_CHROMIUM") or shutil.which("chromium"))

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.pw.stop()

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 375, "height": 812})
        self.page.set_default_timeout(3500)
        self.addCleanup(self.page.close)
        self.errors = []
        self.calls = []
        self.reply = (200, status())
        self.page.on("pageerror", lambda error: self.errors.append(str(error)))
        self.page.route("**/*", self.route)
        self.page.goto(ADMIN)

    def tearDown(self):
        self.assertFalse(self.errors)

    def route(self, route):
        req = route.request
        path = urlsplit(req.url).path
        if req.url == ADMIN:
            return route.fulfill(path=HTML, content_type="text/html; charset=utf-8")
        if path == "/api/auth/login":
            return route.fulfill(json={"ok": True, "token": "trial-fixture"})
        if path == "/api/auth/logout":
            return route.fulfill(json={"ok": True})
        if path == "/api/dynamic-samples":
            return route.fulfill(json={"ok": True, "language": "python", "active": None, "count": 0})
        if path in ("/api/app-zip", "/api/app-zip/upload"):
            self.calls.append((req.method, path, req.headers, req.post_data_buffer))
            return route.fulfill(status=self.reply[0], json=self.reply[1])
        self.errors.append("unexpected request: " + req.url)
        return route.fulfill(status=404)

    def login(self, enabled=True):
        self.page.locator("#loginPassword").fill("trial fixture only")
        self.page.locator("#loginBtn").click()
        expect(self.page.locator("#appZipPanel" if enabled else "#samplePanel")).to_be_visible()
        expect(self.page.locator("#samplePanel" if enabled else "#appZipPanel")).to_be_hidden()

    def upload(self, payload, response, code=200):
        self.reply = code, response
        self.page.locator("#appZipFile").set_input_files(payload)
        self.page.locator("#appZipUpload").click()
        expect(self.page.locator("#appZipStatus")).to_be_enabled()
        method, path, headers, body = self.calls[-1]
        self.assertEqual((method, path), ("POST", "/api/app-zip/upload"))
        self.assertEqual(headers["content-type"], "application/zip")
        self.assertEqual(headers["authorization"], "Bearer trial-fixture")
        self.assertEqual(body, payload["buffer"])

    def test_stage_confirm_start_stop_and_replace(self):
        self.login()
        self.assertEqual(self.calls[0][:2], ("GET", "/api/app-zip"))
        self.assertEqual(self.page.locator("select:visible").count(), 0)
        for width in (320, 375, 768):
            self.page.set_viewport_size({"width": width, "height": 700})
            self.assertFalse(self.page.evaluate("document.body.scrollWidth > innerWidth"))
        languages = ["HTML", "JavaScript", "Python"]
        self.upload(fixture_zip("public/index.html", "public/app.js", "app.py"), status("python", languages))
        expect(self.page.locator("#appZipLanguages")).to_have_text("HTML、JavaScript、Python")
        expect(self.page.locator("#appZipRuntime")).to_have_text("Python")
        start = self.page.locator("#appZipStart")
        expect(start).to_be_disabled()
        self.assertEqual(len(self.calls), 2)
        self.reply = 200, status("python", languages, True)
        self.page.locator("#appZipOwnership").check()
        start.click()
        preview = self.page.locator("#appZipPreview")
        expect(preview).to_be_visible()
        expect(preview).to_have_attribute("href", PREVIEW)
        expect(preview).to_have_attribute("rel", "noopener noreferrer")
        expect(self.page.locator("#appZipFile")).to_be_disabled()
        self.assertEqual(json.loads(self.calls[-1][-1]), {"action": "start"})
        self.reply = 200, status("python", languages)
        self.page.locator("#appZipStop").click()
        expect(preview).to_be_hidden()
        expect(self.page.locator("#appZipFile")).to_be_enabled()
        self.assertEqual(json.loads(self.calls[-1][-1]), {"action": "stop"})
        self.upload(fixture_zip("index.html", "app.js"), status("static", ["HTML", "JavaScript"]))
        expect(self.page.locator("#appZipRuntime")).to_contain_text("静的サイト")
        expect(start).to_be_disabled()
        self.assertIsNone(preview.get_attribute("href"))

    def test_ambiguous_backend_is_not_guessed(self):
        self.login()
        reply = status(languages=["HTML", "Python", "Node.js"])
        reply.update(ok=False, error="複数の入口があります。1 つだけにしてください。")
        self.upload(fixture_zip("app.py", "server.mjs", "public/index.html"), reply, 400)
        expect(self.page.locator("#appZipMessage")).to_contain_text("複数の入口")
        expect(self.page.locator("#appZipLanguages")).to_have_text("HTML、Python、Node.js")
        expect(self.page.locator("#appZipRuntime")).to_have_text("未判定")
        expect(self.page.locator("#appZipStart")).to_be_disabled()

    def test_disabled_mode_is_fixed_counter_only(self):
        self.reply = 404, {"error": "Not found"}
        self.login(enabled=False)
        expect(self.page.locator("#sampleMessage")).to_contain_text("停止中")
        expect(self.page.locator("#sampleLanguage")).to_be_visible()

    def test_invalid_preview_hidden_status_recovery_and_lock(self):
        self.reply = 200, dict(status("node", ["HTML", "Node.js"], True), preview_url=ADMIN)
        self.login()
        expect(self.page.locator("#appZipPreview")).to_be_hidden()
        expect(self.page.locator("#appZipStop")).to_be_enabled()
        self.reply = 200, status("node", ["HTML", "Node.js"], True)
        self.page.locator("#appZipStatus").click()
        expect(self.page.locator("#appZipPreview")).to_be_visible()
        self.page.locator("#lockNowBtn").click()
        expect(self.page.locator("#appZipPanel")).to_be_hidden()
        self.assertIsNone(self.page.locator("#appZipPreview").get_attribute("href"))
        self.assertEqual(self.page.locator("#appZipFile").input_value(), "")

    def test_language_labels_and_auth_expiry(self):
        self.login()
        for runtime, name in [("node", "Node.js"), ("php", "PHP"), ("ruby", "Ruby"),
                              ("perl", "Perl"), ("typescript", "TypeScript")]:
            self.reply = 200, status(runtime, ["HTML", name])
            self.page.locator("#appZipStatus").click()
            expect(self.page.locator("#appZipRuntime")).to_contain_text(name)
        self.reply = 401, {"error": "session expired"}
        self.page.locator("#appZipStatus").click()
        expect(self.page.locator("#loginForm")).to_be_visible()
        expect(self.page.locator("#appZipPanel")).to_be_hidden()


if __name__ == "__main__":
    unittest.main()
