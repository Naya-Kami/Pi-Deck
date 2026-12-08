"""Regression coverage for setup checks and migration between data directories."""

import io
import hashlib
import json
import os
import subprocess
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backup import restore_backup, write_backup
from auth import AuthConfigError, AuthManager, HASH_ITERATIONS
from preinstall import install_initial_app, read_setup_results
from readiness import OFFLINE_URL, STANDARD_URL, check_files
from registry_lock import RegistryInUse
from server import create_server
from runtime import ContainerRuntime


from engine_fixture import command, isolated_engine


class DeliveryTest(unittest.TestCase):
    @isolated_engine()
    def test_invalid_auth_stops_startup_and_live_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "auth.json"
            for content in ('{', '{}', '{"enabled": "false"}', '{"enabled": true}', '{"enabled": false, "salt":"old"}'):
                config.write_text(content)
                with self.assertRaises(AuthConfigError):
                    create_server("127.0.0.1", 0, root)
                self.assertEqual(config.read_text(), content)
            config.unlink()
            if os.name == "posix":
                config.symlink_to(root / "missing")
                with self.assertRaises(AuthConfigError):
                    AuthManager(config)
                config.unlink()
                os.mkfifo(config)
                with self.assertRaises(AuthConfigError):
                    AuthManager(config)
                config.unlink()
            with create_server("127.0.0.1", 0, root) as server:
                auth = server.auth
                self.assertTrue(auth.validate_session(None))
                separate = AuthManager(config)
                separate.set_password("first test passphrase")
                self.assertFalse(auth.validate_session(None))
                token = auth.login("first test passphrase", "local")
                self.assertTrue(auth.validate_session(token))
                previous = config.read_bytes()
                config.write_text("{")
                with self.assertRaises(AuthConfigError):
                    auth.validate_session(token)
                config.write_bytes(previous)
                self.assertFalse(auth.validate_session(token))
                config.unlink()
                with self.assertRaises(AuthConfigError):
                    auth.validate_session(None)
            with self.assertRaises(AuthConfigError):
                create_server("127.0.0.1", 0, root)
            local = AuthManager(config, local_initialization=True)
            local.set_password("local recovery phrase")
            self.assertFalse(AuthManager(config).validate_session(None))

    def test_legacy_password_migration_and_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "auth.json"
            salt = bytes(range(16))
            digest = hashlib.pbkdf2_hmac("sha256", b"old1", salt, 200000).hex()
            config.write_text(json.dumps({"enabled": True, "salt": salt.hex(), "password_hash": digest}))
            auth = AuthManager(config)
            self.assertIsNone(auth.login("wrong", "local"))
            self.assertNotIn("iterations", json.loads(config.read_text()))
            token = auth.login("old1", "local")
            self.assertTrue(auth.validate_session(token))
            self.assertEqual(HASH_ITERATIONS, json.loads(config.read_text())["iterations"])
            with self.assertRaises(ValueError):
                auth.configure(False, "wrong", "", "local")
            with self.assertRaises(ValueError):
                auth.configure(True, "old1", "short", "local")
            new = auth.configure(True, "old1", "replacement passphrase", "local")
            self.assertFalse(auth.validate_session(token))
            self.assertTrue(auth.validate_session(new))

    @isolated_engine()
    def test_settings_only_backup_and_commands_hide_unknown_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = ContainerRuntime(Path(tmp) / "source")
            value = "test-credential-placeholder"
            raw_env = {"DATABASE_URL": "postgresql://user:" + value + "@db/app", "SERVICE_CONFIG": value}
            app = source.install_app(None, "custom", "example/app", env=raw_env)
            for response in (app, source.list_apps(), source.export_backup()):
                self.assertNotIn(value, json.dumps(response))
            source.reconfigure_app("custom", env=app["env"])
            self.assertEqual(raw_env, source._state["apps"]["custom"]["env"])
            target = ContainerRuntime(Path(tmp) / "target")
            self.assertEqual(["custom"], target.import_backup(source.export_backup())["imported"])
            self.assertEqual(dict.fromkeys(raw_env, ""), target._state["apps"]["custom"]["env"])
            ts = source.install_app("tailscale", "vpn", None, env={"TS_EXTRA_ARGS": "--login-server=" + value},
                                    tailscale_exit_node=True)
            self.assertNotIn(value, json.dumps(ts))
            self.assertEqual(["vpn"], target.import_backup(source.export_backup())["imported"])
            self.assertTrue(next(a for a in target.list_apps() if a["name"] == "vpn")["tailscale_exit_node"])

    @isolated_engine()
    def test_unreadable_registry_is_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            registry = directory / "state.json"
            for content in ('{"apps":{"existing":', '[]', '{"apps": []}'):
                registry.write_text(content)
                with self.assertRaisesRegex(RuntimeError, "state.json"):
                    create_server("127.0.0.1", 0, directory)
                self.assertEqual(registry.read_text(), content)
            registry.write_text('{"apps": {}}')
            with create_server("127.0.0.1", 0, directory) as repaired:
                self.assertEqual(repaired.runtime.list_apps(), [])

    @isolated_engine()
    def test_server_owns_registry_until_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with create_server("127.0.0.1", 0, directory) as first:
                first.runtime.install_app("nginx", "kept", None)
                with self.assertRaises(RegistryInUse):
                    create_server("127.0.0.1", 0, directory)
            with create_server("127.0.0.1", 0, directory) as reopened:
                self.assertEqual(["kept"], [app["name"] for app in reopened.runtime.list_apps()])

    @isolated_engine()
    def test_failed_site_reinstall_keeps_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = ContainerRuntime(Path(tmp))
            runtime.install_app("nginx", "site-kept", None, static_html="original")
            runtime.control_app("site-kept", "remove")
            for failed in ("create", "start"):
                def fail(rt, args, timeout=120):
                    if args[0] == failed:
                        return subprocess.CompletedProcess(args, 1, stdout="", stderr="simulated failure")
                    return command(rt, args, timeout)
                with patch.object(ContainerRuntime, "_run_cmd", fail), self.assertRaises(RuntimeError):
                    runtime.install_app("nginx", "site-kept", None, static_html="replacement")
                self.assertEqual("original", (runtime.apps_dir / "site-kept/html/index.html").read_text())
                self.assertEqual([], runtime.list_apps())

    @isolated_engine()
    def test_settings_restore_uses_live_status_and_supports_older_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = ContainerRuntime(Path(tmp) / "source")
            source.install_app("nginx", "web", None)
            with patch.object(source, "_live_container_status", return_value="exited"):
                settings = source.export_backup()
            self.assertEqual("exited", settings["apps"][0]["status"])
            for status, expected in (("exited", "stopped"), ("stopped", "stopped"),
                                     ("running", "running"), (None, "running")):
                app = settings["apps"][0].copy()
                if status is None:
                    del app["status"]
                else:
                    app["status"] = status
                target = ContainerRuntime(Path(tmp) / str(status))
                result = target.import_backup(dict(settings, apps=[app]))
                self.assertEqual(["web"], result["imported"])
                self.assertEqual(expected, target.list_apps()[0]["status"])

    def test_bundle_manifest_reports_a_missing_file(self):
        release = Path(__file__).resolve().parents[1]
        checks, bundles = check_files(release)
        if not (release / "release-manifest.json").is_file():
            self.skipTest("Run this check from an extracted release ZIP")
        self.assertTrue(all(check["ok"] for check in checks))
        self.assertTrue({"nginx", "tailscale"}.issubset(bundles))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "release-manifest.json").write_bytes((release / "release-manifest.json").read_bytes())
            checks, _ = check_files(root)
            missing = next(check for check in checks if check["name"] == "server.py")
            self.assertFalse(missing["ok"])
            self.assertIn(missing["url"], (STANDARD_URL, OFFLINE_URL))

    def test_check_fails_for_an_incomplete_image_and_shows_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source_dir = Path(__file__).resolve().parents[1]
            for name in ("readiness.py", "check-release.sh"):
                shutil.copyfile(source_dir / name, root / name)
            (root / "server.py").write_bytes(b"example")
            digest = hashlib.sha256(b"example").hexdigest()
            manifest = {"format": "pideck-release-v2", "profile": "standard",
                        "files": {"server.py": digest}, "images": {
                            "nginx": {"file": "offline/nginx-arm64.tar", "sha256": digest,
                                      "arch": "arm64", "image": "docker.io/library/nginx:alpine"}}}
            (root / "release-manifest.json").write_text(json.dumps(manifest))
            checks, _ = check_files(root)
            self.assertEqual([item["name"] for item in checks if not item["ok"]], ["offline/nginx-arm64.tar"])
            result = subprocess.run(["bash", str(root / "check-release.sh")], capture_output=True, text=True)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("offline/nginx-arm64.tar", result.stdout)
            self.assertIn(STANDARD_URL, result.stdout)

    def test_failed_runtime_can_recover_and_retry(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(ContainerRuntime, "_detect_engine", return_value="unavailable"):
            runtime = ContainerRuntime(Path(tmp))
            self.assertEqual("unavailable", runtime.engine)
            self.assertEqual([], runtime.list_apps())
            self.assertFalse(runtime.state_file.exists())
            self.assertFalse(install_initial_app(runtime, "nginx"))
            self.assertIn("Docker", read_setup_results(runtime.data_dir)["nginx"]["detail"])
            with patch.object(runtime, "install_app"):
                self.assertTrue(install_initial_app(runtime, "nginx", retry=True))
            self.assertEqual("installed", read_setup_results(runtime.data_dir)["nginx"]["status"])

    @isolated_engine()
    def test_adguard_dns_port_survives_reconfiguration_and_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = ContainerRuntime(Path(tmp) / "old")
            with patch.object(source, "_is_host_port_busy", side_effect=lambda p, proto: (p, proto) == (5353, "udp")):
                app = source.install_app("adguard-home", "dns", None)
                self.assertEqual([5335, 5335], [p["host"] for p in app["extra_ports"]])
                with self.assertRaisesRegex(ValueError, "5353"):
                    source.reconfigure_app("dns", dns_port=5353)
            updated = source.reconfigure_app("dns", dns_port=2053)
            self.assertEqual({(2053, "tcp"), (2053, "udp")},
                             {(p["host"], p["proto"]) for p in updated["extra_ports"]})
            self.assertEqual([5335, 5335], [p["host"] for p in app["extra_ports"]])
            target = ContainerRuntime(Path(tmp) / "new")
            settings = source.export_backup()
            self.assertEqual(["dns"], target.import_backup(settings)["imported"])
            self.assertEqual(updated["extra_ports"], target.list_apps()[0]["extra_ports"])
            package = io.BytesIO()
            write_backup(source, package)
            package.seek(0)
            target = ContainerRuntime(Path(tmp) / "restored")
            self.assertEqual(["dns"], restore_backup(target, package)["imported"])
            self.assertEqual(updated["extra_ports"], target.list_apps()[0]["extra_ports"])

    def test_password_setup_with_no_initial_apps(self):
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(__file__).resolve().parents[1] / "preinstall.py"
            subprocess.run([sys.executable, str(script), "--data-dir", tmp, "--apps", "",
                            "--initial-password", "first-login-for-test"], check=True, capture_output=True)
            self.assertTrue(AuthManager(Path(tmp) / "auth.json").verify_password("first-login-for-test"))
            self.assertEqual({}, read_setup_results(Path(tmp)))

    @isolated_engine()
    def test_full_backup_restores_site_volume_and_stopped_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = ContainerRuntime(Path(tmp) / "old")
            payload = io.BytesIO()
            with zipfile.ZipFile(payload, "w") as archive:
                archive.writestr("index.htm", "original page")
                archive.writestr("assets/style.css", "a{}")
            source.deploy_site_zip("review", payload.getvalue(), port=8200)
            self.assertEqual("original page", source.get_site_html("site-review"))
            source.install_app(None, "saved-data", "docker.io/library/alpine:latest", env={"APP_PASSWORD": "example"})
            (source.apps_dir / "saved-data/data/notes.txt").write_text("local data", encoding="utf-8")
            source.control_app("site-review", "stop")

            package = io.BytesIO()
            write_backup(source, package)
            package.seek(0)
            target = ContainerRuntime(Path(tmp) / "new")
            result = restore_backup(target, package)
            self.assertIn("site-review", result["imported"])
            self.assertIn("saved-data", result["imported"])
            self.assertEqual("original page", target.get_site_html("site-review"))
            self.assertEqual("a{}", (target.apps_dir / "site-review/html/assets/style.css").read_text())
            self.assertEqual("local data", (target.apps_dir / "saved-data/data/notes.txt").read_text())
            self.assertEqual("stopped", target._state["apps"]["site-review"]["status"])
            self.assertEqual("example", target._state["apps"]["saved-data"]["env"]["APP_PASSWORD"])

            package.seek(0)
            written = target.apps_dir / "saved-data/data/notes.txt"
            written.write_text("newer data")
            self.assertEqual([], restore_backup(target, package)["imported"])
            self.assertEqual("newer data", written.read_text())

    @isolated_engine()
    def test_tailscale_status_exposes_login_and_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            runtime = ContainerRuntime(Path(tmp))
            runtime.install_app("tailscale", "tailscale", None)
            runtime.reconfigure_app("tailscale", tailscale_exit_node=True)
            data = {"BackendState": "Running", "Self": {"HostName": "pideck", "ExitNodeOption": True},
                    "TailscaleIPs": ["100.64.0.42"]}
            output = subprocess.CompletedProcess([], 0, stdout=json.dumps(data))
            with patch.object(runtime, "_run_cmd", return_value=output):
                result = runtime.tailscale_status()[0]
            self.assertTrue(result["exit_requested"])
            self.assertTrue(result["exit_available"])

            data = {"BackendState": "NeedsLogin", "AuthURL": "https://login.tailscale.com/example"}
            output = subprocess.CompletedProcess([], 1, stdout=json.dumps(data))
            with patch.object(runtime, "_run_cmd", return_value=output):
                result = runtime.tailscale_status()[0]
            self.assertEqual("NeedsLogin", result["state"])
            self.assertIn("auth_url", result)


if __name__ == "__main__":
    unittest.main()
