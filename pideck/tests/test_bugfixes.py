"""Regression tests for backend, HTTP API, site parser, catalog, and setup scripts."""

import gzip
import http.cookiejar
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from auth import MAX_PASSWORD_CHARS, MAX_SESSIONS, AuthManager  # noqa: E402
from backup import restore_backup, write_backup  # noqa: E402
from catalog import APP_CATALOG, is_trusted_image  # noqa: E402
from engine_fixture import isolated_engine  # noqa: E402
from preinstall import main as preinstall_main  # noqa: E402
from runtime import (  # noqa: E402
    ContainerRuntime,
    _validate_volume_spec,
    validate_env_map,
    validate_image,
    validate_port,
)
from server import create_server  # noqa: E402
from site_page import legacy_starter, page_fields  # noqa: E402
from verify_integrity import _scan_python_imports  # noqa: E402


def _make_tar_gz(manifest_apps, entries):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        manifest = json.dumps({"format": "pideck-data-v1", "apps": manifest_apps}).encode("utf-8")
        mi = tarfile.TarInfo("manifest.json")
        mi.size = len(manifest)
        tf.addfile(mi, io.BytesIO(manifest))
        for name, is_dir, payload in entries:
            ti = tarfile.TarInfo(name)
            if is_dir:
                ti.type = tarfile.DIRTYPE
                ti.mode = 0o755
                tf.addfile(ti)
            else:
                ti.size = len(payload)
                ti.mode = 0o644
                tf.addfile(ti, io.BytesIO(payload))
    return buf.getvalue()


