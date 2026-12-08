#!/usr/bin/env python3
"""
PiDeck End-to-End Verification & Bug Regression Suite (v1.2).
Verification suites include:
1. Static AST / CDN / Registry security audit
2. Live server HTML + Health + System + Rootless-safe Catalog
3. Default port preservation + Primary port, extra_ports & reserved dashboard port collision
4. Static site creation + Live HTML read/edit persistence (Japanese UTF-8)
5. Live app reconfiguration (port/env update while preserving masked secrets)
6. App lifecycle (stop/start/restart/update/logs/remove) + secret masking
7. Input injection rejection + CSRF Origin mismatch (403) + Concurrency stress
8. Backup export -> remove -> Backup import/restore roundtrip
9. Passcode auth lock + Brute-force rate limiting (429) + login + audit
10. ZIP publication, stable web root and rollback
11. Health checks and first-boot app setup
12. LAN first login and previously saved settings
"""

import concurrent.futures
import ssl
import json
import os
import secrets
import sys
import tempfile
import threading
import urllib.error
import io
import urllib.request
import zipfile
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from server import create_server, main as server_main  # noqa: E402
from verify_integrity import run_security_audit  # noqa: E402


def make_opener(certificate=None):
    if certificate:
        context = ssl.create_default_context(cafile=str(certificate))
        return urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))
    return urllib.request.build_opener()


