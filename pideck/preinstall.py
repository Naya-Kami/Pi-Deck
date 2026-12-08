#!/usr/bin/env python3
"""
PiDeck First-Boot Pre-Installer.
Pre-installs selected verified official apps (such as Tailscale, Nginx, Uptime Kuma)
automatically during Raspberry Pi first boot so they are ready immediately.
"""

import argparse
import json
import os
import socket
import tempfile
from pathlib import Path
from typing import Dict, List

from auth import AuthManager
from catalog import get_app_template
from readiness import DEFAULT_APPS
from registry_lock import registry_writer
from runtime import ContainerRuntime


def read_setup_results(data_dir: Path) -> dict:
    try:
        result = json.loads((data_dir / "setup-results.json").read_text(encoding="utf-8"))
        return result if isinstance(result, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_result(data_dir: Path, app: str, status: str, detail: str = "") -> None:
    results = read_setup_results(data_dir)
    results[app] = {"id": app, "status": status, "detail": detail}
    with tempfile.NamedTemporaryFile(mode="w", dir=data_dir, encoding="utf-8", delete=False) as stream:
        try:
            json.dump(results, stream, ensure_ascii=False)
            stream.close()
            os.chmod(stream.name, 0o600)
            os.replace(stream.name, data_dir / "setup-results.json")
        finally:
            Path(stream.name).unlink(missing_ok=True)


def install_initial_app(runtime: ContainerRuntime, app_id: str, env: dict | None = None, *, retry: bool = False) -> bool:
    if not get_app_template(app_id):
        raise ValueError("不明な初期アプリです。")
    with runtime._lock:
        entry = read_setup_results(runtime.data_dir).get(app_id, {})
        if retry and entry.get("status") != "failed":
            raise ValueError("初期導入に失敗したアプリを選んでください。")
        if app_id in runtime._state["apps"]:
            _record_result(runtime.data_dir, app_id, "installed", "導入済み")
            return False
        try:
            runtime.install_app(template_id=app_id, name=app_id, image=None, env=env)
        except (OSError, ValueError, RuntimeError) as exc:
            _record_result(runtime.data_dir, app_id, "failed", str(exc))
            return False
        _record_result(runtime.data_dir, app_id, "installed")
        return True


def run_preinstall(
    data_dir: Path,
    apps: List[str],
    ts_authkey: str = "",
    ts_hostname: str = "pideck-rpi",
    port: int = 8090,
) -> Dict[str, List[str]]:
    with registry_writer(data_dir):
        rt = ContainerRuntime(data_dir=data_dir, reserved_ports=[port])
        installed: List[str] = []
        skipped: List[str] = []

        for app_id in apps:
            clean_id = app_id.strip().lower()
            if not clean_id:
                continue
            env: Dict[str, str] = {}
            if clean_id == "tailscale":
                env["TS_HOSTNAME"] = ts_hostname or "pideck-rpi"
                if ts_authkey:
                    env["TS_AUTHKEY"] = ts_authkey
            if get_app_template(clean_id) and install_initial_app(rt, clean_id, env):
                installed.append(clean_id)
            else:
                entry = read_setup_results(data_dir).get(clean_id, {})
                print(f"[PiDeck Preinstall] {clean_id}: {entry.get('detail', '対象外')}")
                skipped.append(clean_id)

        return {"installed": installed, "skipped": skipped}


def main() -> None:
    parser = argparse.ArgumentParser(description="PiDeck First-Boot App Pre-Installer")
    parser.add_argument("--data-dir", default=os.environ.get("PIDECK_DATA_DIR", "/var/lib/pideck"))
    parser.add_argument(
        "--apps",
        default=os.environ.get("PIDECK_PREINSTALL_APPS", ",".join(DEFAULT_APPS)),
        help="Comma-separated template IDs to pre-install (default: tailscale,nginx,uptime-kuma)",
    )
    parser.add_argument("--ts-authkey", default=os.environ.get("TS_AUTHKEY", ""))
    parser.add_argument("--ts-hostname", default=os.environ.get("TS_HOSTNAME", socket.gethostname().split(".")[0]))
    parser.add_argument("--initial-password", default=os.environ.get("PIDECK_PASSWORD", ""))
    parser.add_argument("--port", type=int, default=8090)
    args = parser.parse_args()

    if args.initial_password:
        am = AuthManager(Path(args.data_dir) / "auth.json")
        if not am.enabled:
            try:
                am.set_password(args.initial_password)
            except ValueError as exc:
                parser.error(str(exc))
            print("[PiDeck Preinstall] Initial browser password lock enabled.")

    app_list = [x.strip() for x in args.apps.split(",") if x.strip()]
    res = run_preinstall(
        data_dir=Path(args.data_dir),
        apps=app_list,
        ts_authkey=args.ts_authkey.strip(),
        ts_hostname=args.ts_hostname.strip(),
        port=args.port,
    )
    print(f"[PiDeck Preinstall] installed={res['installed']} skipped={res['skipped']}")


if __name__ == "__main__":
    main()