def _make_zip(files, *, compress_type=zipfile.ZIP_DEFLATED):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compress_type) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _req(opener, url, *, method="GET", payload=None, raw_bytes=None, content_type="application/json"):
    data = raw_bytes if raw_bytes is not None else (json.dumps(payload).encode("utf-8") if payload is not None else None)
    headers = {"Content-Type": content_type} if data is not None else {}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class BugfixRegressionTest(unittest.TestCase):
    @isolated_engine()
    def test_backup_restore_corrupt_trailer_and_path_conflicts(self):
        valid_tar_gz = _make_tar_gz([], [])
        corrupt_trailer = valid_tar_gz + b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03\xff\xff\xff\xff\x00\x00\x00\x00"
        conflicting_tar_gz = _make_tar_gz(
            [{"name": "app1", "start": False}],
            [
                ("apps/app1", True, b""),
                ("apps/app1/sub/file.txt", False, b"1"),
                ("apps/app1/sub", False, b"2"),
            ],
        )
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            with self.assertRaises(ValueError):
                restore_backup(rt, io.BytesIO(corrupt_trailer))
            with self.assertRaises(ValueError):
                restore_backup(rt, io.BytesIO(conflicting_tar_gz))

        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server("127.0.0.1", 0, Path(tmp))
            base = f"http://127.0.0.1:{srv.server_port}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                for bad_payload in (corrupt_trailer, conflicting_tar_gz):
                    st, body = _req(
                        opener,
                        f"{base}/api/backup/restore-data",
                        method="POST",
                        raw_bytes=bad_payload,
                        content_type="application/gzip",
                    )
                    self.assertEqual(st, 400)
                    self.assertIn("error", body)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join()

    def test_zip_extraction_rejects_encrypted_corrupt_and_zipbomb(self):
        base_zip = bytearray(_make_zip({"index.html": b"hello world" * 100}))

        # 1. Encrypted entry flag
        enc_zip = bytearray(base_zip)
        enc_zip[6] |= 1
        cd_pos = enc_zip.find(b"PK\x01\x02")
        enc_zip[cd_pos + 8] |= 1
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ContainerRuntime._extract_site_zip_safe(bytes(enc_zip), Path(tmp) / "html")

        # 2. Corrupted deflate payload / CRC mismatch
        bad_crc = bytearray(base_zip)
        bad_crc[45] ^= 0xFF
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ContainerRuntime._extract_site_zip_safe(bytes(bad_crc), Path(tmp) / "html")

        # 3. Real >50MB uncompressed size & forged central-directory size
        bomb_zip = bytearray(_make_zip({"index.html": b"0" * (51 * 1024 * 1024)}))
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ContainerRuntime._extract_site_zip_safe(bytes(bomb_zip), Path(tmp) / "html")
        forged_cd = bytearray(bomb_zip)
        cd = forged_cd.find(b"PK\x01\x02")
        forged_cd[cd + 24 : cd + 28] = struct.pack("<I", 10)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                ContainerRuntime._extract_site_zip_safe(bytes(forged_cd), Path(tmp) / "html")

        # 4. ./__MACOSX/ and .DS_Store ignored while foo.DS_Store is preserved
        clean_zip = _make_zip(
            {
                "./__MACOSX/._index.html": b"junk",
                ".DS_Store": b"junk",
                "index.html": b"ok",
                "foo.DS_Store": b"keep",
            }
        )
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "html"
            meta = ContainerRuntime._extract_site_zip_safe(clean_zip, target)
            self.assertEqual(meta["files_extracted"], 2)
            self.assertTrue((target / "index.html").is_file())
            self.assertTrue((target / "foo.DS_Store").is_file())
            self.assertFalse((target / ".DS_Store").exists())
            self.assertFalse((target / "__MACOSX").exists())

    @isolated_engine()
    def test_deploy_site_zip_validates_prefixed_name_and_port_before_disk_mutation(self):
        good_zip = _make_zip({"index.html": b"<h1>hi</h1>"})
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            long_name = "a" * 45  # 45 <= 48, but "site-" + 45 = 50 > 48
            with self.assertRaises(ValueError):
                rt.deploy_site_zip(long_name, good_zip, port=8095)
            self.assertFalse((rt.apps_dir / f"site-{long_name}").exists())

            with self.assertRaises(ValueError):
                rt.deploy_site_zip("good", good_zip, port=0)
            self.assertFalse((rt.apps_dir / "site-good").exists())

    @isolated_engine()
    def test_podman_remove_missing_container_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            rt.install_app("nginx", "web1", None, port=8120)

            def podman_no_container_with_name(args, timeout=120):
                if args[0] == "rm":
                    return subprocess.CompletedProcess(
                        args, 125, stdout="", stderr="Error: no container with name \"pideck-web1\" found"
                    )
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch.object(rt, "_run_cmd", side_effect=podman_no_container_with_name):
                res = rt.control_app("web1", "remove")
            self.assertEqual(res["status"], "removed")
            self.assertNotIn("web1", rt._state["apps"])

    @isolated_engine()
    def test_replace_container_rollback_completes_even_if_rm_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            rt.install_app("nginx", "web-rb", None, port=8121)
            calls = []

            def failing_replace(args, timeout=30):
                calls.append(args)
                if args[:3] == ["inspect", "-f", "{{.State.Status}}"]:
                    return subprocess.CompletedProcess(args, 0, stdout="running\n", stderr="")
                if args[:2] == ["inspect", "-f"]:
                    return subprocess.CompletedProcess(args, 0, stdout="{}\n", stderr="")
                if args[0] == "create":
                    return subprocess.CompletedProcess(args, 0, stdout="new-cid\n", stderr="")
                if args[:2] == ["start", "new-cid"]:
                    return subprocess.CompletedProcess(args, 1, stdout="", stderr="start failed deliberately")
                if args[:2] == ["rm", "-f"]:
                    return subprocess.CompletedProcess(args, 1, stdout="", stderr="rm failed during rollback")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch.object(rt, "_run_cmd", side_effect=failing_replace):
                with self.assertRaisesRegex(RuntimeError, "start failed deliberately"):
                    rt.reconfigure_app("web-rb", port=8122)

            actions = [(c[0], c[1] if len(c) > 1 else None) for c in calls]
            self.assertTrue(any(c[0] == "rename" and c[2] == "pideck-web-rb" for c in calls))
            self.assertIn(("start", "pideck-web-rb"), actions)

    def test_engine_auto_recovery_from_unavailable(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(ContainerRuntime, "_detect_engine", return_value="unavailable"):
                rt = ContainerRuntime(Path(tmp))
                self.assertEqual(rt.engine, "unavailable")
            with patch.object(ContainerRuntime, "_detect_engine", return_value="docker"):
                info = rt.get_runtime_info()
                self.assertEqual(info["engine"], "docker")
                self.assertEqual(rt.list_apps(), [])

    @isolated_engine()
    def test_validation_and_tmp_cleanup(self):
        for bad_port in (True, False, 1.5, -1, 65536, "abc"):
            with self.assertRaises(ValueError):
                validate_port(bad_port)

        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            with self.assertRaises(ValueError):
                rt.install_app("nginx", "bad-env", None, port=8123, env="not-a-dict")

            rt.install_app("nginx", "site-clean", None, port=8124, display_name="Keep Title")
            with self.assertRaises(ValueError):
                rt.reconfigure_app("site-clean", env="not-a-dict")

            unchanged = rt.reconfigure_app("site-clean", display_name="   ")
            self.assertEqual(unchanged["display_name"], "Keep Title")

            web_dir = rt.apps_dir / "site-clean" / "html"
            with patch("runtime.os.replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    rt.save_site_html("site-clean", "<h1>fail</h1>")
            self.assertFalse((web_dir / "index.html.tmp").exists())

    @isolated_engine()
    def test_server_auth_type_checks_and_strict_app_subpaths(self):
        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server("127.0.0.1", 0, Path(tmp))
            base = f"http://127.0.0.1:{srv.server_port}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                st, _ = _req(opener, f"{base}/api/auth/configure", method="POST", payload={"enabled": True, "password": None})
                self.assertEqual(st, 400)
                self.assertFalse(srv.auth.enabled)

                st, _ = _req(opener, f"{base}/api/auth/login", method="POST", payload={"password": None})
                self.assertEqual(st, 400)

                for missing_path in ("/api/apps/logs", "/api/apps/a/b/html", "/api/apps/html"):
                    st, _ = _req(opener, f"{base}{missing_path}")
                    self.assertEqual(st, 404, f"Expected 404 for {missing_path}, got {st}")
            finally:
                srv.shutdown()
                srv.server_close()
                t.join()

    def test_site_page_legacy_titles_and_catalog_trusted_images(self):
        title_158 = "A" * 155 + "&" + "BB"  # len == 158, HTML-escaped len == 162
        from html import escape

        starter = legacy_starter(escape(title_158))
        self.assertEqual(page_fields(starter)["title"], title_158)
        self.assertIsNone(page_fields(legacy_starter("   ")))

        for item in APP_CATALOG:
            self.assertTrue(is_trusted_image(item["image"]))
        self.assertTrue(is_trusted_image("nginx:alpine"))
        for bad in (
            "docker.io/library/foo/bar",
            "docker.io/library/",
            "docker.io/library/:latest",
            "localhost:5000/nginx",
            "registry:5000/nginx",
            "localhost/nginx",
        ):
            self.assertFalse(is_trusted_image(bad), f"Should be untrusted: {bad}")

    def test_setup_scripts_escaping_and_password_only_firstboot(self):
        # 1. sd_setup_mac_linux.sh safely single-quote escapes TSKEY and rejects newlines
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            boot = root / "boot"
            (src / "sd_card_boot").mkdir(parents=True)
            boot.mkdir()
            shutil.copyfile(ROOT / "sd_setup_mac_linux.sh", src / "sd_setup_mac_linux.sh")
            shutil.copyfile(ROOT / "sd_card_boot/meta-data", src / "sd_card_boot/meta-data")
            (src / "server.py").write_text("# stub\n", encoding="utf-8")
            shutil.copyfile(ROOT / "readiness.py", src / "readiness.py")
            check_stub = src / "check-release.sh"
            check_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            check_stub.chmod(0o755)

            tricky_key = "tskey-auth-$HOME'bar\"baz`uname`"
            res = subprocess.run(
                ["bash", str(src / "sd_setup_mac_linux.sh"), str(boot), tricky_key],
                capture_output=True,
                text=True,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            user_data = (boot / "user-data").read_text(encoding="utf-8")
            export_line = next(line.strip() for line in user_data.splitlines() if "export TS_AUTHKEY=" in line)
            eval_res = subprocess.run(
                ["bash", "-c", f"{export_line}\nprintf '%s' \"$TS_AUTHKEY\""],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertEqual(eval_res.stdout, tricky_key)

            newline_res = subprocess.run(
                ["bash", str(src / "sd_setup_mac_linux.sh"), str(boot), "tskey\nrm -rf /"],
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(newline_res.returncode, 0)

        # 2. Password-only setup (empty PIDECK_PREINSTALL_APPS) configures auth.json
        with tempfile.TemporaryDirectory() as tmp:
            data_dir = Path(tmp)
            with patch.object(sys, "argv", ["preinstall.py", "--data-dir", tmp, "--apps", "", "--initial-password", "test-first-password"]):
                preinstall_main()
            auth_cfg = json.loads((data_dir / "auth.json").read_text(encoding="utf-8"))
            self.assertTrue(auth_cfg["enabled"])

        # 3. Verify pideck-firstboot.sh runs preinstall.py when PIDECK_PREINSTALL_APPS is empty and PIDECK_PASSWORD is set
        firstboot = (ROOT / "sd_card_boot/pideck-firstboot.sh").read_text(encoding="utf-8")
        self.assertIn('[[ -n "${PREINSTALL_APPS}" || -n "${PIDECK_PASS_VAL}" ]]', firstboot)
        self.assertIn("After=network-online.target docker.service", firstboot)
        self.assertIn("hostname -s", firstboot)

    @isolated_engine()
    def test_http_security_headers_host_csrf_and_post_backup(self):
        import http.client

        with tempfile.TemporaryDirectory() as tmp:
            srv = create_server("127.0.0.1", 0, Path(tmp))
            port = srv.server_port
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                def raw_call(method, path, *, headers=None, body=None):
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(method, path, body=body, headers=headers or {})
                        resp = conn.getresponse()
                        data = resp.read()
                        return resp.status, dict(resp.getheaders()), data
                    finally:
                        conn.close()

                # DNS rebinding: reject non-loopback Host header on loopback server
                st, _, _ = raw_call("GET", "/", headers={"Host": "evil.example:8090"})
                self.assertEqual(st, 403)

                # Valid Host: CSP sha256 + Referrer-Policy present; Sec-Fetch-Site allowed on /
                st, hdrs, _ = raw_call(
                    "GET",
                    "/",
                    headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(st, 200)
                low_hdrs = {k.lower(): v for k, v in hdrs.items()}
                self.assertIn("script-src 'self' 'sha256-", low_hdrs.get("content-security-policy", ""))
                self.assertEqual(low_hdrs.get("referrer-policy"), "same-origin")

                # Cross-site fetch rejected on /api/*
                st, _, _ = raw_call(
                    "GET",
                    "/api/system",
                    headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"},
                )
                self.assertEqual(st, 403)

                # Null Origin and mismatched Referer rejected on POST
                st, _, _ = raw_call(
                    "POST",
                    "/api/backup/export",
                    headers={"Host": f"127.0.0.1:{port}", "Origin": "null", "Content-Type": "application/json"},
                    body=b"{}",
                )
                self.assertEqual(st, 403)
                st, _, _ = raw_call(
                    "POST",
                    "/api/backup/export",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Referer": "http://evil.example/csrf",
                        "Content-Type": "application/json",
                    },
                    body=b"{}",
                )
                self.assertEqual(st, 403)

                # GET /api/backup/data -> 405 Method Not Allowed; POST -> 200 gzip archive
                st, _, _ = raw_call("GET", "/api/backup/data", headers={"Host": f"127.0.0.1:{port}"})
                self.assertEqual(st, 405)
                st, hdrs, gz_body = raw_call(
                    "POST",
                    "/api/backup/data",
                    headers={
                        "Host": f"127.0.0.1:{port}",
                        "Origin": f"http://127.0.0.1:{port}",
                        "Sec-Fetch-Site": "same-origin",
                    },
                )
                self.assertEqual(st, 200)
                raw_tar = gzip.decompress(gz_body)
                with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:") as tf:
                    self.assertIn("manifest.json", tf.getnames())
            finally:
                srv.shutdown()
                srv.server_close()
                t.join()

    @isolated_engine()
    def test_auth_hardening_and_file_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            auth_file = root / "auth.json"
            mgr = AuthManager(auth_file)
            with self.assertRaises(ValueError):
                mgr.set_password("x" * (MAX_PASSWORD_CHARS + 1))

            mgr.set_password("CorrectHorseBattery!1")
            self.assertEqual(auth_file.stat().st_mode & 0o777, 0o600)
            self.assertFalse(mgr.verify_password("x" * (MAX_PASSWORD_CHARS + 1)))

            first_token = mgr.create_session()
            for _ in range(MAX_SESSIONS + 5):
                mgr.create_session()
            self.assertLessEqual(len(mgr.sessions), MAX_SESSIONS)
            self.assertNotIn(first_token, mgr.sessions)

            rt = ContainerRuntime(root)
            rt.install_app("nginx", "perm-web", None, port=8130)
            self.assertEqual((root / "state.json").stat().st_mode & 0o777, 0o600)

    @isolated_engine()
    def test_runtime_env_file_isolation_and_input_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            recorded = []
            orig_run = rt._run_cmd

            def spy_run(args, timeout=120):
                recorded.append(list(args))
                if "--env-file" in args:
                    env_idx = args.index("--env-file") + 1
                    self.assertTrue(Path(args[env_idx]).is_file())
                return orig_run(args, timeout=timeout)

            secret = "tskey-auth-secret123"
            with patch.object(rt, "_run_cmd", side_effect=spy_run):
                rt.install_app("tailscale", "ts-sec", None, env={"TS_AUTHKEY": secret})

            create_cmds = [c for c in recorded if c and c[0] == "create"]
            self.assertEqual(len(create_cmds), 1)
            self.assertIn("--env-file", create_cmds[0])
            self.assertEqual(create_cmds[0][-2], "--")
            for c in recorded:
                for token in c:
                    self.assertNotIn(secret, token)
            self.assertEqual(list(rt.data_dir.glob(".env-*.tmp")), [])

            for bad_img in ("--privileged", "-v", "foo/../bar"):
                with self.assertRaises(ValueError):
                    validate_image(bad_img)

            for bad_env in ({"BAD-KEY": "1"}, {"OK": "a\nb"}, {"OK": "a\x00b"}):
                with self.assertRaises(ValueError):
                    validate_env_map(bad_env)

            app_dir = rt.apps_dir / "ts-sec"
            with self.assertRaises(ValueError):
                _validate_volume_spec(app_dir, {"host": "../escape", "container": "/data"})
            symlink_path = app_dir / "symvol"
            symlink_path.symlink_to(tmp)
            with self.assertRaises(ValueError):
                _validate_volume_spec(app_dir, {"host": "symvol", "container": "/data"})

            rt._state["apps"]["ts-sec"]["accent"] = "red; background:url(javascript:alert(1))"
            self.assertEqual(rt._public_record(rt._state["apps"]["ts-sec"])["accent"], "#007AFF")

    @isolated_engine()
    def test_runtime_update_preserves_stopped_state_and_tailscale_stopped(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            rt.install_app("nginx", "stopped-web", None, port=8131, start=False)
            calls = []

            def fake_update(args, timeout=120):
                calls.append(args)
                if args[:2] == ["inspect", "-f"] and "{{.State.Status}}" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="exited\n", stderr="")
                if args[:2] == ["inspect", "-f"] and "{{.State.Running}}" in args:
                    return subprocess.CompletedProcess(args, 0, stdout="false\n", stderr="")
                if args[0] == "create":
                    return subprocess.CompletedProcess(args, 0, stdout="updated-cid\n", stderr="")
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

            with patch.object(rt, "_run_cmd", side_effect=fake_update):
                res = rt.control_app("stopped-web", "update")
            self.assertEqual(res["status"], "stopped")
            self.assertFalse(any(c and c[0] == "start" for c in calls))

            rt.install_app("tailscale", "tailscale", None, start=False)
            with patch.object(
                rt,
                "_run_cmd",
                return_value=subprocess.CompletedProcess(
                    ["exec", "pideck-tailscale"],
                    1,
                    stdout="",
                    stderr="Error response from daemon: Container pideck-tailscale is not running",
                ),
            ):
                ts_items = rt.tailscale_status()
            self.assertEqual(len(ts_items), 1)
            self.assertEqual(ts_items[0]["state"], "Stopped")

    @isolated_engine()
    def test_backup_fifo_skip_integrity_and_catalog_hardening(self):
        with tempfile.TemporaryDirectory() as tmp:
            rt = ContainerRuntime(Path(tmp))
            rt.install_app("nginx", "fifo-app", None, port=8132, start=False)
            fifo_path = rt.apps_dir / "fifo-app" / "html" / "pipe.fifo"
            os.mkfifo(fifo_path)
            buf = io.BytesIO()
            write_backup(rt, buf)
            buf.seek(0)
            with tarfile.open(fileobj=buf, mode="r:gz") as tf:
                names = tf.getnames()
            self.assertFalse(any("pipe.fifo" in n for n in names))

            bad_py = Path(tmp) / "bad_dep.py"
            bad_py.write_text("import not_in_python_stdlib_xyz\n", encoding="utf-8")
            self.assertTrue(_scan_python_imports(bad_py, set()))
            good_py = Path(tmp) / "ok_dep.py"
            good_py.write_text("import json, pathlib\n", encoding="utf-8")
            self.assertEqual(_scan_python_imports(good_py, set()), [])

            zip_main_path = ROOT.parent / (
                "tools/zip_main.py" if (ROOT.parent / "tools/zip_main.py").is_file() else "__main__.py"
            )
            if zip_main_path.is_file():
                import importlib.util

                spec = importlib.util.spec_from_file_location("pideck_zip_main", zip_main_path)
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)

                sym_zip = Path(tmp) / "sym.zip"
                with zipfile.ZipFile(sym_zip, "w") as zf:
                    zi = zipfile.ZipInfo("pideck/evil-link")
                    zi.external_attr = (0o120777 << 16)
                    zf.writestr(zi, "/etc/passwd")
                with zipfile.ZipFile(sym_zip) as zf, tempfile.TemporaryDirectory() as out_dir:
                    with self.assertRaises(zipfile.BadZipFile):
                        mod._safe_extract_pideck(zf, Path(out_dir))

                trav_zip = Path(tmp) / "trav.zip"
                with zipfile.ZipFile(trav_zip, "w") as zf:
                    zf.writestr("pideck/../escape.txt", "oops")
                with zipfile.ZipFile(trav_zip) as zf, tempfile.TemporaryDirectory() as out_dir:
                    with self.assertRaises(zipfile.BadZipFile):
                        mod._safe_extract_pideck(zf, Path(out_dir))

        by_id = {tpl["id"]: tpl for tpl in APP_CATALOG}
        self.assertNotIn("SYS_MODULE", by_id["wg-easy"].get("cap_add", []))
        adguard_hosts = [ep["host"] for ep in by_id["adguard-home"].get("extra_ports", [])]
        self.assertIn(5335, adguard_hosts)
        self.assertNotIn(5353, adguard_hosts)

        html = (ROOT / "static/index.html").read_text(encoding="utf-8")
        for line in html.splitlines():
            if 'target="_blank"' in line:
                self.assertIn("noopener", line)
                self.assertIn("noreferrer", line)

        firstboot = (ROOT / "sd_card_boot/pideck-firstboot.sh").read_text(encoding="utf-8")
        self.assertNotIn("--ts-authkey", firstboot)
        self.assertNotIn("--initial-password", firstboot)
        self.assertIn('TS_AUTHKEY="${TS_AUTHKEY_VAL}"', firstboot)
        self.assertIn('PIDECK_PASSWORD="${PIDECK_PASS_VAL}"', firstboot)
        self.assertIn("chmod 0700", firstboot)
        self.assertIn("user-data", firstboot)


    def test_site_html_never_follows_container_planted_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = ContainerRuntime(root / "data")
            web = root / "data" / "apps" / "site-x" / "html"
            web.mkdir(parents=True)
            rt._state["apps"]["site-x"] = {"name": "site-x", "data_path": str(web.parent),
                                           "editable_web_sub": "html", "logs": [], "display_name": "x"}
            secret = root / "host_secret"
            secret.write_text("TOP SECRET")
            secret.chmod(0o600)
            # Reading through a planted index.html symlink is refused.
            os.symlink(secret, web / "index.html")
            with self.assertRaises(ValueError):
                rt.get_site_html("site-x")
            # Saving replaces the symlink itself and leaves the target untouched.
            os.symlink(secret, web / "index.html.tmp")
            rt.save_site_html("site-x", "<p>new</p>")
            self.assertEqual(secret.read_text(), "TOP SECRET")
            self.assertEqual(secret.stat().st_mode & 0o777, 0o600)
            self.assertFalse((web / "index.html").is_symlink())
            self.assertEqual((web / "index.html").stat().st_mode & 0o777, 0o644)
            self.assertEqual(rt.get_site_html("site-x"), "<p>new</p>")
            self.assertEqual(sorted(p.name for p in web.iterdir()), ["index.html", "index.html.tmp"])
            # A FIFO must not block the runtime lock.
            (web / "index.html").unlink()
            os.mkfifo(web / "index.html")
            with self.assertRaises(ValueError):
                rt.get_site_html("site-x")
            (web / "index.html").unlink()
            # CRLF content keeps the previous read_text() newline semantics.
            (web / "index.html").write_bytes(b"a\r\nb")
            self.assertEqual(rt.get_site_html("site-x"), "a\nb")

    def test_install_does_not_write_through_dangling_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rt = ContainerRuntime(root / "data")
            web = root / "data" / "apps" / "site-y" / "html"
            web.mkdir(parents=True)
            target = root / "created_by_attacker"
            os.symlink(target, web / "index.html")
            with patch.object(rt, "require_engine"), \
                 patch.object(rt, "_validate_ports_available"), \
                 patch.object(rt, "_run_cmd", return_value=""):
                try:
                    rt.install_app("nginx", "site-y", None, port=18085)
                except Exception:
                    pass
            self.assertFalse(os.path.lexists(target))

if __name__ == "__main__":
    unittest.main()
