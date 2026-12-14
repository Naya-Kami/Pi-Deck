#!/usr/bin/env python3
"""
PiDeck — Apple-inspired Raspberry Pi Home Server Manager (v1.2).
Pure Python 3 standard library HTTP server & REST API (zero pip dependencies).
"""

import argparse
import base64
import getpass
import hashlib
import json
import os
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
from contextlib import ExitStack
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import parse_qs, unquote, urlparse

from dynamic_samples import CleanupPending, SampleManager, SampleError, SessionExpired
from auth import AuthConfigError, AuthManager, LoginRateLimited
from backup import restore_backup, write_backup
from dashboard_tls import dashboard_tls
from catalog import get_app_template, get_catalog
from metrics import collect_system_metrics
from preinstall import install_initial_app, read_setup_results
from readiness import DEFAULT_APPS, PROJECT_URL, report as readiness_report, verify_files
from registry_lock import registry_writer
from runtime import ContainerRuntime
from site_page import PageChanged, page_fields, render_page, revision
from verify_integrity import run_security_audit

BASE_DIR = Path(__file__).resolve().parent
STATIC_INDEX = BASE_DIR / "static" / "index.html"
SAMPLE_INDEX = BASE_DIR / "static" / "samples.html"
MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MB
MAX_ZIP_BYTES = 25 * 1024 * 1024  # 25 MB
_CSP_CACHE: Optional[tuple[Path, int, int, str]] = None
_CSP_LOCK = threading.Lock()


def _build_csp(html_bytes: bytes) -> str:
    text = html_bytes.decode("utf-8", errors="replace")
    start = text.find("<script>")
    end = text.rfind("</script>")
    if start != -1 and end > start:
        script_body = text[start + len("<script>") : end]
        digest = base64.b64encode(hashlib.sha256(script_body.encode("utf-8")).digest()).decode("ascii")
        script_src = f"'self' 'sha256-{digest}'"
    else:
        script_src = "'self'"
    return (
        f"default-src 'self'; script-src {script_src}; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self'; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'self'; form-action 'self'"
    )


def _cached_index_csp(path: Path, body: bytes) -> str:
    global _CSP_CACHE
    try:
        st = path.stat()
        sig = (path, st.st_mtime_ns, st.st_size)
    except OSError:
        return _build_csp(body)
    with _CSP_LOCK:
        if _CSP_CACHE is not None and _CSP_CACHE[:3] == sig:
            return _CSP_CACHE[3]
    csp = _build_csp(body)
    with _CSP_LOCK:
        _CSP_CACHE = (*sig, csp)
    return csp


def _parse_app_subpath(path: str, suffix: str) -> Optional[str]:
    prefix = "/api/apps/"
    if not path.startswith(prefix):
        return None
    parts = path[len(prefix) :].strip("/").split("/")
    if len(parts) != 2 or parts[1] != suffix:
        return None
    app_name = unquote(parts[0]).strip("/")
    return app_name or None


