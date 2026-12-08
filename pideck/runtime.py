#!/usr/bin/env python3
"""
PiDeck Container Runtime Engine (v1.2).
- Auto-detects Podman (Fedora 45 ARM64 + SELinux :Z) and Docker (Raspberry Pi OS / Ubuntu)
- Thread-safe with atomic state.json persistence
- Full port validation across primary port, extra_ports, AND reserved dashboard port
- Live reconfiguration (port/env editing without deleting data)
- Static site index.html reader & editor
- Backup export & validated backup import/restore
- Strict shell=False subprocess execution with validated arguments
"""

import errno
import json
import logging
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import tempfile
import threading
import io
import time
import uuid
import zipfile
import zlib
from html import escape
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set
from urllib.parse import urlsplit

from public_files import contains_private_key, private_name, quarantine_old_files
from catalog import get_app_template, is_trusted_image
from readiness import load_bundled_image
from site_page import PageChanged, legacy_starter, page_fields, render_page, revision

SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,47}$")
SAFE_IMAGE_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:/@-]{1,159}$")
SAFE_ENV_KEY_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]{0,127}$")
SAFE_ACCENT_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
EXIT_NODE_FLAGS = ("--advertise-exit-node", "-advertise-exit-node")


MASKED_ENV = "••••••••"
# Only known template settings with a constrained value may leave the runtime.
_PUBLIC_ENV = {
    "tailscale": {
        "TS_HOSTNAME": r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?",
        "TS_STATE_DIR": r"/var/lib/tailscale",
        "TS_AUTH_ONCE": r"(?i:true|false|0|1|t|f)",
        "TS_USERSPACE": r"(?i:true|false|0|1|t|f)",
        "TS_EXTRA_ARGS": r"--(?:accept-dns|advertise-exit-node)=(?:true|false)(?: --(?:accept-dns|advertise-exit-node)=(?:true|false))*",
    },
    "wg-easy": {
        "WG_HOST": r"[a-zA-Z0-9.-]{1,253}",
        "INIT_ENABLED": r"true|false",
    },
}


def _public_env(template_id, env):
    rules = _PUBLIC_ENV.get(template_id, {})
    return {
        key: value if not value or (key in rules and re.fullmatch(rules[key], value)) else MASKED_ENV
        for key, value in env.items()
    }


def _append_log(rec: Dict[str, Any], message: str, limit: int = 50) -> None:
    logs = rec.setdefault("logs", [])
    logs.append(message)
    if len(logs) > limit:
        del logs[:-limit]


def _set_exit_node_option(env: Dict[str, str], template_id: Optional[str], enabled: Optional[bool]) -> None:
    if enabled is None:
        return
    if template_id != "tailscale" or not isinstance(enabled, bool):
        raise ValueError("Exit Node は Tailscale の設定でオンまたはオフを指定してください。")
    # containerboot reads TS_EXTRA_ARGS as a whitespace-delimited list.
    args = [arg for arg in env.get("TS_EXTRA_ARGS", "").split() if arg.partition("=")[0] not in EXIT_NODE_FLAGS]
    args.append(f"--advertise-exit-node={str(enabled).lower()}")
    env["TS_EXTRA_ARGS"] = " ".join(args)
    # containerboot only forwards TS_EXTRA_ARGS to "tailscale up".
    env["TS_AUTH_ONCE"] = "false"


def _advertises_exit_node(env: Dict[str, str]) -> bool:
    for arg in reversed(env.get("TS_EXTRA_ARGS", "").split()):
        flag, separator, value = arg.partition("=")
        if flag in EXIT_NODE_FLAGS:
            return not separator or value.lower() in ("true", "t", "1")
    return False


def sanitize_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "-", name.strip().lower()).strip("-._")
    if not cleaned:
        raise ValueError("有効なアプリ名を入力してください（英数字・ハイフン）。")
    if not SAFE_NAME_RE.match(cleaned):
        raise ValueError("アプリ名は48文字以内の英数字・ハイフン・アンダースコアにしてください。")
    return cleaned


def validate_image(image: str) -> str:
    img = image.strip()
    if not SAFE_IMAGE_RE.match(img) or ".." in img:
        raise ValueError("コンテナイメージ名が不正です。")
    return img


def validate_env_map(env: Any) -> Dict[str, str]:
    if not isinstance(env, dict):
        raise ValueError("環境変数はオブジェクト形式で指定してください。")
    cleaned: Dict[str, str] = {}
    for k, v in env.items():
        if not isinstance(k, str):
            raise ValueError("環境変数名は文字列で指定してください。")
        sk = k.strip()
        if not SAFE_ENV_KEY_RE.match(sk):
            raise ValueError(f"環境変数名が不正です: {k}")
        sv = str(v)
        if "\x00" in sv or "\n" in sv or "\r" in sv:
            raise ValueError(f"環境変数 {sk} の値に改行や NUL 文字を含めることはできません。")
        if len(sv) > 16384:
            raise ValueError(f"環境変数 {sk} の値が長すぎます。")
        cleaned[sk] = sv
    return cleaned


def _validate_volume_spec(app_dir: Path, v: Any) -> tuple[Path, str]:
    if not isinstance(v, dict):
        raise ValueError("ボリューム設定が不正です。")
    host_sub = str(v.get("host", "")).strip()
    container_sub = str(v.get("container", "")).strip()
    rel = Path(host_sub)
    if not host_sub or rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"ボリュームのホスト側パスが不正です: {host_sub}")
    if not container_sub.startswith("/") or ":" in container_sub or "\x00" in container_sub:
        raise ValueError(f"ボリュームのコンテナ側パスが不正です: {container_sub}")
    raw_host = app_dir / rel
    if raw_host.is_symlink():
        raise ValueError(f"ボリュームパスにシンボリックリンクは使用できません: {host_sub}")
    resolved_root = app_dir.resolve()
    host_path = raw_host.resolve()
    if host_path == resolved_root or not host_path.is_relative_to(resolved_root):
        raise ValueError(f"ボリュームのホスト側パスがアプリ領域外です: {host_sub}")
    return host_path, container_sub


def validate_port(port: Any) -> int:
    if isinstance(port, (bool, float)):
        raise ValueError("ポート番号は数値で指定してください。")
    try:
        p = int(port)
    except (TypeError, ValueError):
        raise ValueError("ポート番号は数値で指定してください。")
    if p < 0 or p > 65535:
        raise ValueError("ポート番号は 0〜65535 の範囲で指定してください。")
    return p


