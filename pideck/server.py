#!/usr/bin/env python3
"""
PiDeck — Apple-inspired Raspberry Pi Home Server Manager (v1.2).
Pure Python 3 standard library HTTP server & REST API (zero pip dependencies).
"""

import argparse
import getpass
import http.cookies
import json
import shutil
import socket
import sys
import tempfile
from contextlib import ExitStack
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

from auth import AuthManager
from backup import restore_backup, write_backup
from catalog import get_app_template, get_catalog
from metrics import collect_system_metrics
from preinstall import install_initial_app, read_setup_results
from readiness import DEFAULT_APPS, PROJECT_URL, report as readiness_report, verify_files
from registry_lock import RegistryInUse, registry_writer
from runtime import ContainerRuntime
from site_page import PageChanged, page_fields, render_page, revision
from verify_integrity import run_security_audit

BASE_DIR = Path(__file__).resolve().parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"
MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MB
MAX_ZIP_BYTES = 25 * 1024 * 1024  # 25 MB


class PiDeckServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = False
    registry_guard = None

    def server_close(self):
        super().server_close()
        if self.registry_guard is not None:
            self.registry_guard.close()

    def __init__(self, server_address, handler_cls, runtime: ContainerRuntime, auth: AuthManager, bind_host: str, bind_port: int):
        super().__init__(server_address, handler_cls)
        self.runtime = runtime
        self.auth = auth
        self.auth.password_required = not ip_address(self.server_address[0]).is_loopback
        self.bind_host = bind_host
        self.bind_port = bind_port


