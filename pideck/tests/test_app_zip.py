"""Benign archive fixtures and real localhost HTTP. No uploaded code is executed."""
import io
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app_zip import AppZipManager, ENTRY, InvalidArchive, MAX_ZIP, MAX_SOURCE
from auth import AuthManager
from dynamic_samples import CleanupPending, SampleError, SessionExpired
from server import _trial_directory, create_server


def archive(files):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as z:
        for name, value in files.items():
            z.writestr(name, value)
    return out.getvalue()


def upload(manager, files, authorize=lambda: True):
    data = archive(files)
    return manager.request("upload", authorize, io.BytesIO(data), len(data))


class FixtureWorker:
    def __init__(self, directory, runtime):
        self.directory = directory
        self.runtime = runtime
        self.closed = False

    def request(self, method, path, query, body):
        return {"runtime": self.runtime, "path": path, "method": method, "query": query, "body": body}

    def running(self):
        return not self.closed

    def close(self):
        self.closed = True


def fixtures(manager):
    manager.supported = frozenset(slug for slug, label in ENTRY.values())
    manager.factory = Mock(side_effect=FixtureWorker)
    return manager


class DetectionTest(unittest.TestCase):
    def setUp(self):
        self.manager = fixtures(AppZipManager())
        self.addCleanup(self.manager.close)

    def test_detect_each_backend_without_execution(self):
        for name, (runtime, label) in ENTRY.items():
            with self.subTest(runtime=runtime):
                result = upload(self.manager, {"public/index.html": "<main>Hello</main>",
                                                "public/app.js": "// browser", name: "example"})
                self.assertEqual(result["runtime"], runtime)
                self.assertCountEqual(result["detected_languages"], ["HTML", "JavaScript", label])
                self.assertTrue(result["ready"])
                self.assertFalse(result["running"])
                self.assertIsNone(result["preview_url"])
                self.assertNotIn(name, self.manager.assets)
        self.manager.factory.assert_not_called()

    def test_flat_static_browser_js_and_project_folder(self):
        for prefix in ("", "demo/"):
            result = upload(self.manager, {prefix + "index.html": "hello", prefix + "app.js": "// browser",
                                           prefix + "style.css": "main {}", prefix + "data.json": "{}",
                                           prefix + "写真.png": b"fixture"})
            self.assertEqual(result["runtime"], "static")
            self.assertCountEqual(result["detected_languages"], ["HTML", "JavaScript", "CSS", "JSON", "画像"])
        self.manager.factory.assert_not_called()

    def test_ambiguous_and_detection_only_do_not_start(self):
        with self.assertRaisesRegex(InvalidArchive, "複数") as failure:
            upload(self.manager, {"app.py": "first", "app.rb": "second", "index.html": "hello"})
        self.assertCountEqual(failure.exception.detected, ["HTML", "Python", "Ruby"])
        for ext in ("ts", "tsx", "go", "java", "rs", "cs", "lua", "sh"):
            with self.subTest(ext=ext), self.assertRaisesRegex(InvalidArchive, "ソース"):
                upload(self.manager, {"index.html": "hello", "example." + ext: "source"})
        self.manager.supported = frozenset()
        with self.assertRaisesRegex(InvalidArchive, "未対応"):
            upload(self.manager, {"index.html": "hello", "app.rb": "source"})
        self.assertFalse(self.manager.request("status", lambda: True)["ready"])
        self.manager.factory.assert_not_called()

    def test_archive_contract_limits_and_staged_data(self):
        accepted = upload(self.manager, {"index.html": "old"})
        directory = Path(self.manager.staged.name)
        self.assertTrue(accepted["ready"])
        for files in ({"index.html": ""}, {"app.js": "// only"},
                      {"index.html": "one", "public/index.html": "two"},
                      {"index.html": "html", "app.py": "a" * (MAX_SOURCE + 1)},
                      {"index.html": "html", "package.json": "{}"},
                      {"index.html": "html", "note.dat": "unknown"},
                      {"index.html": "html", **{f"note{i}.txt": "a" for i in range(500)}}):
            with self.assertRaises(InvalidArchive):
                upload(self.manager, files)
        with self.assertRaises(InvalidArchive):
            self.manager.request("upload", lambda: True, io.BytesIO(), MAX_ZIP + 1)
        self.assertEqual((directory / "public/index.html").read_text(), "old")
        upload(self.manager, {"index.html": "new"})
        self.assertFalse(directory.exists())
        replacement = Path(self.manager.staged.name)
        self.manager.close()
        self.assertFalse(replacement.exists())

    def test_expired_action_never_activates_candidate(self):
        with self.assertRaises(SessionExpired):
            upload(self.manager, {"index.html": "test"}, Mock(side_effect=[True, True, False]))
        self.assertIsNone(self.manager.staged)
        upload(self.manager, {"index.html": "test", "app.py": "placeholder"})
        with self.assertRaises(SessionExpired):
            self.manager.request("start", Mock(side_effect=[True, False]))
        self.assertIsNone(self.manager.preview)
        self.assertIsNone(self.manager.worker)

    def test_cleanup_pending_blocks_restart(self):
        upload(self.manager, {"index.html": "test", "app.php": "placeholder"})
        self.manager.request("start", lambda: True)
        worker = self.manager.worker
        worker.close = Mock(side_effect=[CleanupPending(worker), CleanupPending(worker), None])
        with self.assertRaises(CleanupPending):
            self.manager.request("stop", lambda: True)
        self.assertIsNone(self.manager.preview)
        with self.assertRaises(CleanupPending):
            self.manager.request("start", lambda: True)
        self.manager.factory.assert_called_once()
        self.assertFalse(self.manager.request("status", lambda: True)["running"])


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class PreviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = _trial_directory(Path(temp.name), initialize=True)
        password = secrets.token_urlsafe(32)
        AuthManager(self.directory / "auth.json").set_password(password)
        self.srv = create_server("127.0.0.1", 0, self.directory, dynamic_samples=True, zip_preview=True)
        self.manager = fixtures(self.srv.app_zip)
        self.addCleanup(self.srv.server_close)
        self.origin = "http://127.0.0.1:" + str(self.srv.server_port)
        thread = threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.srv.shutdown)
        self.token = self.srv.auth.login(password, "127.0.0.1")

    def call(self, data=None, path="/api/app-zip", authenticated=True):
        headers = {"Origin": self.origin, "Content-Type": "application/json"}
        if authenticated:
            headers["Authorization"] = "Bearer " + self.token
        if isinstance(data, bytes):
            headers["Content-Type"] = "application/zip"
            path += "/upload"
        elif data is not None:
            data = json.dumps(data).encode()
        try:
            with urlopen(Request(self.origin + path, data, headers), timeout=4) as r:
                return r.status, json.load(r)
        except HTTPError as e:
            return e.code, json.load(e)

    def test_explicit_opt_in_and_admin_scope(self):
        self.assertIsNone(self.srv.runtime)
        self.assertIsNone(self.srv.samples)
        self.assertEqual(self.call(authenticated=False)[0], 401)
        self.assertEqual(self.call({"action": "status"}, "/api/dynamic-samples")[0], 404)
        self.assertEqual(self.call(path="/api/catalog")[0], 404)
        self.assertTrue(self.call(path="/api/auth/status")[1]["zip_preview"])
        with self.assertRaisesRegex(RuntimeError, "dynamic-samples"):
            create_server("127.0.0.1", 0, self.directory, zip_preview=True)
        status, result = self.call(archive({"index.html": "demo", "app.py": "one", "app.rb": "two"}))
        self.assertEqual(status, 400)
        self.assertFalse(result["ready"])
        self.assertCountEqual(result["detected_languages"], ["Python", "Ruby", "HTML"])

    def test_static_preview_uses_separate_origin(self):
        data = archive({"index.html": "<main>static</main>", "script.js": "// hello"})
        self.assertEqual(self.call(data)[1]["runtime"], "static")
        start = self.call({"action": "start"})[1]
        url = start["preview_url"]
        self.assertNotEqual(url, self.origin + "/")
        self.assertRegex(url, r"^http://127\.0\.0\.1:\d+/$")
        with urlopen(url, timeout=3) as r:
            self.assertIn("connect-src 'self'", r.headers["Content-Security-Policy"])
            self.assertEqual(r.headers["Cache-Control"], "no-store")
            self.assertEqual(r.read(), b"<main>static</main>")
        with urlopen(url + "script.js", timeout=3) as r:
            self.assertEqual(r.headers.get_content_type(), "text/javascript")
        self.assertEqual(self.call(data)[0], 503)
        self.assertTrue(self.call()[1]["running"])
        self.assertFalse(self.call({"action": "stop"})[1]["running"])
        self.manager.factory.assert_not_called()

    def test_json_routes_and_source_is_never_served(self):
        status, desc = self.call(archive({"public/index.html": "ok", "server.mjs": "placeholder"}))
        self.assertEqual(status, 200)
        self.assertEqual(desc["runtime"], "node")
        self.manager.factory.assert_not_called()
        url = self.call({"action": "start"})[1]["preview_url"]
        with urlopen(url + "api/app/hello?lang=ja&k=a&k=b", timeout=3) as r:
            self.assertEqual(json.load(r), {"runtime": "node", "method": "GET", "path": "/api/app/hello",
                                            "query": {"k": ["a", "b"], "lang": "ja"}, "body": None})
        req = Request(url + "api/app", b'{"count":1}',
                      {"Content-Type": "application/json", "Origin": url.rstrip("/")})
        with urlopen(req, timeout=3) as r:
            self.assertEqual(json.load(r)["body"], {"count": 1})
        for endpoint in ("server.mjs", "api/system", "api/auth/status", "api/app-zip"):
            with self.subTest(endpoint=endpoint), self.assertRaises(HTTPError) as e:
                urlopen(url + endpoint, timeout=3)
            self.assertEqual(e.exception.code, 404)
        worker = self.manager.worker
        self.assertEqual(self.call({"action": "stop"})[0], 200)
        self.assertTrue(worker.closed)
        self.assertIsNone(self.manager.preview)


if __name__ == "__main__":
    unittest.main()