def _with_dns_port(template_id: Optional[str], extra_ports: List[Dict[str, Any]],
                   dns_port: Optional[int]) -> List[Dict[str, Any]]:
    if dns_port is None:
        return extra_ports
    if template_id != "adguard-home":
        raise ValueError("DNS ポートは AdGuard Home の設定です。")
    port = validate_port(dns_port)
    if not port:
        raise ValueError("DNS ポートは 1〜65535 の範囲で指定してください。")
    return [dict(binding, host=port) if binding["container"] == 53 else binding for binding in extra_ports]


def _site_index(web_dir: Path) -> Path:
    html = web_dir / "index.html"
    htm = web_dir / "index.htm"
    return htm if not html.is_file() and htm.is_file() else html


def _zip_public_root(staging: Path) -> Path:
    root = staging
    while True:
        entries = list(root.iterdir())
        if len(entries) != 1 or not entries[0].is_dir():
            break
        root = entries[0]

    # A project archive can include both the development HTML and a built site.
    manifest = root / "package.json"
    if manifest.is_file() or not _site_index(root).is_file():
        outputs = [root / name for name in ("dist", "build", "out") if _site_index(root / name).is_file()]
        if len(outputs) == 1:
            return outputs[0]
        if len(outputs) > 1:
            raise ValueError("公開候補が複数あります。表示するサイトのフォルダーだけを ZIP にしてください。")
        if manifest.is_file():
            try:
                project = json.loads(manifest.read_bytes())
            except (ValueError, RecursionError):
                project = None
            scripts = project.get("scripts") if isinstance(project, dict) else None
            if isinstance(scripts, dict) and scripts.get("build"):
                raise ValueError("ビルド済みのページが見つかりません。ビルドして、生成された公開フォルダーを ZIP にしてください。")

    if _site_index(root).is_file():
        return root
    pages = [entry for entry in root.iterdir() if entry.is_file() and entry.suffix.lower() in (".html", ".htm")]
    if len(pages) == 1 and not (root / "index.html").exists():
        # Keep links to the original filename working as well as the site's / URL.
        shutil.copyfile(pages[0], root / "index.html")
        return root
    if not pages:
        candidates = {p.parent for p in root.rglob("index.*") if p.name in ("index.html", "index.htm") and p.is_file()}
        roots = [p for p in candidates if candidates.isdisjoint(p.parents)]
        if len(roots) == 1:
            return roots[0]
    raise ValueError("トップページを特定できません。表示する HTML を index.html にして、画像や CSS と一緒に ZIP にしてください。")


def _make_web_directory_readable(path: Path) -> None:
    # A web worker in the container may have a different UID.
    mode = stat.S_IMODE(path.stat().st_mode)
    if (mode & 0o055) != 0o055:
        path.chmod(mode | 0o055)


# Web roots are bind-mounted read-write into containers, so anything inside
# them may be a symlink/FIFO planted by a container. PiDeck runs as root and
# must never follow such entries onto the host filesystem.
MAX_SITE_HTML_BYTES = 5 * 1024 * 1024