class PiDeckHandler(BaseHTTPRequestHandler):
    server: PiDeckServer

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write(f"[PiDeck] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()

    def _get_session_token(self) -> Optional[str]:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        c = http.cookies.SimpleCookie()
        try:
            c.load(raw)
        except Exception:
            return None
        morsel = c.get("pideck_session")
        return morsel.value if morsel else None

    def _is_authenticated(self) -> bool:
        return self.server.auth.validate_session(self._get_session_token())

    def _check_csrf_origin(self) -> bool:
        origin = self.headers.get("Origin")
        host = self.headers.get("Host")
        if not origin or not host:
            return True
        parsed_origin = urlparse(origin)
        return parsed_origin.netloc == host

    def _send_json(self, payload: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self._write_body(body)

    def _send_html(self, path: Path) -> None:
        if not path.exists():
            self._send_json({"error": "UI file not found"}, status=404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self._write_body(body)

    def _write_body(self, body: bytes) -> None:
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _read_json_body(self) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("Content-Length ヘッダが不正です。")
        if length < 0:
            raise ValueError("Content-Length ヘッダが不正です。")
        if length == 0:
            return {}
        if length > MAX_BODY_BYTES:
            raise ValueError("リクエストサイズが大きすぎます。")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSONオブジェクトを指定してください。")
        return data

    def _require_auth(self) -> bool:
        if self._is_authenticated():
            return True
        self._send_json({
            "error": "認証が必要です。",
            "auth_required": True,
            "setup_required": self.server.auth.setup_required,
        }, status=HTTPStatus.UNAUTHORIZED)
        return False

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/api/health"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if parsed.path != "/api/health" else "application/json; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._send_html(STATIC_INDEX)
            return

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "version": "1.8.1",
                    "engine": self.server.runtime.engine,
                    "demo_mode": False,
                }
            )
            return

        if path == "/api/auth/status":
            self._send_json(
                {
                    "enabled": self.server.auth.enabled,
                    "authenticated": self._is_authenticated(),
                    "setup_required": self.server.auth.setup_required,
                }
            )
            return

        if not self._require_auth():
            return

        try:
            if path == "/api/system":
                metrics = collect_system_metrics()
                self._send_json(
                    {
                        "metrics": metrics,
                        "runtime": self.server.runtime.get_runtime_info(),
                        "server": {
                            "host": self.server.bind_host,
                            "port": self.server.bind_port,
                            "auth_enabled": self.server.auth.enabled,
                            "password_required": self.server.auth.password_required,
                        },
                    }
                )
                return

            if path == "/api/catalog":
                self._send_json({"items": get_catalog()})
                return

            if path == "/api/apps":
                self._send_json({"items": self.server.runtime.list_apps()})
                return

            if path == "/api/backup/export":
                self._send_json(self.server.runtime.export_backup())
                return

            if path == "/api/backup/data":
                runtime = self.server.runtime
                with tempfile.TemporaryFile(dir=runtime.data_dir) as package:
                    write_backup(runtime, package)
                    size = package.tell()
                    package.seek(0)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/gzip")
                    self.send_header("Content-Disposition", 'attachment; filename="pideck-data.tar.gz"')
                    self.send_header("Content-Length", str(size))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.end_headers()
                    try:
                        shutil.copyfileobj(package, self.wfile)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                return

            if path == "/api/setup/readiness":
                runtime = self.server.runtime
                try:
                    runtime.require_engine()
                except RuntimeError:
                    pass
                templates = {template["image"]: template for app in DEFAULT_APPS if (template := get_app_template(app))}
                for record in runtime.export_backup()["apps"]:
                    image = record["image"]
                    template = get_app_template(record["template_id"]) or {}
                    templates.setdefault(image, {"id": record["template_id"], "image": image,
                                                 "name": record["display_name"],
                                                 "source_url": template.get("source_url", PROJECT_URL)})
                report = readiness_report(runtime.engine, list(templates.values()))
                self._send_json(report)
                return

            if path == "/api/setup/apps":
                self._send_json({"items": list(read_setup_results(self.server.runtime.data_dir).values())})
                return

            if path == "/api/tailscale/status":
                self._send_json({"items": self.server.runtime.tailscale_status()})
                return

            if path == "/api/security/audit":
                audit = run_security_audit(installed_apps=self.server.runtime.list_apps())
                audit["auth_enabled"] = self.server.auth.enabled
                audit["bind_host"] = self.server.bind_host
                self._send_json(audit)
                return

            if path.startswith("/api/apps/") and path.endswith("/logs"):
                app_name = unquote(path[len("/api/apps/") : -len("/logs")]).strip("/")
                qs = parse_qs(parsed.query)
                try:
                    tail = int(qs.get("tail", ["80"])[0])
                except ValueError:
                    tail = 80
                logs = self.server.runtime.get_logs(app_name, tail=max(10, min(500, tail)))
                self._send_json({"name": app_name, "lines": logs})
                return

            if path.startswith("/api/apps/") and path.endswith("/html"):
                app_name = unquote(path[len("/api/apps/") : -len("/html")]).strip("/")
                content = self.server.runtime.get_site_html(app_name)
                self._send_json({"name": app_name, "html": content, "page": page_fields(content),
                                 "revision": revision(content)})
                return

            self._send_json({"error": "Not found"}, status=404)
        except KeyError as exc:
            self._send_json({"error": str(exc)}, status=404)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=500)

    def do_POST(self) -> None:
        if not self._check_csrf_origin():
            self._send_json({"error": "不正なオリジンからのリクエストを拒否しました。"}, status=403)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/backup/restore-data":
            if not self._require_auth():
                return
            try:
                runtime = self.server.runtime
                remaining = int(self.headers.get("Content-Length", "0"))
                if remaining <= 0 or remaining > shutil.disk_usage(runtime.data_dir).free:
                    raise ValueError("バックアップのサイズまたはディスクの空き容量を確認してください。")
                with tempfile.TemporaryFile(dir=runtime.data_dir) as package:
                    self.connection.settimeout(60)
                    while remaining:
                        block = self.rfile.read(min(1024 * 1024, remaining))
                        if not block:
                            raise ValueError("アップロードが途中で終了しました。")
                        package.write(block)
                        remaining -= len(block)
                    package.seek(0)
                    result = restore_backup(runtime, package)
                self._send_json({"ok": True, **result})
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except OSError as exc:
                self._send_json({"error": str(exc)}, status=500)
            return

        # Binary ZIP site upload endpoints (zero multipart overhead)
        if path == "/api/sites/deploy-zip" or (path.startswith("/api/apps/") and path.endswith("/upload-zip")):
            if not self._require_auth():
                return
            try:
                raw_len = self.headers.get("Content-Length", "0") or "0"
                length = int(raw_len)
                if length <= 0:
                    raise ValueError("ZIP ファイルが空です。")
                if length > MAX_ZIP_BYTES:
                    raise ValueError("ZIP ファイルサイズが上限 (25MB) を超えています。")
                zip_bytes = self.rfile.read(length)
                if path == "/api/sites/deploy-zip":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name", ["my-site"])[0] or "my-site").strip()
                    port_str = qs.get("port", [""])[0].strip()
                    port_val = int(port_str) if port_str else None
                    disp = (qs.get("display_name", [""])[0] or "").strip() or None
                    res = self.server.runtime.deploy_site_zip(name=name, zip_bytes=zip_bytes, port=port_val, display_name=disp)
                    self._send_json({"ok": True, **res}, status=201)
                else:
                    app_name = unquote(path[len("/api/apps/") : -len("/upload-zip")]).strip("/")
                    res = self.server.runtime.update_site_zip(app_name=app_name, zip_bytes=zip_bytes)
                    self._send_json({"ok": True, **res})
            except KeyError as exc:
                self._send_json({"error": str(exc)}, status=404)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)
            return

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json({"error": f"JSONエラー: {exc}"}, status=400)
            return

        if path == "/api/auth/login":
            client_ip = self.client_address[0] if self.client_address else "unknown"
            if self.server.auth.is_rate_limited(client_ip):
                self._send_json(
                    {"error": "ログイン失敗が多すぎます。1分後に再試行してください。"},
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                    extra_headers={"Retry-After": "60"},
                )
                return
            password = str(body.get("password", ""))
            if not self.server.auth.verify_password(password):
                if self.server.auth.setup_required:
                    self._send_json({"error": "Pi 本体で初回パスワードを設定してください。", "setup_required": True}, status=401)
                    return
                self.server.auth.record_failed_login(client_ip)
                self._send_json({"error": "パスワードが正しくありません。"}, status=401)
                return
            self.server.auth.clear_failed_logins(client_ip)
            token = self.server.auth.create_session()
            cookie = f"pideck_session={token}; HttpOnly; SameSite=Strict; Path=/"
            self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})
            return

        if path == "/api/auth/logout":
            self.server.auth.revoke_session(self._get_session_token())
            cookie = "pideck_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"
            self._send_json({"ok": True}, extra_headers={"Set-Cookie": cookie})
            return

        if not self._require_auth():
            return

        try:
            if path == "/api/auth/configure":
                enable = bool(body.get("enabled", False))
                if enable:
                    password = str(body.get("password", ""))
                    self.server.auth.set_password(password)
                    token = self.server.auth.create_session()
                    cookie = f"pideck_session={token}; HttpOnly; SameSite=Strict; Path=/"
                    self._send_json({"ok": True, "enabled": True}, extra_headers={"Set-Cookie": cookie})
                else:
                    self.server.auth.disable()
                    self._send_json({"ok": True, "enabled": False})
                return

            if path == "/api/backup/import":
                res = self.server.runtime.import_backup(body)
                self._send_json({"ok": True, **res})
                return

            if path == "/api/setup/retry":
                app_id = body.get("id")
                if not isinstance(app_id, str):
                    raise ValueError("初期アプリを指定してください。")
                runtime = self.server.runtime
                env = {"TS_HOSTNAME": socket.gethostname().split(".")[0]} if app_id == "tailscale" else None
                install_initial_app(runtime, app_id, env, retry=True)
                result = read_setup_results(runtime.data_dir)[app_id]
                if result["status"] == "failed":
                    self._send_json({"error": result["detail"]}, status=503)
                else:
                    self._send_json(result)
                return

            if path == "/api/sites/page":
                app = self.server.runtime.create_page(body, body.get("request_id"))
                self._send_json({"ok": True, "app": app}, status=201)
                return

            if path == "/api/apps/install":
                installed = self.server.runtime.install_app(
                    template_id=body.get("template_id"),
                    name=body.get("name"),
                    image=body.get("image"),
                    port=body.get("port"),
                    container_port=body.get("container_port"),
                    env=body.get("env"),
                    category=body.get("category", "custom"),
                    display_name=body.get("display_name"),
                    static_html=body.get("static_html"),
                    tailscale_exit_node=body.get("tailscale_exit_node"),
                    dns_port=body.get("dns_port"),
                )
                self._send_json({"ok": True, "app": installed}, status=201)
                return

            if path.startswith("/api/apps/") and path.endswith("/html"):
                app_name = unquote(path[len("/api/apps/") : -len("/html")]).strip("/")
                page_title = None
                if "page" in body:
                    if not isinstance(body.get("revision"), str):
                        raise ValueError("ページを開き直してから保存してください。")
                    source = render_page(body["page"])
                    page_title = body["page"]["title"]
                else:
                    source = str(body.get("html", ""))
                self.server.runtime.save_site_html(app_name, source, expected_revision=body.get("revision"),
                                                   page_title=page_title)
                self._send_json({"ok": True, "name": app_name})
                return

            if path.startswith("/api/apps/") and path.endswith("/reconfigure"):
                app_name = unquote(path[len("/api/apps/") : -len("/reconfigure")]).strip("/")
                updated = self.server.runtime.reconfigure_app(
                    app_name=app_name,
                    port=body.get("port"),
                    env=body.get("env"),
                    display_name=body.get("display_name"),
                    tailscale_exit_node=body.get("tailscale_exit_node"),
                    dns_port=body.get("dns_port"),
                )
                self._send_json({"ok": True, "app": updated})
                return

            if path.startswith("/api/apps/"):
                parts = [unquote(p) for p in path[len("/api/apps/") :].strip("/").split("/")]
                if len(parts) == 2:
                    app_name, action = parts
                    result = self.server.runtime.control_app(app_name, action)
                    self._send_json({"ok": True, "app": result})
                    return

            self._send_json({"error": "Not found"}, status=404)
        except KeyError as exc:
            self._send_json({"error": str(exc)}, status=404)
        except PageChanged as exc:
            self._send_json({"error": str(exc)}, status=409)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, status=400)
        except RuntimeError as exc:
            self._send_json({"error": str(exc)}, status=500)
        except Exception as exc:
            self._send_json({"error": str(exc)}, status=500)