def req_json(opener, base_url, path, method="GET", payload=None, extra_headers=None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with opener.open(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            if path in ("/api/auth/login", "/api/auth/configure") and "token" in body:
                assert resp.headers.get("Set-Cookie") is None
                opener.addheaders = [("Authorization", "Bearer " + body["token"])]
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def check_lan_first_login() -> None:
    password = secrets.token_urlsafe(24)
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        with create_server("0.0.0.0", 0, directory) as srv:
            base = f"https://127.0.0.1:{srv.server_port}"
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                certificate = directory / "tls/server.crt"
                client = make_opener(certificate)
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}/api/health", timeout=3)
                except OSError:
                    pass
                else:
                    raise AssertionError("The LAN dashboard must require TLS")
                status, body = req_json(client, base, "/api/apps")
                assert status == 401 and body["setup_required"]
                status, _ = req_json(client, base, "/api/auth/configure", "POST", {"enabled": True, "password": password})
                assert status == 401
                status, _ = req_json(client, base, "/api/auth/login", "POST", {"password": ""})
                assert status == 401
                with patch.object(sys, "argv", ["server.py", "--init-password", "--data-dir", tmp]), \
                        patch("getpass.getpass", return_value=password):
                    server_main()
                status, body = req_json(client, base, "/api/auth/status")
                assert status == 200 and body["enabled"] and not body["authenticated"] and not body["setup_required"]
                status, _ = req_json(client, base, "/api/auth/login", "POST", {"password": password})
                assert status == 200
                status, _ = req_json(client, base, "/api/apps")
                assert status == 200
                status, _ = req_json(client, base, "/api/auth/configure", "POST", {"enabled": False})
                assert status == 400
                status, _ = req_json(make_opener(certificate), base, "/api/apps")
                assert status == 401
                config = directory / "auth.json"
                good = config.read_bytes()
                config.write_text("{")
                assert req_json(client, base, "/api/apps")[0] == 503
                config.write_bytes(good)
                assert req_json(client, base, "/api/apps")[0] == 401
            finally:
                srv.shutdown()
                thread.join()
        with create_server("0.0.0.0", 0, directory) as restarted:
            assert restarted.auth.verify_password(password) and not restarted.auth.validate_session(None)
        (directory / "auth.json").write_text('{"enabled": false}', encoding="utf-8")
        with create_server("0.0.0.0", 0, directory) as migrated:
            assert migrated.auth.setup_required and not migrated.auth.validate_session(None)


from engine_fixture import isolated_engine


@isolated_engine()
def run_e2e() -> None:
    print("[1/12] Running static security & integrity audit...")
    audit = run_security_audit()
    assert audit["passed"], f"Security audit failed: {audit}"
    print(f"  -> OK ({audit['files_scanned']} files verified, 0 AST/CDN issues)")

    with tempfile.TemporaryDirectory(prefix="pideck_e2e_") as tmp:
        srv = create_server("127.0.0.1", 0, Path(tmp))
        port = srv.server_address[1]
        base = f"http://127.0.0.1:{port}"
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()

        try:
            opener = make_opener()

            print("[2/12] Testing UI HTML, Health, System & Rootless-safe Catalog...")
            with opener.open(f"{base}/", timeout=5) as r:
                html = r.read().decode("utf-8")
                assert r.status == 200
                assert "PiDeck" in html and "pointer-events: none" in html
                assert "onclick=" not in html, "Found inline onclick handler!"
            st, health = req_json(opener, base, "/api/health")
            assert st == 200 and health["ok"] is True

            st, cat = req_json(opener, base, "/api/catalog")
            assert st == 200 and len(cat["items"]) >= 9
            for item in cat["items"]:
                dp = item["default_port"]
                assert dp == 0 or dp >= 1024

            print("[3/12] Regression: Default port, extra_ports & reserved dashboard port collisions...")
            st, caddy = req_json(opener, base, "/api/apps/install", method="POST", payload={"template_id": "caddy"})
            assert st == 201 and caddy["app"]["port"] == 8081

            # Primary port collision
            st, clash = req_json(
                opener, base, "/api/apps/install", method="POST",
                payload={"template_id": "nginx", "name": "nginx-clash", "port": 8081},
            )
            assert st == 400 and "8081" in clash["error"]

            # Reserved dashboard port collision
            st, rclash = req_json(
                opener, base, "/api/apps/install", method="POST",
                payload={"template_id": "nginx", "name": "nginx-self", "port": port},
            )
            assert st == 400 and str(port) in rclash["error"]

            # extra_ports collision (Nginx Proxy Manager uses extra_ports 8088, 8443)
            st, npm1 = req_json(opener, base, "/api/apps/install", method="POST", payload={"template_id": "nginx-proxy-manager"})
            assert st == 201 and npm1["app"]["port"] == 8181
            st, npm2 = req_json(
                opener, base, "/api/apps/install", method="POST",
                payload={"template_id": "nginx-proxy-manager", "name": "npm-2", "port": 8182},
            )
            assert st == 400 and "8088" in npm2["error"], f"extra_ports collision missed: {st} {npm2}"

            print("[4/12] Testing Static Site HTML Editor & Japanese UTF-8 persistence...")
            st, site = req_json(
                opener, base, "/api/apps/install", method="POST",
                payload={"template_id": "nginx", "name": "site-portfolio", "display_name": "ポートフォリオ", "port": 8085, "static_html": "<h1>初期</h1>"},
            )
            assert st == 201
            st, saved = req_json(opener, base, "/api/apps/site-portfolio/html", method="POST", payload={"html": "<h1>更新済み日本語</h1>"})
            assert st == 200
            st, got = req_json(opener, base, "/api/apps/site-portfolio/html")
            assert st == 200 and "更新済み日本語" in got["html"]

            print("[5/12] Testing Reconfiguration, Secret Mask Preservation & Tailscale Exit Node...")
            st, ts = req_json(
                opener, base, "/api/apps/install", method="POST",
                payload={"template_id": "tailscale", "name": "ts-test", "env": {"TS_AUTHKEY": "tskey-auth-secret123", "TS_HOSTNAME": "old-pi"}},
            )
            assert st == 201
            assert "tskey-auth-secret123" not in ts["app"]["run_command"]
            assert ts["app"]["tailscale_exit_node"] is False
            assert "/dev/net/tun" not in ts["app"]["run_command"]
            st, rec = req_json(
                opener, base, "/api/apps/ts-test/reconfigure", method="POST",
                payload={
                    "display_name": "Tailscale Main",
                    "env": {"TS_AUTHKEY": "••••••••", "TS_HOSTNAME": "fedora-pi4", "TS_EXTRA_ARGS": "--accept-dns=false"},
                    "tailscale_exit_node": True,
                },
            )
            assert st == 200 and rec["app"]["env"]["TS_HOSTNAME"] == "fedora-pi4"
            assert rec["app"]["env"]["TS_AUTHKEY"] == "••••••••"
            assert rec["app"]["tailscale_exit_node"] is True
            assert rec["app"]["env"]["TS_EXTRA_ARGS"] == "--accept-dns=false --advertise-exit-node=true"
            assert rec["app"]["env"]["TS_AUTH_ONCE"] == "false"
            st, rec = req_json(opener, base, "/api/apps/ts-test/reconfigure", "POST", {"tailscale_exit_node": False})
            assert st == 200 and rec["app"]["tailscale_exit_node"] is False
            assert rec["app"]["env"]["TS_EXTRA_ARGS"] == "--accept-dns=false --advertise-exit-node=false"
            st, _ = req_json(opener, base, "/api/apps/caddy/reconfigure", "POST", {"tailscale_exit_node": True})
            assert st == 400
            st, _ = req_json(opener, base, "/api/apps/ts-test/reconfigure", "POST", {"tailscale_exit_node": "false"})
            assert st == 400
            st, rec = req_json(
                opener, base, "/api/apps/install", "POST",
                {
                    "template_id": "tailscale",
                    "name": "ts-new",
                    "env": {"TS_USERSPACE": "false"},
                    "tailscale_exit_node": True,
                },
            )
            assert st == 201 and rec["app"]["tailscale_exit_node"] is True
            assert "--device /dev/net/tun:/dev/net/tun" in rec["app"]["run_command"]

            print("[6/12] Testing Lifecycle (stop/start/restart/update/logs/remove)...")
            for action, expected in (("stop", "stopped"), ("start", "running"), ("restart", "running"), ("update", "running")):
                st, res = req_json(opener, base, f"/api/apps/ts-test/{action}", method="POST", payload={})
                assert st == 200 and res["app"]["status"] == expected
            st, logs = req_json(opener, base, "/api/apps/ts-test/logs?tail=20")
            assert st == 200 and len(logs["lines"]) >= 3
            st, rem = req_json(opener, base, "/api/apps/ts-test/remove", method="POST", payload={})
            assert st == 200 and rem["app"]["status"] == "removed"

            print("[7/12] Testing Injection Protection, CSRF Origin Guard & Concurrency...")
            st, _ = req_json(opener, base, "/api/apps/install", method="POST", payload={"name": "bad", "image": "nginx; rm -rf /", "port": 9999})
            assert st == 400
            st, _ = req_json(
                opener, base, "/api/apps/install", method="POST",
                payload={"template_id": "caddy", "name": "csrf-test", "port": 8099},
                extra_headers={"Origin": "https://evil.example.com"},
            )
            assert st == 403
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs = [pool.submit(req_json, make_opener(), base, "/api/system") for _ in range(12)]
                for f in futs:
                    s, d = f.result()
                    assert s == 200 and "metrics" in d

            print("[8/12] Testing Backup Export -> Delete -> Backup Import Restore...")
            st, bk = req_json(opener, base, "/api/backup/export")
            assert st == 200 and bk["format"] == "pideck-backup-v1"
            st, _ = req_json(opener, base, "/api/apps/caddy/remove", method="POST", payload={})
            assert st == 200
            st, imp = req_json(opener, base, "/api/backup/import", method="POST", payload=bk)
            assert st == 200 and "caddy" in imp["imported"]

            print("[9/12] Testing Auth Lock, Brute-Force Rate Limit (429) & Login...")
            st, cfg = req_json(opener, base, "/api/auth/configure", method="POST", payload={"enabled": True, "password": "rpi-test-secret-2026"})
            assert st == 200 and cfg["enabled"] is True

            anon = make_opener()
            st, _ = req_json(anon, base, "/api/apps")
            assert st == 401
            # 5 failed logins trigger 429 on the 6th attempt
            for _ in range(5):
                st, _ = req_json(anon, base, "/api/auth/login", method="POST", payload={"password": "wrong"})
                assert st == 401
            st, rl = req_json(anon, base, "/api/auth/login", method="POST", payload={"password": "wrong"})
            assert st == 429, f"Expected 429 rate limit, got {st} {rl}"

            # Clear rate limit via auth manager for final valid login check
            srv.auth.clear_failed_logins("127.0.0.1")
            st, _ = req_json(anon, base, "/api/auth/login", method="POST", payload={"password": "rpi-test-secret-2026"})
            assert st == 200
            st, sec = req_json(anon, base, "/api/security/audit")
            assert st == 200 and sec["passed"] is True and sec["auth_enabled"] is True


            print("[10/12] Testing ZIP Site Deploy, Auto-Unwrap, In-Place Update & Zip-Slip Block...")
            def _make_zip(files):
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                    for k, v in files.items():
                        zf.writestr(k, v)
                return buf.getvalue()

            good_zip = _make_zip({
                "myblog/index.html": "<h1>ZIPサイト</h1>".encode("utf-8"),
                "myblog/案内.txt": "日本語OK".encode("utf-8"),
            })
            zreq = urllib.request.Request(f"{base}/api/sites/deploy-zip?name=myblog&port=8086", data=good_zip, method="POST", headers={"Content-Type": "application/zip"})
            with anon.open(zreq, timeout=5) as zr:
                zres = json.loads(zr.read().decode("utf-8"))
                assert zr.status == 201 and zres["files_extracted"] == 2 and zres["unwrapped_dir"] == "myblog"

            upd_zip = _make_zip({"index.html": "<h1>更新後ZIP</h1>".encode("utf-8")})
            ureq = urllib.request.Request(f"{base}/api/apps/site-myblog/upload-zip", data=upd_zip, method="POST", headers={"Content-Type": "application/zip"})
            web_dir = Path(zres["app"]["data_path"]) / "html"
            with ExitStack() as held:
                if hasattr(os, "O_DIRECTORY"):
                    fd = os.open(web_dir, os.O_RDONLY | os.O_DIRECTORY)
                    held.callback(os.close, fd)
                with anon.open(ureq, timeout=5) as ur:
                    assert ur.status == 200
                if hasattr(os, "O_DIRECTORY"):
                    assert os.path.samestat(os.fstat(fd), web_dir.stat())
            assert (web_dir / "index.html").read_text(encoding="utf-8") == "<h1>更新後ZIP</h1>"
            assert not (web_dir / "案内.txt").exists()

            # A publication error after installing an asset must restore the old site.
            replace = Path.replace
            def fail_new_index(path, destination):
                if path.name == "index.html" and path.parent.name.startswith(".pideck-upload-"):
                    raise OSError("simulated publication error")
                return replace(path, destination)

            with patch.object(Path, "replace", fail_new_index):
                try:
                    srv.runtime.update_site_zip("site-myblog", _make_zip({"asset.css": b"new", "index.html": b"new"}))
                except OSError as exc:
                    assert "simulated" in str(exc)
                else:
                    raise AssertionError("Expected the publication to fail")
            assert (web_dir / "index.html").read_text(encoding="utf-8") == "<h1>更新後ZIP</h1>"
            assert not (web_dir / "asset.css").exists()

            # Files kept by "remove" must survive a failed redeployment.
            srv.runtime.control_app("site-myblog", "remove")
            try:
                srv.runtime.deploy_site_zip("myblog", good_zip, port=port)
            except ValueError as exc:
                assert str(port) in str(exc)
            else:
                raise AssertionError("Expected a reserved port collision")
            assert (web_dir / "index.html").read_text(encoding="utf-8") == "<h1>更新後ZIP</h1>"

            evil_zip = _make_zip({"../../evil.txt": b"blocked"})
            ereq = urllib.request.Request(f"{base}/api/sites/deploy-zip?name=evil&port=8087", data=evil_zip, method="POST", headers={"Content-Type": "application/zip"})
            try:
                anon.open(ereq, timeout=5)
                raise AssertionError("Zip-Slip was not blocked!")
            except urllib.error.HTTPError as exc:
                assert exc.code == 400

            print("[11/12] Testing HEAD Healthcheck & First-Boot Preinstaller...")
            for hp in ("/", "/api/health"):
                hreq = urllib.request.Request(f"{base}{hp}", method="HEAD")
                with urllib.request.urlopen(hreq, timeout=5) as hr:
                    assert hr.status == 200
            from preinstall import run_preinstall
            with tempfile.TemporaryDirectory() as ptmp:
                pres = run_preinstall(Path(ptmp), ["tailscale", "nginx", "caddy"], ts_authkey="tskey-auth-test")
                assert "caddy" in pres["installed"]

            print("[12/12] Testing first LAN login, local setup, restart and migration...")
            check_lan_first_login()
            print("ALL 12 E2E & REGRESSION TEST SUITES PASSED!")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    run_e2e()
