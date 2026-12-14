"""Loopback HTTP tests use real PiDeck auth; no uploaded programs or Docker."""
import json
import os
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from auth import AuthManager
from dynamic_samples import CleanupPending, DockerWorker, SampleManager, SampleError, SessionExpired, SAMPLES, _command
from server import create_server, main as server_main


class FixtureWorker:
    def __init__(self, language):
        self.language = language
        self.closed = False

    def running(self):
        return not self.closed

    def close(self):
        self.closed = True

    def increment(self, count):
        return f"{count + 1}\n".encode("ascii")


class RuntimeTest(unittest.TestCase):
    def test_offline_unprivileged_invocation(self):
        for language, spec in SAMPLES.items():
            with self.subTest(language=language):
                args = _command(["docker"], "/tmp/fixture-cid", language)
                self.assertRegex(spec.image, r"^docker\.io/library/[^@]+@sha256:[a-f0-9]{64}$")
                self.assertIn(spec.image, args)
                for option in ("--network=none", "--pull=never", "--read-only", "--rm",
                               "--user=65532:65532", "--cap-drop=ALL",
                               "--security-opt=no-new-privileges=true", "--pids-limit=32",
                               "--cpus=0.5", "--memory=128m", "--memory-swap=128m"):
                    self.assertIn(option, args)
                self.assertFalse(any(a.startswith(("--mount", "--volume", "--publish",
                                                   "--privileged", "--env", "-p", "-v")) for a in args))
                self.assertEqual(args[-1], spec.code)

    def test_missing_docker_never_executes_a_local_program(self):
        with patch("dynamic_samples.shutil.which", return_value=None), patch("subprocess.Popen") as popen:
            with self.assertRaises(SampleError):
                DockerWorker("python")
            popen.assert_not_called()

    def test_no_save_after_bad_reply_expiration_or_disk_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager = SampleManager(tmp, FixtureWorker)
            self.addCleanup(manager.close)
            def call(action, auth=lambda: True):
                return manager.request({"language": "python", "action": action}, auth)
            call("start")
            self.assertEqual(call("increment")["count"], 1)
            with self.assertRaises(PermissionError):
                call("increment", Mock(side_effect=[True, False]))
            self.assertIsNone(manager.active)
            call("start")
            manager.worker.increment = lambda n: b"wrong\n"
            with self.assertRaises(SampleError):
                call("increment")
            self.assertIsNone(manager.active)
            call("start")
            with patch("dynamic_samples.os.replace", side_effect=OSError("fixture")):
                with self.assertRaises(OSError):
                    call("increment")
            self.assertIsNone(manager.active)
            self.assertEqual(call("status")["count"], 1)
            self.assertFalse(list(Path(tmp).glob(".sample-*")))

    def test_start_auth_read_error_and_late_save_expiry(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = FixtureWorker("python")
            second = FixtureWorker("python")
            manager = SampleManager(tmp, Mock(side_effect=[first, second]))
            self.addCleanup(manager.close)
            start = {"language": "python", "action": "start"}
            with self.assertRaisesRegex(RuntimeError, "auth file unavailable"):
                manager.request(start, Mock(side_effect=[True, RuntimeError("auth file unavailable")]))
            self.assertTrue(first.closed)
            self.assertIsNone(manager.active)
            manager.request(start, lambda: True)
            with self.assertRaises(SessionExpired):
                manager.request({**start, "action": "increment"}, Mock(side_effect=[True, True, False]))
            self.assertTrue(second.closed)
            self.assertFalse(list(Path(tmp).iterdir()))

    def test_no_new_start_while_stop_is_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = FixtureWorker("python")
            worker.close = Mock(side_effect=[CleanupPending(worker), CleanupPending(worker), None])
            factory = Mock(return_value=worker)
            manager = SampleManager(tmp, factory)
            self.addCleanup(manager.close)
            def call(action):
                return manager.request({"language": "python", "action": action}, lambda: True)
            call("start")
            with self.assertRaises(CleanupPending):
                call("stop")
            with self.assertRaises(CleanupPending):
                call("start")
            self.assertEqual(factory.call_count, 1)
            self.assertIsNone(call("status")["active"])
            self.assertIsNone(manager.worker)
            manager.close()
            with self.assertRaises(SampleError):
                call("start")
            self.assertEqual(factory.call_count, 1)

    def test_worker_timeout_confirms_exact_identity_and_removal(self):
        worker = object.__new__(DockerWorker)
        worker.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(worker.tmp.cleanup)
        worker.cidfile = Path(worker.tmp.name) / "cid"
        cid = "a" * 64
        worker.cidfile.write_text(cid + "\n")
        worker.proc, worker.docker = Mock(), ["docker"]
        worker.label, worker.verify_removal = "io.pideck.sample=fixture", False
        process = worker.proc
        process.wait.side_effect = [subprocess.TimeoutExpired("docker", 3), -9]
        with patch("dynamic_samples.subprocess.run", side_effect=[
            Mock(stdout=(cid + "\n").encode()), Mock(returncode=0), Mock(stdout=b"")
        ]) as run:
            worker.close()
            worker.close()
        process.kill.assert_called_once()
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands), 3)
        self.assertEqual(commands[0], commands[2])
        self.assertIn("label=" + worker.label, commands[0])
        self.assertEqual(commands[1], ["docker", "rm", "--force", cid])
        self.assertIsNone(worker.proc)

    def test_nonzero_exit_requires_confirmed_cleanup_before_retry(self):
        worker = object.__new__(DockerWorker)
        worker.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(worker.tmp.cleanup)
        worker.cidfile = Path(worker.tmp.name) / "cid"
        worker.proc, worker.docker = Mock(), ["docker"]
        worker.proc.wait.return_value = 125
        worker.label, worker.verify_removal = "io.pideck.sample=fixture", False
        # Missing ID after an interrupted startup: no cleanup by a partial identity.
        with patch("dynamic_samples.subprocess.run", side_effect=[
            Mock(stdout=b"a" * 64 + b"\n"), Mock(stdout=b"")
        ]) as run:
            with self.assertRaises(CleanupPending):
                worker.close()
            self.assertTrue(Path(worker.tmp.name).is_dir())
            worker.close()
            self.assertFalse(Path(worker.tmp.name).exists())
            self.assertTrue(all(call.args[0][1] == "ps" for call in run.call_args_list))

    def test_short_input_write_never_waits_for_a_response(self):
        worker = object.__new__(DockerWorker)
        worker.proc = Mock()
        worker.proc.stdin.write.return_value = None
        worker._read = Mock()
        with self.assertRaises(SampleError):
            worker.increment(1)
        worker._read.assert_not_called()

    def test_main_closes_after_normal_return_and_restores_signal_handler(self):
        server = Mock(bind_port=8091)
        server.runtime.engine = "unavailable"
        with patch("server.create_server", return_value=server), \
                patch.object(sys, "argv", ["server.py", "--host", "127.0.0.1", "--dynamic-samples"]), \
                patch("server.signal.signal", return_value=signal.SIG_DFL) as install:
            def terminate():
                signum, handler = install.call_args.args
                self.assertEqual(signum, signal.SIGTERM)
                handler(signum, None)
                self.assertIs(server.terminate_requested, True)
            server.serve_forever.side_effect = terminate
            server_main()
            install.assert_called_with(signal.SIGTERM, signal.SIG_DFL)
        server.server_close.assert_called_once()

    def test_bounded_read_without_complete_line(self):
        read, write = os.pipe()
        with os.fdopen(read, "rb", buffering=0) as reader, os.fdopen(write, "wb", buffering=0) as writer:
            worker = object.__new__(DockerWorker)
            worker.proc = Mock(stdout=reader)
            writer.write(b"partial")
            with self.assertRaises(SampleError):
                worker._read(0.04)

    def test_requires_loopback_and_password_before_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "127.0.0.1"):
                create_server("0.0.0.0", 0, Path(tmp), dynamic_samples=True)
            with self.assertRaisesRegex(RuntimeError, "init-password"):
                create_server("127.0.0.1", 0, Path(tmp), dynamic_samples=True)


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux only")
class HttpTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.password = secrets.token_urlsafe(32)
        AuthManager(self.directory / "auth.json").set_password(self.password)
        self.srv = create_server("127.0.0.1", 0, self.directory, dynamic_samples=True)
        self.addCleanup(self.srv.server_close)
        self.srv.samples.factory = FixtureWorker
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.thread = threading.Thread(target=self.srv.serve_forever, args=(0.05,), daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 2)
        self.addCleanup(self.srv.shutdown)
        self.token = self.srv.auth.login(self.password, "127.0.0.1")

    def call(self, action, language="python", *, auth=True, origin=True, **extras):
        body = json.dumps({"action": action, "language": language, **extras}).encode()
        headers = {"Content-Type": "application/json"}
        if origin:
            headers["Origin"] = self.base
        if auth:
            headers["Authorization"] = "Bearer " + self.token
        req = Request(self.base + "/api/dynamic-samples", data=body, headers=headers)
        try:
            with urlopen(req, timeout=3) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.load(error)

    def test_authorization_and_contract(self):
        self.assertEqual(self.call("start", auth=False)[0], 401)
        self.assertEqual(self.call("start", origin=False)[0], 403)
        self.assertEqual(self.call("start", "other")[0], 400)
        self.assertEqual(self.call("start", upload="unsupported")[0], 400)
        self.srv.auth.revoke_session(self.token)
        self.assertEqual(self.call("start")[0], 401)
        self.assertIsNone(self.srv.samples.active)
        self.srv.samples = None
        self.assertEqual(self.call("status")[0], 404)

    def test_dashboard_controls_and_persistence(self):
        for language in SAMPLES:
            with self.subTest(language=language):
                self.assertEqual(self.call("status", language)[1]["count"], 0)
                self.assertEqual(self.call("start", language)[1]["active"], language)
                worker = self.srv.samples.worker
                self.assertEqual(self.call("increment", language)[1]["count"], 1)
                other = next(item for item in SAMPLES if item != language)
                self.assertEqual(self.call("start", other)[0], 503)
                self.assertIsNone(self.call("stop", language)[1]["active"])
                self.assertTrue(worker.closed)
                self.assertEqual(self.call("start", language)[1]["count"], 1)
                self.call("stop", language)
        self.srv.samples = SampleManager(self.directory, FixtureWorker)
        for language in SAMPLES:
            self.assertEqual(self.call("status", language)[1]["count"], 1)

    def test_mobile_panel_real_http_fixture_engine(self):
        chromium = os.getenv("PIDECK_TEST_CHROMIUM") or shutil.which("chromium")
        if not chromium:
            self.skipTest("Chromium not installed")
        try:
            from playwright.sync_api import sync_playwright, expect
        except ImportError:
            self.skipTest("Playwright not installed")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(executable_path=chromium)
            page = browser.new_page(viewport={"width": 375, "height": 812})
            page.set_default_timeout(4000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(self.base)
            page.locator("#loginPassword").fill(self.password)
            page.locator("#loginPassword").press("Enter")
            page.get_by_role("button", name="アプリを追加", exact=True).click()
            msg = page.locator("#sampleMessage")
            expect(msg).to_contain_text("停止中")
            for language in SAMPLES:
                page.locator("#sampleLanguage").select_option(language)
                page.locator('[data-step="start"]').click()
                expect(msg).to_contain_text("起動中")
                page.locator('[data-step="increment"]').click()
                expect(msg).to_contain_text("回数：1")
                if language == "python":
                    page.route("**/api/dynamic-samples", lambda route: route.fulfill(
                        status=503, json={"error": "試験用の一時エラー"}), times=1)
                    page.locator('[data-step="status"]').click()
                    expect(msg).to_contain_text("未確認")
                    expect(page.locator('[data-step="stop"]')).to_be_enabled()
                    expect(page.locator('[data-step="start"]')).to_be_disabled()
                    expect(page.locator('[data-step="increment"]')).to_be_disabled()
                    page.locator('[data-step="status"]').click()
                    expect(msg).to_contain_text("回数：1")
                page.locator('[data-step="stop"]').click()
                expect(msg).to_contain_text("停止中")
            self.assertTrue(page.evaluate("document.querySelector('#samplePanel').getBoundingClientRect().right <= innerWidth"))
            self.assertFalse(errors)
            browser.close()


if __name__ == "__main__":
    unittest.main()
