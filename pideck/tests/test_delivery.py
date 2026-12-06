"""Regression coverage for setup checks and migration between data directories."""

import io
import hashlib
import json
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
from auth import AuthManager
from preinstall import install_initial_app, read_setup_results
from readiness import OFFLINE_URL, STANDARD_URL, check_files
from runtime import ContainerRuntime


from engine_fixture import isolated_engine


class DeliveryTest(unittest.TestCase):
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
                self.assertEqual([1053, 1053], [p["host"] for p in app["extra_ports"]])
                with self.assertRaisesRegex(ValueError, "5353"):
                    source.reconfigure_app("dns", dns_port=5353)
            updated = source.reconfigure_app("dns", dns_port=2053)
            self.assertEqual({(2053, "tcp"), (2053, "udp")},
                             {(p["host"], p["proto"]) for p in updated["extra_ports"]})
            self.assertEqual([1053, 1053], [p["host"] for p in app["extra_ports"]])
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
                            "--initial-password", "first-login"], check=True, capture_output=True)
            self.assertTrue(AuthManager(Path(tmp) / "auth.json").verify_password("first-login"))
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