def _read_site_file(path: Path) -> Optional[str]:
    """Read a regular file without following symlinks. Returns None if missing."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{path.name} がシンボリックリンクのため読み込めません。") from None
        raise
    with os.fdopen(fd, "rb") as fh:
        st = os.fstat(fh.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{path.name} が通常のファイルではないため読み込めません。")
        data = fh.read(MAX_SITE_HTML_BYTES + 1)
    if len(data) > MAX_SITE_HTML_BYTES:
        raise ValueError(f"{path.name} が大きすぎるため編集できません (上限 5MB)。")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError(f"{path.name} は UTF-8 のテキストではないため編集できません。") from None
    # Same universal-newline behaviour as the previous Path.read_text().
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _write_site_file(path: Path, text: str) -> None:
    """Atomically replace path via an unpredictable O_EXCL temp file (never follows symlinks)."""
    if contains_private_key(io.BytesIO(text.encode("utf-8"))):
        raise ValueError("秘密鍵を含むページは公開できません。")
    parent = path.parent
    if parent.is_symlink():
        raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
    fd, tmp_name = tempfile.mkstemp(prefix=".pideck-", suffix=".tmp", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text.encode("utf-8"))
            os.fchmod(fh.fileno(), 0o644)
        os.replace(tmp_name, path)  # Replaces a planted symlink itself, not its target.
    except BaseException:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
        raise


class ContainerRuntime:
    def __init__(self, data_dir: Path, reserved_ports: Optional[Iterable[int]] = None):
        self.data_dir = data_dir.resolve()
        if not self.data_dir.exists():
            self.data_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.apps_dir = self.data_dir / "apps"
        self.state_file = self.data_dir / "state.json"
        self.apps_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.reserved_ports: Set[int] = {int(p) for p in (reserved_ports or []) if int(p) > 0}

        self.selinux_enforcing = self._detect_selinux()
        self.engine = self._detect_engine()
        self._state: Dict[str, Any] = self._load_state()

    def protect_existing_sites(self) -> None:
        for record in self._state["apps"].values():
            template = get_app_template(record.get("template_id")) or {}
            web_sub = template.get("editable_web_sub")
            if web_sub:
                name = sanitize_name(record["name"])
                quarantine_old_files(self.apps_dir / name / web_sub, self.data_dir, name)

    @staticmethod
    def _detect_selinux() -> bool:
        p = Path("/sys/fs/selinux/enforce")
        try:
            return p.exists() and p.read_text(encoding="utf-8").strip() == "1"
        except Exception:
            return False

    @staticmethod
    def _unprivileged_port_start() -> int:
        p = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start")
        try:
            return int(p.read_text(encoding="utf-8").strip()) if p.exists() else 1024
        except Exception:
            return 1024

    @staticmethod
    def _detect_engine() -> str:
        for candidate in ("podman", "docker"):
            binary = shutil.which(candidate)
            if binary:
                try:
                    res = subprocess.run(
                        [binary, "info"],
                        capture_output=True,
                        text=True,
                        timeout=4,
                        shell=False,
                    )
                    if res.returncode == 0:
                        return candidate
                except Exception:
                    continue
        return "unavailable"

    def _load_state(self) -> Dict[str, Any]:
        with self._lock:
            try:
                info = self.state_file.lstat()
            except FileNotFoundError:
                return {"apps": {}}
            try:
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("通常のファイルを指定してください。")
                if info.st_mode & 0o077:
                    self.state_file.chmod(0o600)
                state = json.loads(self.state_file.read_text(encoding="utf-8"))
                if not isinstance(state, dict) or not isinstance(state.get("apps"), dict):
                    raise ValueError("アプリ一覧の形式が正しくありません。")
                return state
            except (ValueError, OSError, RecursionError) as exc:
                raise RuntimeError(f"アプリ登録を読み込めません。{self.state_file} の内容と権限を確認してください。") from exc

    def _save_state(self) -> None:
        with self._lock:
            fd, tmp_name = tempfile.mkstemp(prefix=".state-", suffix=".tmp", dir=self.data_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(self._state, stream, indent=2, ensure_ascii=False)
                os.chmod(tmp_name, 0o600)
                os.replace(tmp_name, self.state_file)
            finally:
                Path(tmp_name).unlink(missing_ok=True)

    def _run_cmd(self, args: List[str], timeout: int = 120) -> subprocess.CompletedProcess:
        self.require_engine()
        try:
            return subprocess.run([self.engine, *args], capture_output=True, text=True, timeout=timeout, shell=False)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"コンテナ操作がタイムアウトしました: {args[0]}") from exc

    def _refresh_engine(self) -> str:
        with self._lock:
            if self.engine == "unavailable":
                engine = self._detect_engine()
                if engine != "unavailable":
                    self.engine = engine
            return self.engine

    def require_engine(self) -> None:
        with self._lock:
            if self._refresh_engine() == "unavailable":
                raise RuntimeError("Docker または Podman を起動してください。設定の「必要ファイルを確認」で確認できます。")

    def _used_ports(self, exclude_app: Optional[str] = None) -> Dict[int, str]:
        used: Dict[int, str] = {rp: "PiDeck本体" for rp in self.reserved_ports}
        for name, app in self._state.get("apps", {}).items():
            if name == exclude_app:
                continue
            p = int(app.get("port") or 0)
            if p > 0:
                used[p] = name
            for ep in app.get("extra_ports", []):
                hp = int(ep.get("host") or 0)
                if hp > 0:
                    used[hp] = name
        return used

    @staticmethod
    def _is_host_port_busy(port: int, protocol: str = "tcp") -> bool:
        if protocol == "udp":
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                try:
                    s.bind(("", port))
                except OSError as exc:
                    return exc.errno == errno.EADDRINUSE
                return False
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            return s.connect_ex(("127.0.0.1", port)) == 0

    def _published_ports(self, app_name: str) -> set[tuple[int, str]]:
        # Configured bindings can still exist in inspect output after a stop.
        fmt = "{{if .State.Running}}{{json .NetworkSettings.Ports}}{{end}}"
        result = self._run_cmd(["inspect", "-f", fmt, f"pideck-{app_name}"], timeout=5)
        if result.returncode or not result.stdout.strip():
            return set()
        published = set()
        for container_port, bindings in (json.loads(result.stdout) or {}).items():
            protocol = container_port.rsplit("/", 1)[-1]
            for binding in bindings or []:
                host_port = binding.get("HostPort")
                if host_port and binding.get("HostIp", "") in ("", "0.0.0.0", "127.0.0.1", "::", "::1"):
                    published.add((int(host_port), protocol))
        return published

    def _validate_ports_available(
        self,
        host_port: int,
        extra_ports: List[Dict[str, Any]],
        exclude_app: Optional[str] = None,
    ) -> None:
        used = self._used_ports(exclude_app=exclude_app)
        ports_to_check: list[tuple[int, str]] = []
        if host_port > 0:
            ports_to_check.append((host_port, "tcp"))
        for ep in extra_ports:
            hp = validate_port(ep.get("host", 0))
            if hp > 0:
                ports_to_check.append((hp, ep.get("proto", "tcp")))

        if len(ports_to_check) != len(set(ports_to_check)):
            raise ValueError("同一アプリ内でポート番号が重複しています。")

        is_root = hasattr(os, "geteuid") and os.geteuid() == 0
        min_unpriv = self._unprivileged_port_start()

        owned = self._published_ports(exclude_app) if exclude_app and ports_to_check else set()
        for p, protocol in ports_to_check:
            if p in used:
                raise ValueError(
                    f"ポート {p} はすでに「{used[p]}」が使用中です。別のポート番号を指定してください。"
                )
            if self.engine == "podman" and not is_root and p < min_unpriv:
                raise ValueError(
                    f"Rootless Podman では {min_unpriv} 未満の特権ポート ({p}) は直接バインドできません。1024以上のポートを指定してください。"
                )
            if (p, protocol) not in owned and self._is_host_port_busy(p, protocol):
                raise ValueError(f"ポート {p} はホスト上の別プロセスが使用中です。別のポートを指定してください。")

    def _build_run_args(
        self,
        rec: Dict[str, Any],
        *,
        create_as: Optional[str] = None,
        env_file: Optional[Path] = None,
    ) -> List[str]:
        cname = create_as or f"pideck-{rec['name']}"
        app_dir = Path(rec["data_path"]).resolve()
        cmd = ["create"] if create_as else ["run", "-d"]
        cmd.extend(["--name", cname, "--restart", "unless-stopped"])
        if rec.get("network_mode") == "host":
            cmd.extend(["--network", "host"])
        else:
            if rec.get("port", 0) > 0 and rec.get("container_port", 0) > 0:
                cmd.extend(["-p", f"{rec['port']}:{rec['container_port']}"])
            for ep in rec.get("extra_ports", []):
                proto = ep.get("proto", "tcp")
                cmd.extend(["-p", f"{ep['host']}:{ep['container']}/{proto}"])
        env = rec.get("env", {})
        tailscale_userspace = (
            rec.get("template_id") == "tailscale"
            and env.get("TS_USERSPACE", "").lower() not in ("false", "f", "0")
        )
        if not tailscale_userspace:
            for cap in rec.get("cap_add", []):
                cmd.extend(["--cap-add", cap])
            for dev in rec.get("devices", []):
                cmd.extend(["--device", dev])
        for sk, sv in rec.get("sysctls", {}).items():
            cmd.extend(["--sysctl", f"{sk}={sv}"])
        non_empty_env = [(str(ek), str(ev)) for ek, ev in env.items() if str(ev) != ""]
        if env_file is not None:
            if non_empty_env:
                cmd.extend(["--env-file", str(env_file)])
        else:
            for ek, ev in non_empty_env:
                cmd.extend(["-e", f"{ek}={ev}"])
        z_suffix = ":Z" if (self.engine == "podman" and self.selinux_enforcing) else ""
        for v in rec.get("volumes", []):
            host_path, container_sub = _validate_volume_spec(app_dir, v)
            cmd.extend(["-v", f"{host_path}:{container_sub}{z_suffix}"])
        cmd.extend(["--", rec["image"]])
        return cmd

    def _create_container_with_env(
        self,
        rec: Dict[str, Any],
        *,
        cname: str,
        timeout: int = 300,
    ) -> subprocess.CompletedProcess:
        env = rec.get("env", {})
        non_empty_env = [(str(ek), str(ev)) for ek, ev in env.items() if str(ev) != ""]
        if not non_empty_env:
            return self._run_cmd(self._build_run_args(rec, create_as=cname), timeout=timeout)
        validate_env_map(dict(non_empty_env))
        fd, tmp_name = tempfile.mkstemp(prefix=".env-", suffix=".tmp", dir=self.data_dir)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                for ek, ev in non_empty_env:
                    stream.write(f"{ek}={ev}\n")
            os.chmod(tmp_path, 0o600)
            return self._run_cmd(
                self._build_run_args(rec, create_as=cname, env_file=tmp_path),
                timeout=timeout,
            )
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _live_container_status(self, container_name: str) -> str:
        if self.engine == "unavailable":
            return "unknown"
        try:
            proc = self._run_cmd(["inspect", "-f", "{{.State.Status}}", f"pideck-{container_name}"], timeout=5)
        except (OSError, RuntimeError):
            return "unknown"
        if proc.returncode != 0:
            err = proc.stderr.lower()
            return "missing" if "no such" in err or "no container with name" in err else "unknown"
        raw = proc.stdout.strip().lower()
        return "running" if raw == "running" else raw

    def _public_record(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(rec)
        out.pop("logs", None)
        out["trusted"] = is_trusted_image(out.get("image", ""))
        out["env"] = _public_env(rec.get("template_id"), rec.get("env", {}))
        out["run_command"] = shlex.join([self.engine, *self._build_run_args(out)])
        out["editable_html"] = bool(rec.get("editable_web_sub"))
        accent = str(out.get("accent", "#007AFF"))
        out["accent"] = accent if SAFE_ACCENT_RE.match(accent) else "#007AFF"
        if rec.get("template_id") == "tailscale":
            out["tailscale_exit_node"] = _advertises_exit_node(rec.get("env", {}))
        return out

    def list_apps(self) -> List[Dict[str, Any]]:
        with self._lock:
            self._refresh_engine()
            result: List[Dict[str, Any]] = []
            for name, app in self._state.get("apps", {}).items():
                entry = self._public_record(app)
                entry["status"] = self._live_container_status(name)
                result.append(entry)
            result.sort(key=lambda x: x.get("created_at", 0), reverse=True)
            return result

    def install_app(
        self,
        template_id: Optional[str],
        name: Optional[str],
        image: Optional[str],
        port: Optional[int] = None,
        container_port: Optional[int] = None,
        env: Optional[Dict[str, str]] = None,
        category: str = "custom",
        display_name: Optional[str] = None,
        static_html: Optional[str] = None,
        *,
        tailscale_exit_node: Optional[bool] = None,
        dns_port: Optional[int] = None,
        start: bool = True,
    ) -> Dict[str, Any]:
        with self._lock:
            if static_html is not None and not isinstance(static_html, str):
                raise ValueError("HTML を文字列で指定してください。")
            if env is not None and not isinstance(env, dict):
                raise ValueError("環境変数はオブジェクト形式で指定してください。")
            tpl = get_app_template(template_id) if template_id else None
            if tpl:
                app_name = sanitize_name(name or tpl["id"])
                img = validate_image(tpl["image"])
                host_port = validate_port(tpl["default_port"] if port is None else port)
                c_port = validate_port(tpl["container_port"] if container_port is None else container_port)
                merged_env = validate_env_map(tpl.get("env", {}))
                if env:
                    merged_env.update(validate_env_map(env))
                app_category = tpl["category"]
                app_display = display_name or tpl["name"]
                protocol = tpl["protocol"]
                icon = tpl["icon"]
                accent = tpl["accent"]
                volumes = list(tpl.get("volumes", []))
                extra_ports = [dict(ep) for ep in tpl.get("extra_ports", [])]
                cap_add = list(tpl.get("cap_add", []))
                devices = list(tpl.get("devices", []))
                sysctls = dict(tpl.get("sysctls", {}))
                network_mode = tpl.get("network_mode", "bridge")
                editable_web_sub = tpl.get("editable_web_sub")
            else:
                if not name or not image:
                    raise ValueError("カスタムアプリにはアプリ名とコンテナイメージ名が必要です。")
                app_name = sanitize_name(name)
                img = validate_image(image)
                host_port = validate_port(0 if port is None else port)
                c_port = validate_port(80 if container_port is None else container_port)
                merged_env = validate_env_map(env or {})
                app_category = category or "custom"
                app_display = display_name or app_name
                protocol = "http" if host_port > 0 else "service"
                icon = "box"
                accent = "#007AFF"
                volumes = [{"host": "data", "container": "/data"}]
                extra_ports = []
                cap_add = []
                devices = []
                sysctls = {}
                network_mode = "bridge"
                editable_web_sub = None

            _set_exit_node_option(merged_env, template_id, tailscale_exit_node)
            self.require_engine()
            if app_name in self._state["apps"]:
                raise ValueError(f"「{app_name}」はすでにインストールされています。別の名前を指定してください。")

            # Validate primary port AND all extra_ports against used & reserved ports
            extra_ports = _with_dns_port(template_id, extra_ports, dns_port)
            self._validate_ports_available(host_port, extra_ports)

            app_dir = self.apps_dir / app_name
            if app_dir.is_symlink():
                raise ValueError("アプリディレクトリにシンボリックリンクは使用できません。")
            app_dir.mkdir(parents=True, exist_ok=True)
            for v in volumes:
                host_path, _ = _validate_volume_spec(app_dir, v)
                host_path.mkdir(parents=True, exist_ok=True)

            initial_html = static_html
            if static_html is not None or app_name.startswith("site-") or editable_web_sub:
                web_sub = editable_web_sub or "html"
                editable_web_sub = web_sub
                web_dir = app_dir / web_sub
                if web_dir.is_symlink():
                    raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
                web_dir.mkdir(parents=True, exist_ok=True)
                if tpl and tpl.get("editable_web_sub"):
                    quarantine_old_files(web_dir, self.data_dir, app_name)
                _make_web_directory_readable(web_dir)
                index_file = web_dir / "index.html"
                if static_html is None and not os.path.lexists(index_file) and not os.path.lexists(web_dir / "index.htm"):
                    initial_html = legacy_starter(escape(str(app_display)))

            record = {
                "name": app_name,
                "display_name": app_display,
                "template_id": template_id or "custom",
                "category": app_category,
                "image": img,
                "port": host_port,
                "container_port": c_port,
                "extra_ports": extra_ports,
                "protocol": protocol,
                "status": "running" if start else "stopped",
                "trusted": is_trusted_image(img),
                "created_at": int(time.time()),
                "env": merged_env,
                "volumes": volumes,
                "cap_add": cap_add,
                "devices": devices,
                "sysctls": sysctls,
                "network_mode": network_mode,
                "editable_web_sub": editable_web_sub,
                "data_path": str(app_dir),
                "icon": icon,
                "accent": accent,
                "logs": [
                    f"[{app_name}] Pulled verified image {img}",
                    f"[{app_name}] Container registered ({'running' if start else 'stopped'})",
                ],
            }

            if tpl:
                load_bundled_image(self.engine, tpl["id"], img)
            cname = f"pideck-{app_name}"
            proc = self._create_container_with_env(record, cname=cname, timeout=300)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout).strip()
                raise RuntimeError(f"コンテナの作成に失敗しました: {err}")
            lines = proc.stdout.strip().splitlines()
            container_id = lines[-1].strip() if lines else ""
            try:
                if container_id and start:
                    proc = self._run_cmd(["start", container_id], timeout=60)
                    if proc.returncode:
                        raise RuntimeError(f"コンテナの起動に失敗しました: {proc.stderr.strip()}")
                self._state["apps"][app_name] = record
                self._save_state()
                # Publish only after the container and its registration succeeded.
                if initial_html is not None:
                    try:
                        _write_site_file(index_file, initial_html)
                    except (OSError, ValueError):
                        del self._state["apps"][app_name]
                        self._save_state()
                        raise
            except (OSError, ValueError, RuntimeError):
                self._state["apps"].pop(app_name, None)
                if container_id:
                    self._run_cmd(["rm", "-f", container_id], timeout=30)
                raise
            return self._public_record(record)

    def _replace_container(self, updated: Dict[str, Any]) -> str:
        name = f"pideck-{updated['name']}"
        suffix = uuid.uuid4().hex[:12]
        candidate = f"{name}-new-{suffix}"
        previous = f"{name}-old-{suffix}"

        def checked(args: List[str], timeout: int = 30) -> str:
            result = self._run_cmd(args, timeout=timeout)
            if result.returncode:
                raise RuntimeError(f"コンテナの再構成に失敗しました: {result.stderr.strip()}")
            return result.stdout.strip()

        def rollback_step(args: List[str], timeout: int = 30) -> None:
            try:
                res = self._run_cmd(args, timeout=timeout)
                if res.returncode:
                    logging.warning("ロールバック操作 %s が失敗しました: %s", args[0], res.stderr.strip())
            except (OSError, RuntimeError) as rb_exc:
                logging.warning("ロールバック操作 %s で例外が発生しました: %s", args[0], rb_exc)

        status = self._live_container_status(updated["name"])
        if status not in ("running", "exited", "stopped", "created", "configured", "dead", "missing"):
            raise RuntimeError(f"{name} の状態 ({status}) を確認してから再実行してください。")
        was_running = status == "running"
        should_start = was_running or (status == "missing" and updated.get("status") == "running")
        # Create first so an invalid replacement does not interrupt service.
        try:
            create_res = self._create_container_with_env(updated, cname=candidate, timeout=180)
            if create_res.returncode:
                err = (create_res.stderr or create_res.stdout).strip()
                raise RuntimeError(f"コンテナの再構成に失敗しました: {err}")
            lines = create_res.stdout.strip().splitlines()
            container_id = lines[-1].strip() if lines else ""
        except (OSError, RuntimeError):
            self._run_cmd(["rm", "-f", candidate], timeout=30)
            raise
        backed_up = False
        try:
            if was_running:
                checked(["stop", name], timeout=60)
            if status != "missing":
                checked(["rename", name, previous])
                backed_up = True
            checked(["rename", container_id, name])
            if should_start:
                checked(["start", container_id], timeout=180)
        except (OSError, RuntimeError):
            if container_id:
                rollback_step(["rm", "-f", container_id])
            if backed_up:
                rollback_step(["rename", previous, name])
            if was_running:
                rollback_step(["start", name], timeout=180)
            raise
        if backed_up:
            try:
                checked(["rm", previous])
            except (OSError, RuntimeError) as exc:
                # The replacement is in place. Persist its settings even
                # if the engine could not clean up the stopped old container.
                logging.warning("旧コンテナ %s の後片付けに失敗しました: %s", previous, exc)
        return "running" if should_start else "stopped"

    def reconfigure_app(
        self,
        app_name: str,
        port: Optional[int] = None,
        env: Optional[Dict[str, str]] = None,
        display_name: Optional[str] = None,
        *,
        tailscale_exit_node: Optional[bool] = None,
        dns_port: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Update port/env/display_name on an installed app and recreate its container."""
        with self._lock:
            if env is not None and not isinstance(env, dict):
                raise ValueError("環境変数はオブジェクト形式で指定してください。")
            clean = sanitize_name(app_name)
            if clean not in self._state["apps"]:
                raise KeyError(f"アプリ「{clean}」が見つかりません。")
            rec = self._state["apps"][clean]
            new_port = rec["port"] if port is None else validate_port(port)

            new_env = dict(rec.get("env", {}))
            if env is not None:
                validated_env = validate_env_map(env)
                for k, sv in validated_env.items():
                    # Preserve masked secrets if the UI sent back placeholder dots
                    if sv == MASKED_ENV:
                        continue
                    new_env[k] = sv

            _set_exit_node_option(new_env, rec.get("template_id"), tailscale_exit_node)
            updated = dict(rec)
            updated["logs"] = list(rec.get("logs", []))
            updated["port"] = new_port
            updated["env"] = new_env
            old_ports = rec.get("extra_ports", [])
            updated["extra_ports"] = _with_dns_port(rec.get("template_id"), old_ports, dns_port)
            if display_name is not None:
                clean_display = str(display_name).strip()
                if clean_display:
                    updated["display_name"] = clean_display

            if new_port == rec["port"] and new_env == rec.get("env", {}) and updated["extra_ports"] == old_ports:
                updated["status"] = self._live_container_status(clean)
                self._state["apps"][clean] = updated
                self._save_state()
                return self._public_record(updated)

            self._validate_ports_available(new_port, updated["extra_ports"], exclude_app=clean)
            updated["status"] = self._replace_container(updated)
            _append_log(updated, f"[{clean}] Reconfigured (port={new_port}, {updated['status']})")
            self._state["apps"][clean] = updated
            self._save_state()
            return self._public_record(updated)

    def control_app(self, app_name: str, action: str) -> Dict[str, Any]:
        with self._lock:
            clean = sanitize_name(app_name)
            if clean not in self._state["apps"]:
                raise KeyError(f"アプリ「{clean}」が見つかりません。")
            if action not in ("start", "stop", "restart", "update", "remove"):
                raise ValueError("不正な操作です。")

            rec = self._state["apps"][clean]
            cname = f"pideck-{clean}"

            if action == "update":
                pull = self._run_cmd(["pull", rec["image"]], timeout=180)
                if pull.returncode != 0:
                    raise RuntimeError(f"イメージの更新に失敗しました: {(pull.stderr or pull.stdout).strip()}")
                rec["status"] = self._replace_container(rec)
                _append_log(rec, f"[{clean}] Pulled latest {rec['image']} and recreated container")
                self._save_state()
                return self._public_record(rec)

            if action == "remove":
                proc = self._run_cmd(["rm", "-f", cname], timeout=30)
                err = proc.stderr.lower()
                if proc.returncode != 0 and "no such" not in err and "no container with name" not in err:
                    raise RuntimeError(proc.stderr.strip())
            else:
                proc = self._run_cmd([action, cname], timeout=30)
                if proc.returncode != 0:
                    raise RuntimeError((proc.stderr or proc.stdout).strip())

            if action == "remove":
                self._state["apps"].pop(clean, None)
                self._save_state()
                return {"name": clean, "status": "removed"}

            new_status = "stopped" if action == "stop" else "running"
            rec["status"] = new_status
            _append_log(rec, f"[{clean}] Action '{action}' executed -> {new_status}")
            self._save_state()
            return self._public_record(rec)


    @staticmethod
    def _publish_site(incoming: Path, target_dir: Path) -> None:
        # Containers keep a reference to the directory itself across updates.
        old_names = {entry.name for entry in target_dir.iterdir()}
        entries = sorted(incoming.iterdir(), key=lambda p: p.name in ("index.html", "index.htm"))
        new_names = {entry.name for entry in entries}
        previous = Path(tempfile.mkdtemp(prefix=".pideck-previous-", dir=target_dir.parent))
        published = []
        try:
            # Move stale names first, including case-only renames on macOS/Windows.
            for name in old_names - new_names:
                (target_dir / name).replace(previous / name)
            # Publish assets before the page that references them.
            for source in entries:
                dest = target_dir / source.name
                if source.name in old_names:
                    backup = previous / source.name
                    if source.is_file() and not dest.is_symlink() and dest.is_file():
                        try:
                            os.link(dest, backup)  # Keep the old file served until replace().
                        except OSError:
                            dest.replace(backup)
                    else:
                        dest.replace(backup)
                source.replace(dest)
                published.append(dest)
            _make_web_directory_readable(target_dir)
        except OSError:
            for dest in reversed(published):
                dest.replace(incoming / dest.name)
            for backup in previous.iterdir():
                backup.replace(target_dir / backup.name)
            shutil.rmtree(previous)
            raise
        shutil.rmtree(previous)

    @staticmethod
    def _extract_site_zip_safe(zip_bytes: bytes, target_dir: Path) -> Dict[str, Any]:
        """Safely extract a website ZIP into target_dir (blocks Zip-Slip, symlinks, zip bombs)."""
        MAX_FILES = 500
        MAX_UNCOMPRESSED = 50 * 1024 * 1024  # 50 MB

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except zipfile.BadZipFile:
            raise ValueError("有効な ZIP ファイルではありません。")

        with zf:
            infos = [i for i in zf.infolist() if not i.is_dir()]
            if not infos:
                raise ValueError("ZIP ファイルが空です。")
            if len(infos) > MAX_FILES:
                raise ValueError(f"ZIP 内のファイル数が上限 ({MAX_FILES}件) を超えています。")

            # Strip macOS metadata junk
            clean_infos = []
            for i in infos:
                parts = Path(i.filename).parts
                if "__MACOSX" in parts or (parts and parts[-1] == ".DS_Store"):
                    continue
                clean_infos.append(i)
            if not clean_infos:
                raise ValueError("ZIP に公開可能なファイルが含まれていません。")

            total_size = 0
            members = []

            for info in clean_infos:
                # Reject symlinks (Unix mode 0o120000)
                if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                    raise ValueError(f"セキュリティ保護のためシンボリックリンクは許可されていません: {info.filename}")

                rel_parts = list(Path(info.filename).parts)
                if any(part in ("..", "") or "/" in part or "\\" in part or ":" in part for part in rel_parts):
                    raise ValueError(f"不正なパスが含まれています: {info.filename}")
                if not rel_parts:
                    continue

                total_size += info.file_size
                if total_size > MAX_UNCOMPRESSED:
                    raise ValueError("展開後の合計サイズが上限 (50MB) を超えています。")

                members.append((Path(*rel_parts), info))

            for path, _ in members:
                if any(private_name(part) for part in path.parts):
                    raise ValueError(f"非公開ファイルを ZIP から取り除いてください: {path}")

            if target_dir.is_symlink():
                raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
            target_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".pideck-upload-", dir=target_dir.parent) as tmp:
                incoming = Path(tmp)
                if ContainerRuntime._detect_selinux():
                    try:
                        label = os.getxattr(target_dir, "security.selinux")
                        if os.getxattr(incoming, "security.selinux") != label:
                            os.setxattr(incoming, "security.selinux", label)
                    except OSError as exc:
                        if exc.errno not in (errno.ENODATA, errno.EOPNOTSUPP, errno.ENOTSUP):
                            raise
                extracted_total = 0
                for relative_path, info in members:
                    dest = incoming / relative_path
                    try:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        with zf.open(info) as src, dest.open("xb") as out:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                extracted_total += len(chunk)
                                if extracted_total > MAX_UNCOMPRESSED:
                                    raise ValueError("展開後の合計サイズが上限 (50MB) を超えています。")
                                out.write(chunk)
                    except (FileExistsError, IsADirectoryError, NotADirectoryError) as exc:
                        raise ValueError(f"ZIP 内のファイル名とフォルダ名が競合しています: {relative_path}") from exc
                    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError) as exc:
                        raise ValueError("ZIP ファイルの展開に失敗しました（破損またはパスワード保護されています）。") from exc
                # Only the public files leave this private staging directory.
                for path, _ in members:
                    with (incoming / path).open("rb") as stream:
                        if contains_private_key(stream):
                            raise ValueError(f"秘密鍵を含むファイルを ZIP から取り除いてください: {path}")
                public = _zip_public_root(incoming)
                for entry in public.rglob("*"):
                    entry.chmod(0o755 if entry.is_dir() else 0o644)
                relative_root = public.relative_to(incoming)
                published_files = sum(path.is_relative_to(relative_root) for path, _ in members)
                prefix = relative_root.as_posix() if public != incoming else None
                ContainerRuntime._publish_site(public, target_dir)
            return {"files_extracted": published_files, "has_index": True, "unwrapped_dir": prefix}

    def deploy_site_zip(
        self,
        name: str,
        zip_bytes: bytes,
        port: Optional[int] = None,
        display_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deploy a brand-new Nginx static website directly from an uploaded ZIP archive."""
        with self._lock:
            raw_clean = sanitize_name(name)
            app_name = raw_clean if raw_clean.startswith("site-") else f"site-{raw_clean}"
            app_name = sanitize_name(app_name)
            if port is not None:
                port_val = validate_port(port)
                if port_val < 1:
                    raise ValueError("公開ポート番号は 1〜65535 で指定してください。")
            else:
                port_val = 8085
            if app_name in self._state["apps"]:
                raise ValueError(f"「{app_name}」はすでに存在します。更新する場合は「ZIP更新」を使ってください。")

            app_dir = self.apps_dir / app_name
            web_dir = app_dir / "html"
            retained_app = app_dir.exists()
            if app_dir.is_symlink():
                raise ValueError("アプリディレクトリにシンボリックリンクは使用できません。")
            if web_dir.is_symlink():
                raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
            # Removing an app deliberately retains its files. Keep them until
            # redeployment under the same name has actually succeeded.
            saved = None
            if web_dir.exists():
                saved = Path(tempfile.mkdtemp(prefix=".pideck-retained-", dir=app_dir))
                web_dir.rename(saved / "html")
            try:
                meta = self._extract_site_zip_safe(zip_bytes, web_dir)
                app = self.install_app(
                    template_id="nginx",
                    name=app_name,
                    image=None,
                    port=port_val,
                    display_name=display_name or f"Webサイト: {raw_clean}",
                )
            except Exception:
                if web_dir.exists():
                    shutil.rmtree(web_dir)
                if saved is not None:
                    (saved / "html").rename(web_dir)
                    saved.rmdir()
                if not retained_app:
                    shutil.rmtree(app_dir, ignore_errors=True)
                raise
            if saved is not None:
                shutil.rmtree(saved)

            _append_log(
                self._state["apps"][app_name],
                f"[{app_name}] Deployed ZIP site ({meta['files_extracted']} files)",
            )
            self._save_state()
            return {"app": app, **meta}

    def update_site_zip(self, app_name: str, zip_bytes: bytes) -> Dict[str, Any]:
        """Replace an existing static web server's files with a new uploaded ZIP archive."""
        with self._lock:
            clean = sanitize_name(app_name)
            rec = self._state["apps"].get(clean)
            if not rec or not rec.get("editable_web_sub"):
                raise KeyError(f"「{clean}」は ZIP 更新に対応した Web サイトではありません。")
            web_dir = Path(rec["data_path"]) / rec["editable_web_sub"]
            meta = self._extract_site_zip_safe(zip_bytes, web_dir)
            _append_log(rec, f"[{clean}] Updated site from ZIP ({meta['files_extracted']} files)")
            self._save_state()
            return {"name": clean, **meta}

    def create_page(self, fields: dict, request_id: str) -> Dict[str, Any]:
        source = render_page(fields)
        if not isinstance(request_id, str) or not re.fullmatch("[0-9a-f]{32}", request_id):
            raise ValueError("作成画面を開き直してください。")
        name = f"page-{request_id}"
        with self._lock:
            existing = self._state["apps"].get(name)
            if existing:
                if self.get_site_html(name) != source:
                    raise PageChanged("このページは作成済みです。ホームの「ページを編集」から変更してください。")
                return self._public_record(existing)
            self.require_engine()
            used = self._used_ports()
            for port in range(max(8085, self._unprivileged_port_start()), 65536):
                if port not in used and not self._is_host_port_busy(port):
                    break
            else:
                raise RuntimeError("ページを公開できる空きポートがありません。")
            try:
                (self.apps_dir / name).mkdir()
            except FileExistsError:
                raise ValueError("保存先に以前のページがあります。作成画面を開き直してください。") from None
            try:
                return self.install_app("nginx", name, None, port=port,
                                        display_name=fields["title"], static_html=source)
            except Exception:
                # This directory was allocated solely for this new page.
                if name not in self._state["apps"]:
                    shutil.rmtree(self.apps_dir / name, ignore_errors=True)
                raise

    def get_site_html(self, app_name: str) -> str:
        with self._lock:
            clean = sanitize_name(app_name)
            rec = self._state["apps"].get(clean)
            if not rec or not rec.get("editable_web_sub"):
                raise KeyError(f"「{clean}」は編集可能なWebサイトではありません。")
            web_dir = Path(rec["data_path"]) / rec["editable_web_sub"]
            if web_dir.is_symlink():
                raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
            for name in ("index.html", "index.htm"):
                content = _read_site_file(web_dir / name)
                if content is not None:
                    return content
            return ""

    def save_site_html(self, app_name: str, html_content: str, *, expected_revision: str | None = None,
                       page_title: str | None = None) -> None:
        with self._lock:
            clean = sanitize_name(app_name)
            rec = self._state["apps"].get(clean)
            if not rec or not rec.get("editable_web_sub"):
                raise KeyError(f"「{clean}」は編集可能なWebサイトではありません。")
            update_name = False
            if expected_revision is not None:
                current = self.get_site_html(clean)
                if revision(current) != expected_revision:
                    raise PageChanged("このページは別の画面で更新されました。入力した文章を控えてから、ページを開き直してください。")
                if page_title is not None:
                    previous = page_fields(current)
                    update_name = previous is not None and previous["title"] == rec["display_name"]
            web_dir = Path(rec["data_path"]) / rec["editable_web_sub"]
            if web_dir.is_symlink():
                raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
            web_dir.mkdir(parents=True, exist_ok=True)
            _make_web_directory_readable(web_dir)
            index_file = _site_index(web_dir)
            _write_site_file(index_file, html_content)
            if update_name:
                rec["display_name"] = page_title
            _append_log(rec, f"[{clean}] Updated {index_file.name} ({len(html_content)} chars)")
            self._save_state()

    def get_logs(self, app_name: str, tail: int = 80) -> List[str]:
        with self._lock:
            clean = sanitize_name(app_name)
            if clean not in self._state["apps"]:
                raise KeyError(f"アプリ「{clean}」が見つかりません。")
        proc = self._run_cmd(["logs", "--tail", str(tail), f"pideck-{clean}"], timeout=10)
        if proc.returncode:
            raise RuntimeError(f"ログを取得できません。アプリの起動状態を確認してください。 {proc.stderr.strip()}")
        combined = (proc.stdout + "\n" + proc.stderr).strip()
        return combined.splitlines()[-tail:] if combined else ["(ログはまだありません)"]

    def tailscale_status(self) -> list[dict]:
        with self._lock:
            apps = [app.copy() for app in self._state["apps"].values() if app.get("template_id") == "tailscale"]
        items = []
        for app in apps:
            status = {"name": app["name"], "display_name": app["display_name"],
                      "exit_requested": _advertises_exit_node(app.get("env", {}))}
            try:
                proc = self._run_cmd(["exec", f"pideck-{app['name']}", "tailscale", "status", "--json", "--peers=false"], timeout=5)
                if proc.returncode != 0 and not (proc.stdout or "").strip():
                    err = (proc.stderr or "").lower()
                    if "is not running" in err or "container state improper" in err or app.get("status") == "stopped":
                        status["state"] = "Stopped"
                    else:
                        status["state"] = "unavailable"
                else:
                    live = json.loads(proc.stdout)
                    node = live.get("Self") or {}
                    status["state"] = live.get("BackendState", "unknown")
                    status["ips"] = live.get("TailscaleIPs") or []
                    status["node_name"] = node.get("HostName")
                    status["exit_available"] = node.get("ExitNodeOption") is True
                    auth_url = live.get("AuthURL") or ""
                    url = urlsplit(auth_url)
                    if url.scheme in ("https", "http") and url.netloc:
                        status["auth_url"] = auth_url
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
                status["state"] = "unavailable"
            items.append(status)
        return items

    def export_backup(self) -> Dict[str, Any]:
        fields = ("name", "display_name", "template_id", "image", "port", "container_port", "extra_ports",
                  "category", "status", "env", "tailscale_exit_node")
        with self._lock:
            return {
                "format": "pideck-backup-v1",
                "exported_at": int(time.time()),
                "apps": [{key: app[key] for key in fields if key in app} for app in self.list_apps()],
            }

    def install_from_backup(self, item: Dict[str, Any], *, full: bool = False) -> Dict[str, Any]:
        tpl_id = item.get("template_id")
        if tpl_id == "custom":
            tpl_id = None
        raw_env = item.get("env")
        if raw_env is not None and not isinstance(raw_env, dict):
            raise ValueError("バックアップの環境変数設定が不正です。")
        env = {
            str(k): "" if not full and v == MASKED_ENV else str(v)
            for k, v in (raw_env or {}).items()
        }
        dns_port = None
        if tpl_id == "adguard-home":
            # Older full backups omitted extra_ports when AdGuard always used 5353.
            dns_port = next((binding["host"] for binding in item.get("extra_ports", [])
                             if binding.get("container") == 53), 5353 if full else None)
        return self.install_app(
            template_id=tpl_id,
            name=item["name"],
            image=item.get("image"),
            port=item.get("port"),
            container_port=item.get("container_port"),
            env=env,
            category=item.get("category", "custom"),
            display_name=item.get("display_name"),
            dns_port=dns_port,
            tailscale_exit_node=(item.get("tailscale_exit_node") if not full and tpl_id == "tailscale"
                                 and (raw_env or {}).get("TS_EXTRA_ARGS") == MASKED_ENV else None),
            start=item["start"] if full else item.get("status", "running") == "running",
        )

    def import_backup(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if payload.get("format") != "pideck-backup-v1" or not isinstance(payload.get("apps"), list):
            raise ValueError("有効な PiDeck バックアップJSONではありません。")
        imported: List[str] = []
        skipped: List[Dict[str, str]] = []
        with self._lock:
            for item in payload["apps"]:
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                raw_name = str(item.get("name", "unknown"))
                try:
                    clean_name = sanitize_name(raw_name)
                    if clean_name in self._state["apps"]:
                        skipped.append({"name": clean_name, "reason": "すでにインストール済み"})
                        continue
                    self.install_from_backup(item)
                    imported.append(clean_name)
                except Exception as exc:
                    skipped.append({"name": raw_name, "reason": str(exc)})
        return {"imported": imported, "skipped": skipped}

    def get_runtime_info(self) -> Dict[str, Any]:
        with self._lock:
            self._refresh_engine()
            return {
                "engine": self.engine,
                "selinux_enforcing": self.selinux_enforcing,
                "data_dir": str(self.data_dir),
                "apps_count": len(self._state.get("apps", {})),
                "used_ports": sorted(self._used_ports().keys()),
            }
