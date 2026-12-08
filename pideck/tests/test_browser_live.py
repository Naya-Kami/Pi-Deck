"""Exercise the management buttons with a real container engine and Chromium."""

import base64
import io
import hashlib
import secrets
import subprocess
import tarfile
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


def site_zip(files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return {"name": "site.zip", "mimeType": "application/zip", "buffer": buffer.getvalue()}


class LiveBrowserTest(unittest.TestCase):
    def test_manage_and_publish_from_dashboard(self):
        unique = "browser-" + uuid.uuid4().hex[:10]
        site_name = "site-" + unique
        executable = os.environ.get("PIDECK_TEST_CHROMIUM") or shutil.which("chromium")
        with tempfile.TemporaryDirectory() as folder:
            with create_server("0.0.0.0", 0, Path(folder)) as server:
                if server.runtime.engine == "unavailable":
                    self.skipTest("Docker or Podman is required")
                password = secrets.token_urlsafe(24)
                server.auth.set_password(password)
                public_key = subprocess.check_output(["openssl", "x509", "-in", str(Path(folder) / "tls/server.crt"), "-pubkey", "-noout"])
                der = subprocess.check_output(["openssl", "pkey", "-pubin", "-outform", "DER"], input=public_key)
                pin = base64.b64encode(hashlib.sha256(der).digest()).decode()
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    with sync_playwright() as driver:
                        browser = driver.chromium.launch(executable_path=executable, args=["--ignore-certificate-errors-spki-list=" + pin])
                        page = browser.new_page()
                        page.goto(f"https://127.0.0.1:{server.server_port}/")
                        page.locator("#loginPassword").fill(password)
                        page.locator('[data-action="submit-login"]').click()
                        self.exercise_dashboard(page, unique, site_name)
                        page.locator('[data-action="open-auth-config"]').click()
                        page.locator("#currentAuthPass").fill(password)
                        rotated = secrets.token_urlsafe(24)
                        page.locator("#newAuthPass").fill(rotated)
                        page.get_by_role("button", name="パスワードを変更").click()
                        expect(page.locator("#toastStack")).to_contain_text("管理パスワードを設定しました")
                        page.locator('[data-action="lock-now"]').click()
                        page.locator("#loginPassword").fill(rotated)
                        page.locator('[data-action="submit-login"]').click()
                        expect(page.locator("#loginBackdrop")).not_to_have_class("modal-backdrop open")
                        self.assertFalse(server.auth.verify_password(password))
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

        nav("web")
        with page.expect_file_chooser() as chooser:
            action("trigger-zip-deploy").filter(has_text="ZIPからサイト公開").click()
        html = '<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="assets/style.css"><h1>ZIP のページ</h1><img src="assets/pixel.png"><script src="assets/site.js"></script>'
        pixel = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aGxkAAAAASUVORK5CYII=")
        chooser.value.set_files(site_zip({
            "project/package.json": '{"scripts":{"build":"vite build"}}',
            "project/index.html": "development page",
            "project/dist/index.htm": html,
            "project/dist/assets/style.css": "h1 { color: rgb(12, 34, 56); }",
            "project/dist/assets/site.js": "document.title = 'ZIP ready'",
            "project/dist/assets/pixel.png": pixel,
        }))
        page.locator("#zipSiteName").fill(site_name.removeprefix("site-"))
        page.locator("#zipSitePort").fill(str(web_port))
        with page.expect_request(f"http://127.0.0.1:{web_port}/") as public_request:
            action("submit-zip-deploy").click()
        public_headers = public_request.value.all_headers()
        self.assertNotIn("cookie", public_headers)
        self.assertNotIn("authorization", public_headers)
        expect(page).to_have_url(f"http://127.0.0.1:{web_port}/", timeout=20000)
        expect(page.get_by_role("heading", name="ZIP のページ")).to_have_css("color", "rgb(12, 34, 56)")
        expect(page).to_have_title("ZIP ready")
        self.assertEqual(1, page.locator("img").evaluate("(image) => image.naturalWidth"))
        self.assertEqual(404, page.request.get(f"http://127.0.0.1:{web_port}/package.json").status)
        page.go_back()
        nav("web")
        update = page.locator(f'#webAppsGrid [data-action="trigger-zip-update"][data-app="{site_name}"]')
        expect(update).to_be_visible(timeout=20000)
        with page.expect_file_chooser() as chooser:
            update.click()
        chooser.value.set_files(site_zip({"site/pages/home.html": "updated from browser"}))
        expect(page.locator("#toastStack")).to_contain_text("を更新しました")
        self.assertEqual("updated from browser", read_page(web_port))

        page.locator('[data-action="compose-page"]:visible').click()
        title, body = page.locator("#pageTitleInput"), page.locator("#pageBodyInput")
        title.fill("PiDeck Browser Page")
        body.fill("最初の案内")
        page.get_by_role("button", name="ページを公開", exact=True).click()
        link = page.get_by_role("link", name="ページを開く")
        expect(link).to_be_visible(timeout=20000)
        plain_port = urlsplit(link.get_attribute("href")).port
        self.assertIn("最初の案内", read_page(plain_port))
        page.keyboard.press("Escape")
        card = page.locator("#webAppsGrid .app-card").filter(has_text="PiDeck Browser Page")
        card.get_by_role("button", name="ページを編集").click()
        expect(body).to_have_value("最初の案内")
        body.fill("新しい案内")
        page.get_by_role("button", name="変更を保存").click()
        expect(link).to_be_visible(timeout=20000)
        self.assertEqual(plain_port, urlsplit(link.get_attribute("href")).port)
        self.assertIn("新しい案内", read_page(plain_port))
        page.keyboard.press("Escape")

        nav("settings")
        action("export-data-backup").click()
        with page.expect_download(timeout=60000) as download:
            page.get_by_role("button", name="バックアップを作成").click()
        with tarfile.open(download.value.path()) as backup:
            self.assertIn("manifest.json", backup.getnames())
        page.keyboard.press("Escape")
        action("check-readiness").click()
        expect(page.locator("#readinessResults")).to_contain_text("配布ファイル")


if __name__ == "__main__":
    unittest.main()
