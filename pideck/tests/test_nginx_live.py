"""Optional integration test using a disposable Nginx container and a real HTTP port."""

import io
import json
import socket
import sys
import tempfile
import time
import unittest
import uuid
import zipfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from backup import restore_backup, write_backup
from runtime import ContainerRuntime


def archive(files):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def read_page(url):
    deadline = time.monotonic() + 10
    while True:
        try:
            with urlopen(url, timeout=2) as response:
                return response.read()
        except HTTPError:
            raise
        except (URLError, ConnectionError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


class PublishedSiteTest(unittest.TestCase):
    def test_update_and_reconfigure(self):
        with tempfile.TemporaryDirectory(prefix="pideck-nginx-") as tmp:
            runtime = ContainerRuntime(Path(tmp))
            if runtime.engine == "unavailable":
                self.skipTest("Docker or Podman is required")
            with socket.socket() as available:
                available.bind(("127.0.0.1", 0))
                port = available.getsockname()[1]

            name = "site-test-" + uuid.uuid4().hex[:12]
            url = f"http://127.0.0.1:{port}"
            container = "pideck-" + name

            def container_id():
                result = runtime._run_cmd(["inspect", container], timeout=5)
                result.check_returncode()
                info = json.loads(result.stdout)[0]
                return info.get("Id") or info["ID"]

            try:
                for filename, content in (
                    ("project/.env.production", "TEST_VALUE=placeholder"),
                    ("project/.git/config", "test metadata"),
                    ("assets/sample.txt", "-----BEGIN PRIVATE KEY-----"),
                ):
                    with self.assertRaisesRegex(ValueError, filename):
                        runtime.deploy_site_zip(name, archive({"index.html": "page", filename: content}), port)
                runtime.deploy_site_zip(name, archive({"index.htm": b"before", "old.txt": b"old"}), port)
                self.assertEqual(read_page(url), b"before")
                with self.assertRaisesRegex(ValueError, ".env"):
                    runtime.update_site_zip(name, archive({"index.html": "replacement", ".env": "placeholder"}))
                self.assertEqual(read_page(url), b"before")
                web = runtime.apps_dir / name / "html"
                (web / ".env").write_text("legacy placeholder")
                runtime.protect_existing_sites()
                self.assertFalse((web / ".env").exists())
                kept, = (Path(tmp) / "site-quarantine").glob("*/.env")
                self.assertEqual(kept.read_text(), "legacy placeholder")
                with self.assertRaisesRegex(ValueError, "秘密鍵"):
                    runtime.save_site_html(name, "test page with -----BEGIN PRIVATE KEY-----")
                self.assertEqual(read_page(url), b"before")
                runtime.save_site_html(name, "edited original")
                with self.assertRaisesRegex(ValueError, "index.html"):
                    runtime.update_site_zip(name, archive({"site.css": b"body {}"}))
                for invalid in (
                    {"one/index.html": "one", "two/index.html": "two"},
                    {"package.json": '{"scripts":{"build":"vite build"}}', "index.html": "dev"},
                ):
                    with self.assertRaises(ValueError):
                        runtime.update_site_zip(name, archive(invalid))
                self.assertEqual(read_page(url + "/index.htm"), b"edited original")
                self.assertEqual(read_page(url), b"edited original")
                self.assertEqual(read_page(url + "/old.txt"), b"old")
                original_id = container_id()
                updated = archive({"index.html": b"after", "assets/site.css": b"body {}"})
                runtime.update_site_zip(name, updated)
                self.assertEqual(read_page(url), b"after")
                self.assertEqual(read_page(url + "/assets/site.css"), b"body {}")
                with self.assertRaises(HTTPError) as missing:
                    read_page(url + "/old.txt")
                self.assertEqual(missing.exception.code, 404)
                runtime.save_site_html(name, "edited")
                self.assertEqual(read_page(url), b"edited")

                app = runtime.reconfigure_app(name, display_name="Renamed site", port=port)
                self.assertEqual(app["display_name"], "Renamed site")
                self.assertEqual(container_id(), original_id)
                runtime.reconfigure_app(name, port=port, env={"SITE_LABEL": "updated"})
                self.assertNotEqual(container_id(), original_id)
                self.assertEqual(read_page(url), b"edited")

                with socket.socket() as occupied:
                    occupied.bind(("127.0.0.1", 0))
                    occupied.listen()
                    busy_port = occupied.getsockname()[1]
                    with self.assertRaisesRegex(ValueError, str(busy_port)):
                        runtime.reconfigure_app(name, port=busy_port)
                    # The port can also be claimed after the availability check.
                    before_failure = container_id()
                    with patch.object(runtime, "_is_host_port_busy", return_value=False):
                        with self.assertRaises(RuntimeError):
                            runtime.reconfigure_app(name, port=busy_port)
                    self.assertEqual(container_id(), before_failure)
                self.assertEqual(read_page(url), b"edited")

                runtime.control_app(name, "stop")
                with socket.socket() as available:
                    available.bind(("127.0.0.1", 0))
                    new_port = available.getsockname()[1]
                stopped = runtime.reconfigure_app(name, port=new_port)
                self.assertEqual(stopped["status"], "stopped")
                self.assertNotEqual(runtime._live_container_status(name), "running")
                url = f"http://127.0.0.1:{new_port}"
                runtime.control_app(name, "start")
                self.assertEqual(read_page(url), b"edited")

                # Export while Nginx is running, then restore to a separate
                # data directory as on a replacement SD card.
                data = io.BytesIO()
                # Exercise the same engine copy used for container-owned volumes.
                with patch("backup._readable_tree", return_value=False):
                    write_backup(runtime, data)
                self.assertEqual(read_page(url), b"edited")
                runtime.control_app(name, "remove")
                destination = ContainerRuntime(Path(tmp) / "replacement")
                data.seek(0)
                self.assertEqual(restore_backup(destination, data)["imported"], [name])
                self.assertEqual(read_page(url), b"edited")
                self.assertEqual(read_page(url + "/assets/site.css"), b"body {}")
            finally:
                runtime._run_cmd(["rm", "-f", container], timeout=30)


if __name__ == "__main__":
    unittest.main()
