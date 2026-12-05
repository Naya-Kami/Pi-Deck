"""Exercise the management buttons with a real container engine and Chromium."""

import io
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import create_server


def free_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def read_page(port):
    deadline = time.monotonic() + 10
    while True:
        try:
            with urlopen(f"http://127.0.0.1:{port}/", timeout=2) as response:
                return response.read().decode()
        except (OSError, URLError):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.1)


def site_zip(index, html):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(index, html)
    return {"name": "site.zip", "mimeType": "application/zip", "buffer": buffer.getvalue()}


class LiveBrowserTest(unittest.TestCase):
    def test_manage_and_publish_from_dashboard(self):
        unique = "browser-" + uuid.uuid4().hex[:10]
        site_name = "site-" + unique
        executable = os.environ.get("PIDECK_TEST_CHROMIUM") or shutil.which("chromium")
        with tempfile.TemporaryDirectory() as folder:
            with create_server("127.0.0.1", 0, Path(folder)) as server:
                if server.runtime.engine == "unavailable":
                    self.skipTest("Docker or Podman is required")
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with sync_playwright() as driver:
                        browser = driver.chromium.launch(executable_path=executable)
                        page = browser.new_page()
                        page.goto(f"http://127.0.0.1:{server.server_port}/")
                        self.exercise_dashboard(page, unique, site_name)
                        browser.close()
                finally:
                    server.shutdown()
                    thread.join()
                    for app in server.runtime.list_apps():
                        server.runtime._run_cmd(["rm", "-f", f"pideck-{app['name']}"], timeout=30)

    def exercise_dashboard(self, page, name, site_name):
        def nav(view):
            page.locator(f'.nav-item[data-view="{view}"]').click()

        def action(value):
            return page.locator(f'[data-action="{value}"]')

        first_port, other_port, web_port = [free_port() for _ in range(3)]
        expect(page.locator("#engineStatusText")).to_contain_text("稼働中")
        nav("store")
        page.locator('#storeGrid [data-action="open-install"][data-tpl="nginx"]').click()
        page.locator("#modalBody summary").click()
        page.locator("#instName").fill(name)
        page.locator("#instPort").fill(str(first_port))
        action("submit-install").click()
        expect(page.locator("#modalTitle")).to_contain_text("を起動しました", timeout=20000)
        page.keyboard.press("Escape")
        nav("containers")
        row = page.locator("#containersList .settings-row").filter(has=page.locator(f'[data-app="{name}"]'))
        expect(row).to_contain_text("稼働中", timeout=20000)
        self.assertIn("PiDeck", read_page(first_port))

        row.locator('[data-ctrl="stop"]').click()
        expect(row).to_contain_text("停止中", timeout=20000)
        row.locator('[data-ctrl="start"]').click()
        expect(row).to_contain_text("稼働中")
        row.locator('[data-action="open-reconfig"]').click()
        page.locator("#reconfDisplay").fill("PiDeck Browser Nginx")
        page.locator("#reconfPort").fill(str(other_port))
        action("submit-reconfig").click()
        expect(row).to_contain_text("PiDeck Browser Nginx", timeout=20000)
        self.assertIn("PiDeck", read_page(other_port))
        row.locator('[data-ctrl="restart"]').click()
        expect(page.locator("#toastStack")).to_contain_text("を再起動しました", timeout=20000)
        read_page(other_port)
        row.locator('[data-action="view-logs"]').click()
        expect(page.locator("#logTerminal")).to_contain_text("GET /")
        page.keyboard.press("Escape")

        # Pick a file from the browsing computer. PiDeck receives its contents over HTTP.
        nav("home")
        page.set_viewport_size({"width": 375, "height": 812})
        home_upload = page.locator('#view-home [data-zip-drop]')
        expect(home_upload).to_be_visible()
        link = page.get_by_role("link", name="サイトを開く")
        with tempfile.TemporaryDirectory() as local:
            source = Path(local) / "今週のお知らせ.zip"
            source.write_bytes(site_zip("news/index.htm", "first version")["buffer"])
            with page.expect_file_chooser() as chooser:
                home_upload.click()
            chooser.value.set_files(source)
            expect(page.locator("#zipSiteName")).to_be_hidden()
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            page.get_by_role("button", name="公開する", exact=True).click()
            expect(link).to_be_visible(timeout=20000)
            auto_url = link.get_attribute("href")
            auto_port = urlsplit(auto_url).port
            self.assertEqual("first version", read_page(auto_port))
            page.keyboard.press("Escape")

            card = page.locator("#homeAppsGrid .app-card").filter(has_text="今週のお知らせ")
            update = card.get_by_role("button", name="ZIP で更新")
            source.write_bytes(site_zip("style.css", "body {}")["buffer"])
            with page.expect_file_chooser() as chooser:
                update.click()
            chooser.value.set_files(source)
            page.get_by_role("button", name="差し替えて更新").click()
            expect(page.locator("#zipFeedback")).to_contain_text("index.html")
            self.assertEqual("first version", read_page(auto_port))

            source.write_bytes(site_zip("index.html", "second version")["buffer"])
            with page.expect_file_chooser() as chooser:
                page.get_by_role("button", name="選び直す").click()
            chooser.value.set_files(source)
            page.get_by_role("button", name="差し替えて更新").click()
            expect(link).to_have_attribute("href", auto_url, timeout=20000)
            self.assertEqual("second version", read_page(auto_port))
            page.keyboard.press("Escape")

            # New uploads of the same file create distinct sites.
            with page.expect_file_chooser() as chooser:
                home_upload.click()
            chooser.value.set_files(source)
            page.get_by_role("button", name="公開する", exact=True).click()
            expect(link).to_be_visible(timeout=20000)
            self.assertNotEqual(link.get_attribute("href"), auto_url)
            page.keyboard.press("Escape")

        page.set_viewport_size({"width": 1280, "height": 800})
        nav("web")
        with page.expect_file_chooser() as chooser:
            page.locator('#view-web [data-zip-drop]').click()
        chooser.value.set_files(site_zip("index.html", "published with custom settings"))
        page.locator("#zipForm summary").click()
        page.locator("#zipSiteName").fill(site_name.removeprefix("site-"))
        page.locator("#zipSitePort").fill(str(web_port))
        page.get_by_role("button", name="公開する", exact=True).click()
        expect(link).to_be_visible(timeout=20000)
        self.assertEqual(web_port, urlsplit(link.get_attribute("href")).port)
        self.assertEqual("published with custom settings", read_page(web_port))
        page.keyboard.press("Escape")
        nav("settings")
        action("check-readiness").click()
        expect(page.locator("#readinessResults")).to_contain_text("配布ファイル")


if __name__ == "__main__":
    unittest.main()