def create_server(host: str, port: int, data_dir: Path) -> PiDeckServer:
    with ExitStack() as guard:
        guard.enter_context(registry_writer(data_dir))
        runtime = ContainerRuntime(data_dir=data_dir, reserved_ports=[port] if port > 0 else [])
        auth = AuthManager(config_path=data_dir / "auth.json")
        srv = PiDeckServer((host, port), PiDeckHandler, runtime=runtime, auth=auth, bind_host=host, bind_port=port)
        srv.registry_guard = guard.pop_all()
    # Record actual ephemeral port if port=0 was passed
    actual_port = srv.server_address[1]
    srv.bind_port = actual_port
    srv.runtime.reserved_ports.add(actual_port)
    return srv


def main(default_host: str = "0.0.0.0") -> None:
    parser = argparse.ArgumentParser(description="PiDeck Raspberry Pi Server Manager")
    parser.add_argument("--host", default=default_host, help="Bind address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=8090, help="HTTP port (default: 8090)")
    parser.add_argument("--data-dir", default=str(Path.home() / ".pideck"), help="Data directory")
    parser.add_argument("--managed", action="store_true", help="Check the installation at service startup")
    parser.add_argument("--init-password", action="store_true", help="Set the first management password locally and exit")
    args = parser.parse_args()

    if args.init_password:
        auth = AuthManager(Path(args.data_dir) / "auth.json")
        if auth.enabled:
            print("PiDeck のパスワードは設定済みです。")
            return
        password = getpass.getpass("初回パスワード（4文字以上）: ")
        if password != getpass.getpass("確認のため、もう一度入力してください: "):
            parser.error("パスワードが一致しません。")
        try:
            auth.set_password(password)
        except ValueError as exc:
            parser.error(str(exc))
        print("パスワードを設定しました。管理画面からログインできます。")
        return

    if args.managed and not verify_files():
        raise SystemExit(1)
    try:
        srv = create_server(args.host, args.port, Path(args.data_dir))
    except RegistryInUse as exc:
        parser.exit(1, f"{exc}\n")
    if srv.runtime.engine == "unavailable":
        print(f"[PiDeck] Docker / Podman を確認してください。導入手順 {PROJECT_URL}", flush=True)
    mode = srv.runtime.engine.upper()
    print("==========================================")
    print(f"  PiDeck Server Manager v1.8.1  [{mode}]")
    print(f"  URL: http://127.0.0.1:{srv.bind_port}")
    print(f"  Data: {Path(args.data_dir).resolve()}")
    print("==========================================")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down PiDeck...")
        srv.server_close()


if __name__ == "__main__":
    main()