class PiDeckServer(ThreadingHTTPServer):
    allow_reuse_address = True
    request_queue_size = 32
    daemon_threads = False
    registry_guard = None
    samples = None
    app_zip = None
    terminate_requested = False

    def service_actions(self):
        super().service_actions()
        # Exit at a poll boundary, not halfway through a signal-interrupted operation.
        if self.terminate_requested:
            raise KeyboardInterrupt

    def server_close(self):
        try:
            super().server_close()
        finally:
            try:
                if self.app_zip is not None:
                    self.app_zip.close()
                if self.samples is not None:
                    self.samples.close()
            finally:
                if self.registry_guard is not None:
                    self.registry_guard.close()

    def __init__(self, server_address, handler_cls, runtime: Optional[ContainerRuntime], auth: AuthManager, bind_host: str, bind_port: int):
        super().__init__(server_address, handler_cls)
        self.runtime = runtime
        # The trial never constructs the app registry, even before login.
        self.trial = runtime is None
        self.index = SAMPLE_INDEX if self.trial else STATIC_INDEX
        self.auth = auth
        self.is_loopback = ip_address(self.server_address[0]).is_loopback
        self.tls = None
        self.auth.password_required = not self.is_loopback
        self.bind_host = bind_host
        self.bind_port = bind_port
        self._conn_sem = threading.BoundedSemaphore(32)

    def finish_request(self, request, client_address):
        if self.tls is None:
            return super().finish_request(request, client_address)
        request.settimeout(15)
        # Do the handshake in the bounded worker, never in the accept loop.
        try:
            secured = self.tls.wrap_socket(request, server_side=True)
        except (ssl.SSLError, TimeoutError, ConnectionError):
            return
        with secured:
            super().finish_request(secured, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()

    def process_request(self, request, client_address) -> None:
        if not self._conn_sem.acquire(timeout=2.0):
            self.close_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._conn_sem.release()
            raise


class PiDeckHandler(BaseHTTPRequestHandler):
    server: PiDeckServer

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except AuthConfigError:
            self.close_connection = True
            self._send_json({"error": "認証設定を読み込めません。Pi 本体で auth.json を確認してください。"}, status=503)

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(15)

    def log_message(self, format: str, *args: Any) -> None:
        sys.stdout.write(f"[PiDeck] {self.address_string()} - {format % args}\n")
        sys.stdout.flush()

    def _get_session_token(self) -> Optional[str]:
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        return token if scheme.lower() == "bearer" and token else None

    def _is_authenticated(self) -> bool:
        return self.server.auth.validate_session(self._get_session_token())

    def _check_host_header(self) -> bool:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return self.request_version != "HTTP/1.1"
        if any(ch.isspace() or ch in "/\\@?" for ch in host) or any(ord(ch) < 32 for ch in host):
            return False
        if host.startswith("["):
            end = host.find("]")
            if end == -1:
                return False
            host_only = host[1:end]
            rest = host[end + 1 :]
            if rest and (not rest.startswith(":") or not rest[1:].isdigit()):
                return False
        else:
            if ":" in host:
                host_only, port_part = host.rsplit(":", 1)
                if not port_part.isdigit():
                    return False
            else:
                host_only = host
        if self.server.is_loopback:
            return host_only.lower() in ("127.0.0.1", "localhost", "::1")
        return bool(host_only)

    def _check_cross_site_fetch(self) -> bool:
        sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_site and sec_site not in ("same-origin", "none"):
            return False
        return True

    def _check_csrf_origin(self) -> bool:
        if not self._check_cross_site_fetch():
            return False
        origin = self.headers.get("Origin")
        host = (self.headers.get("Host") or "").strip()
        if origin is not None:
            parsed_origin = urlparse(origin)
            return bool(host) and parsed_origin.scheme in ("http", "https") and parsed_origin.netloc == host
        referer = self.headers.get("Referer")
        if referer is not None:
            parsed_ref = urlparse(referer)
            return bool(host) and parsed_ref.scheme in ("http", "https") and parsed_ref.netloc == host
        if self.headers.get("Sec-Fetch-Mode") is not None:
            return False
        return True

    def _send_json(self, payload: Any, status: int = 200, extra_headers: Optional[Dict[str, str]] = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self._write_body(body)

    def _send_html(self, path: Path) -> None:
        if not path.exists():
            self._send_json({"error": "UI file not found"}, status=404)
            return
        body = path.read_bytes()
        csp = _cached_index_csp(path, body)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", csp)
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

    def _require_auth(self, form_token: Optional[str] = None) -> bool:
        if self.server.auth.validate_session(form_token or self._get_session_token()):
            return True
        self._send_json({
            "error": "認証が必要です。",
            "auth_required": True,
            "setup_required": self.server.auth.setup_required,
        }, status=HTTPStatus.UNAUTHORIZED)
        return False

    def _serve_data_backup(self) -> None:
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
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            try:
                shutil.copyfileobj(package, self.wfile)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True

    def do_HEAD(self) -> None:
        if not self._check_host_header():
            self.send_response(403)
            self.end_headers()
            return
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html", "/api/health"):
            if parsed.path != "/api/health" and not self.server.index.exists():
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if parsed.path != "/api/health" else "application/json; charset=utf-8")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer" if parsed.path == "/api/health" else "same-origin")
            if parsed.path != "/api/health":
                self.send_header("Content-Security-Policy", _cached_index_csp(self.server.index, self.server.index.read_bytes()))
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        if not self._check_host_header():
            self._send_json({"error": "不正な Host ヘッダです。"}, status=403)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._send_html(self.server.index)
            return

        if not self._check_cross_site_fetch():
            self._send_json({"error": "クロスサイトリクエストを拒否しました。"}, status=403)
            return

        if self.server.trial:
            if path == "/api/app-zip":
                return self._app_zip(path)
            if path == "/api/health":
                return self._send_json({"ok": True, "mode": "zip-preview" if self.server.app_zip else "dynamic-samples"})
            # The trial page needs no metrics, catalog, backup or ordinary app API.
            if path != "/api/auth/status":
                return self._send_json({"error": "Not found"}, status=404)

        if path == "/api/health":
            self._send_json(
                {
                    "ok": True,
                    "version": "1.8.1",
                    "engine": self.server.runtime._refresh_engine(),
                    "demo_mode": False,
                }
            )
            return

        if path == "/api/auth/status":
            self._send_json(
                {
                    "enabled": self.server.auth.enabled,
                    "authenticated": self._is_authenticated(),
                    **({"zip_preview": True} if self.server.app_zip is not None else {}),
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
                self._send_json({"error": "Method not allowed"}, status=405)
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

            if (app_name := _parse_app_subpath(path, "logs")) is not None:
                qs = parse_qs(parsed.query)
                try:
                    tail = int(qs.get("tail", ["80"])[0])
                except ValueError:
                    tail = 80
                logs = self.server.runtime.get_logs(app_name, tail=max(10, min(500, tail)))
                self._send_json({"name": app_name, "lines": logs})
                return

            if (app_name := _parse_app_subpath(path, "html")) is not None:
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

    def _trial_origin(self):
        srv = self.server
        host = self.headers.get("Host", "").lower()
        default_port = 443 if srv.tls else 80
        suffix = "" if srv.server_port == default_port else f":{srv.server_port}"
        origin = ("https://" if srv.tls else "http://") + host
        return (srv.is_loopback and ip_address(self.client_address[0]).is_loopback
                and host in ("localhost" + suffix, "127.0.0.1" + suffix)
                and self.headers.get_all("Origin") == [origin]
                and len(self.headers.get_all("Host", [])) == 1
                and len(self.headers.get_all("Authorization", [])) <= 1)

    def _app_zip(self, path):
        server = self.server
        if not server.trial or server.app_zip is None:
            return self._send_json({"error": "ZIP プレビューは無効です。"}, status=404)
        if len(self.headers.get_all("Authorization", [])) != 1 or not self._is_authenticated():
            return self._send_json({"error": "ログインが必要です。"}, status=401)
        from app_zip import InvalidArchive, MAX_ZIP, content_length
        token = self._get_session_token()

        def authorized():
            return server.auth.enabled and server.auth.validate_session(token)

        def failure(status, message, detected=()):
            self._send_json({"ok": False, "ready": False, "running": False,
                             "runtime": None, "detected_languages": list(detected),
                             "preview_url": None, "message": message, "error": message}, status=status)

        try:
            if self.command == "GET":
                result = server.app_zip.request("status", authorized)
            elif path == "/api/app-zip/upload":
                length = content_length(self.headers, "application/zip", MAX_ZIP)
                self.connection.settimeout(30)
                result = server.app_zip.request("upload", authorized, self.rfile, length)
            else:
                content_length(self.headers, "application/json", 256)
                data = self._read_json_body()
                if set(data) != {"action"} or data["action"] not in ("start", "stop"):
                    raise ValueError
                result = server.app_zip.request(data["action"], authorized)
        except InvalidArchive as exc:
            return failure(400, str(exc), exc.detected)
        except (ValueError, RecursionError):
            return failure(400, "操作や形式を確認してください。ZIP は 25 MiB 以内です。")
        except SessionExpired:
            return failure(401, "試作画面にもう一度ログインしてください。")
        except SampleError as exc:
            return failure(503, str(exc))
        except (OSError, subprocess.SubprocessError):
            return failure(503, "ZIP の読み込み、空き容量、Docker の状態を確認してください。")
        self._send_json(result)

    def _dynamic_sample(self):
        srv = self.server
        if not srv.trial or srv.samples is None:
            return self._send_json({"error": "動作確認は無効です。"}, status=404)

        def authorized():
            return srv.auth.enabled and self._is_authenticated()

        if not authorized():
            return self._send_json({"error": "管理者ログインが必要です。"}, status=401)
        try:
            if (self.headers.get_content_type() != "application/json"
                    or len(self.headers.get_all("Content-Type", [])) != 1
                    or len(self.headers.get_all("Content-Length", [])) != 1
                    or self.headers.get("Transfer-Encoding") is not None
                    or not 0 < int(self.headers.get("Content-Length", "0")) <= 256):
                raise ValueError
            result = srv.samples.request(self._read_json_body(), authorized)
        except ValueError:
            return self._send_json({"error": "言語と操作を確認してください。"}, status=400)
        except SessionExpired:
            return self._send_json({"error": "もう一度ログインしてください。"}, status=401)
        except PermissionError:
            return self._send_json({"error": "保存先の権限を確認してください。"}, status=403)
        except SampleError as exc:
            return self._send_json({"error": str(exc)}, status=503)
        except (OSError, subprocess.SubprocessError):
            return self._send_json({"error": "Docker とデータ保存先を確認してください。"}, status=503)
        self._send_json({"ok": True, **result})

    def do_POST(self) -> None:
        if not self._check_host_header():
            self._send_json({"error": "不正な Host ヘッダです。"}, status=403)
            return
        if not self._check_csrf_origin():
            self._send_json({"error": "不正なオリジンからのリクエストを拒否しました。"}, status=403)
            return

        parsed = urlparse(self.path)
        path = parsed.path

        if self.server.trial:
            trial_paths = ("/api/app-zip", "/api/app-zip/upload") if self.server.app_zip else ("/api/dynamic-samples",)
            if path not in ("/api/auth/login", "/api/auth/logout", *trial_paths):
                return self._send_json({"error": "Not found"}, status=404)
            if not self._trial_origin():
                return self._send_json({"error": "本体の管理画面から操作してください。"}, status=403)
            if path in ("/api/app-zip", "/api/app-zip/upload"):
                return self._app_zip(path)
            if path == "/api/auth/logout" and not self._require_auth():
                return

        if path == "/api/dynamic-samples":
            return self._dynamic_sample()

        if path == "/api/backup/data":
            try:
                cl = int(self.headers.get("Content-Length", "0") or "0")
                if cl < 0 or cl > 4096:
                    raise ValueError("リクエストサイズが大きすぎます。")
                raw = self.rfile.read(cl)
                token = None
                if self.headers.get_content_type() == "application/x-www-form-urlencoded":
                    token = parse_qs(raw.decode("ascii")).get("session", [None])[0]
                if not self._require_auth(token):
                    return
                self._serve_data_backup()
            except ValueError as exc:
                self._send_json({"error": str(exc)}, status=400)
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)
            return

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
            except Exception as exc:
                self._send_json({"error": str(exc)}, status=500)
            return

        # Binary ZIP site upload endpoints (zero multipart overhead)
        upload_app = _parse_app_subpath(path, "upload-zip")
        if path == "/api/sites/deploy-zip" or upload_app is not None:
            if not self._require_auth():
                return
            try:
                raw_len = self.headers.get("Content-Length", "0") or "0"
                length = int(raw_len)
                if length <= 0:
                    raise ValueError("ZIP ファイルが空です。")
                if length > MAX_ZIP_BYTES:
                    raise ValueError("ZIP ファイルサイズが上限 (25MB) を超えています。")
                self.connection.settimeout(60)
                zip_bytes = self.rfile.read(length)
                if len(zip_bytes) != length:
                    raise ValueError("ZIP のアップロードが途中で終了しました。")
                if path == "/api/sites/deploy-zip":
                    qs = parse_qs(parsed.query)
                    name = (qs.get("name", ["my-site"])[0] or "my-site").strip()
                    port_str = qs.get("port", [""])[0].strip()
                    port_val = int(port_str) if port_str else None
                    disp = (qs.get("display_name", [""])[0] or "").strip() or None
                    res = self.server.runtime.deploy_site_zip(name=name, zip_bytes=zip_bytes, port=port_val, display_name=disp)
                    self._send_json({"ok": True, **res}, status=201)
                else:
                    res = self.server.runtime.update_site_zip(app_name=upload_app, zip_bytes=zip_bytes)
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
            raw_password = body.get("password", "")
            if not isinstance(raw_password, str):
                self._send_json({"error": "パスワードを文字列で指定してください。"}, status=400)
                return
            try:
                token = self.server.auth.login(raw_password, client_ip)
            except LoginRateLimited:
                self._send_json(
                    {"error": "ログイン失敗が多すぎます。1分後に再試行してください。"},
                    status=HTTPStatus.TOO_MANY_REQUESTS,
                    extra_headers={"Retry-After": "60"},
                )
                return
            if token is None:
                if self.server.auth.setup_required:
                    self._send_json({"error": "Pi 本体で初回パスワードを設定してください。", "setup_required": True}, status=401)
                    return
                self._send_json({"error": "パスワードが正しくありません。"}, status=401)
                return
            self._send_json({"ok": True, "token": token})
            return

        if path == "/api/auth/logout":
            self.server.auth.revoke_session(self._get_session_token())
            self._send_json({"ok": True})
            return

        if not self._require_auth():
            return

        try:
            if path == "/api/auth/configure":
                enable = body.get("enabled")
                if not isinstance(enable, bool):
                    raise ValueError("enabled に true または false を指定してください。")
                try:
                    token = self.server.auth.configure(enable, body.get("current_password", ""), body.get("password", ""),
                                                       self.client_address[0])
                except LoginRateLimited:
                    self._send_json({"error": "1分後に再試行してください。"}, status=429,
                                    extra_headers={"Retry-After": "60"})
                    return
                result = {"ok": True, "enabled": enable}
                if token:
                    result["token"] = token
                self._send_json(result)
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

            if (app_name := _parse_app_subpath(path, "html")) is not None:
                page_title = None
                if "page" in body:
                    if not isinstance(body.get("revision"), str):
                        raise ValueError("ページを開き直してから保存してください。")
                    source = render_page(body["page"])
                    page_title = body["page"]["title"]
                else:
                    raw_html = body.get("html", "")
                    if not isinstance(raw_html, str):
                        raise ValueError("HTMLは文字列で指定してください。")
                    source = raw_html
                self.server.runtime.save_site_html(app_name, source, expected_revision=body.get("revision"),
                                                   page_title=page_title)
                self._send_json({"ok": True, "name": app_name})
                return

            if (app_name := _parse_app_subpath(path, "reconfigure")) is not None:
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


def _trial_location(path: Path) -> bool:
    """Protect both legacy default trials and marked custom trial directories."""
    target = path.resolve()
    dedicated = Path.home().resolve() / ".pideck-samples"
    return target.is_relative_to(dedicated) or any(
        (base / ".pideck-trial").exists() for base in (target, *target.parents))


def _trial_directory(path: Path, *, initialize=False) -> Path:
    """Never open a normal installation's registry or authentication in trial mode."""
    default = Path.home() / ".pideck-samples"
    target = path.resolve()
    normal = [Path.home() / ".pideck"]
    if os.getenv("PIDECK_DATA_DIR"):
        normal.append(Path(os.environ["PIDECK_DATA_DIR"]))
    error = "通常版とは別の試作専用フォルダーを指定してください。"
    if path.is_symlink():
        raise RuntimeError(error)
    for ordinary in normal:
        root = ordinary.resolve()
        if target.is_relative_to(root) or root.is_relative_to(target):
            raise RuntimeError(error)
    # Reject existing registries and nested paths even for custom installations.
    for base in (target, *target.parents):
        if os.path.lexists(base / "state.json"):
            raise RuntimeError(error)
        if base != target and (base / "apps").is_dir() and (base / ".registry.lock").exists():
            raise RuntimeError(error)
    apps = target / "apps"
    legacy = target == default.resolve() and not default.is_symlink()
    if os.path.lexists(apps):
        # Previous trials made an empty apps directory in the dedicated default.
        if not legacy or apps.is_symlink() or not apps.is_dir() or any(apps.iterdir()):
            raise RuntimeError(error)
    marker = target / ".pideck-trial"
    for name in (".registry.lock", ".pideck-trial", "auth.json", "auth.initialized"):
        entry = target / name
        if os.path.lexists(entry) and (entry.is_symlink() or not entry.is_file()
                                      or entry.stat().st_nlink != 1):
            raise RuntimeError(error)
    if not marker.exists() and target.is_dir():
        # Claim empty custom folders only. Accept the known legacy trial
        # layout at its original location, never an ambiguous data folder.
        allowed = {".registry.lock"}
        if legacy:
            allowed.update({"apps", "auth.json", "auth.initialized",
                            "sample-python.count", "sample-node.count", "sample-php.count"})
        if any(entry.name not in allowed for entry in target.iterdir()):
            raise RuntimeError(error)
    if (target / "auth.initialized").exists() and not (target / "auth.json").exists():
        raise RuntimeError("試作用の auth.json が見つかりません。元の認証設定を確認してください。")
    if initialize:
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not marker.exists():
            marker.touch(mode=0o600, exist_ok=False)
    return target


def create_server(host: str, port: int, data_dir: Path, *, dynamic_samples=False, zip_preview=False) -> PiDeckServer:
    if zip_preview and not dynamic_samples:
        raise RuntimeError("--zip-preview には --dynamic-samples が必要です。")
    if dynamic_samples and (host != "127.0.0.1" or not sys.platform.startswith("linux")):
        raise RuntimeError("動作確認は Linux の --host 127.0.0.1 専用です。")
    if dynamic_samples:
        data_dir = _trial_directory(data_dir)
    elif _trial_location(data_dir):
        raise RuntimeError("試作専用のデータです。--dynamic-samples を指定してください。")
    with ExitStack() as guard:
        guard.enter_context(registry_writer(data_dir))
        runtime = None if dynamic_samples else ContainerRuntime(
            data_dir=data_dir, reserved_ports=[port] if port > 0 else [])
        auth = AuthManager(config_path=data_dir / "auth.json")
        if dynamic_samples and not auth.enabled:
            raise RuntimeError("先に --dynamic-samples --init-password で試作用パスワードを設定してください。")
        srv = PiDeckServer((host, port), PiDeckHandler, runtime=runtime, auth=auth, bind_host=host, bind_port=port)
        try:
            if runtime is not None:
                runtime.protect_existing_sites()
            srv.tls = dashboard_tls(data_dir, srv.server_address[0])
            srv.auth.password_required = dynamic_samples or srv.tls is not None or not srv.is_loopback
            if zip_preview:
                from app_zip import AppZipManager
                srv.app_zip = AppZipManager()
            elif dynamic_samples:
                srv.samples = SampleManager(data_dir)
        except BaseException:
            srv.server_close()
            raise
        srv.registry_guard = guard.pop_all()
    # Record actual ephemeral port if port=0 was passed
    actual_port = srv.server_address[1]
    srv.bind_port = actual_port
    if srv.runtime is not None:
        srv.runtime.reserved_ports.add(actual_port)
    return srv


def main(default_host: str = "0.0.0.0") -> None:
    parser = argparse.ArgumentParser(description="PiDeck Raspberry Pi Server Manager")
    parser.add_argument("--host", help=f"Bind address (default: {default_host}, trial: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="HTTP port (default: 8090, trial: 8091)")
    parser.add_argument("--data-dir", type=Path, help="Data directory (trial defaults to ~/.pideck-samples)")
    parser.add_argument("--managed", action="store_true", help="Check the installation at service startup")
    parser.add_argument("--init-password", action="store_true", help="Set the first management password locally and exit")
    parser.add_argument("--dynamic-samples", action="store_true", help="Enable local fixed-language samples only")
    parser.add_argument("--zip-preview", action="store_true", help="Preview your own trusted ZIP on a separate local port")
    args = parser.parse_args()
    if args.zip_preview and not args.dynamic_samples:
        parser.error("--zip-preview には --dynamic-samples が必要です。")
    if args.host is None:
        args.host = "127.0.0.1" if args.dynamic_samples else default_host
    if args.port is None:
        args.port = 8091 if args.dynamic_samples else 8090
    if args.data_dir is None:
        args.data_dir = Path.home() / (".pideck-samples" if args.dynamic_samples else ".pideck")
    if args.dynamic_samples:
        if args.managed or args.host != "127.0.0.1" or not sys.platform.startswith("linux"):
            parser.error("動作確認は Linux の本体専用です。--host 127.0.0.1 を使い、--managed を外してください。")
        if args.init_password:
            try:
                args.data_dir = _trial_directory(args.data_dir, initialize=True)
            except (OSError, RuntimeError) as exc:
                parser.exit(1, f"{exc}\n")
    elif args.init_password and _trial_location(args.data_dir):
        parser.error("試作専用のデータです。--dynamic-samples を指定してください。")

    if args.init_password:
        try:
            auth = AuthManager(Path(args.data_dir) / "auth.json", local_initialization=True)
        except AuthConfigError as exc:
            parser.exit(1, f"{exc}\n")
        if auth.enabled:
            print("PiDeck のパスワードは設定済みです。")
            return
        password = getpass.getpass("初回パスワード（15文字以上）: ")
        if password != getpass.getpass("確認のため、もう一度入力してください: "):
            parser.error("パスワードが一致しません。")
        try:
            auth.set_password(password)
        except ValueError as exc:
            parser.error(str(exc))
        print("パスワードを設定しました。管理画面からログインできます。")
        return

    if not (1 <= args.port <= 65535):
        parser.error("ポート番号は 1〜65535 の範囲で指定してください。")
    if args.managed and not verify_files():
        raise SystemExit(1)
    try:
        options = {"zip_preview": True} if args.zip_preview else {}
        srv = create_server(args.host, args.port, Path(args.data_dir), dynamic_samples=args.dynamic_samples, **options)
    except (RuntimeError, OSError) as exc:
        if isinstance(exc, OSError) and not args.dynamic_samples:
            # The standard ZIP launcher provides its own address-in-use guidance.
            raise
        parser.exit(1, f"{exc}\n")
    if srv.runtime is not None and srv.runtime.engine == "unavailable":
        print(f"[PiDeck] Docker / Podman を確認してください。導入手順 {PROJECT_URL}", flush=True)
    mode = "LOCAL SAMPLES" if args.dynamic_samples else srv.runtime.engine.upper()
    if args.zip_preview:
        mode = "LOCAL ZIP PREVIEW"
    print("==========================================")
    print(f"  PiDeck Server Manager v1.8.1  [{mode}]")
    scheme = "https" if srv.tls else "http"
    print(f"  URL: {scheme}://127.0.0.1:{srv.bind_port}")
    print(f"  Data: {Path(args.data_dir).resolve()}")
    print("==========================================")
    def on_terminate(_signum, _frame):
        srv.terminate_requested = True

    manage_signal = args.dynamic_samples and threading.current_thread() is threading.main_thread()
    previous = signal.signal(signal.SIGTERM, on_terminate) if manage_signal else None
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down PiDeck...")
    finally:
        try:
            srv.server_close()
        except CleanupPending:
            parser.exit(1, "試作サーバーを終了しましたが、停止を確認できません。再起動前に Docker の状態を確認してください。\n")
        finally:
            if manage_signal:
                signal.signal(signal.SIGTERM, previous)


if __name__ == "__main__":
    main()
