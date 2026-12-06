#!/usr/bin/env python3
"""
PiDeck System Metrics & Hardware Telemetry (Zero external dependencies).
Thread-safe Linux /proc and /sys reader for Raspberry Pi 4B/5
(Fedora ARM64, Raspberry Pi OS, Ubuntu) with unprivileged port & SELinux checks.
"""

import os
import platform
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

_CPU_LOCK = threading.Lock()
_PREV_CPU: Optional[tuple[int, int]] = None


def _read_cpu_percent() -> Optional[float]:
    global _PREV_CPU
    stat_path = Path("/proc/stat")
    if not stat_path.exists():
        return None
    with _CPU_LOCK:
        try:
            line = stat_path.read_text(encoding="utf-8").splitlines()[0]
            parts = [int(x) for x in line.split()[1:9]]
            idle = parts[3] + parts[4]
            total = sum(parts)
            if _PREV_CPU is None:
                _PREV_CPU = (idle, total)
                time.sleep(0.05)
                line2 = stat_path.read_text(encoding="utf-8").splitlines()[0]
                parts2 = [int(x) for x in line2.split()[1:9]]
                idle2 = parts2[3] + parts2[4]
                total2 = sum(parts2)
                _PREV_CPU = (idle2, total2)
                dt = total2 - total
                di = idle2 - idle
            else:
                prev_idle, prev_total = _PREV_CPU
                _PREV_CPU = (idle, total)
                dt = total - prev_total
                di = idle - prev_idle
            if dt <= 0:
                return 0.0
            return round(max(0.0, min(100.0, (1.0 - di / dt) * 100.0)), 1)
        except Exception:
            return None


def _read_memory() -> Dict[str, Any]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return {"total_gb": None, "used_gb": None, "percent": None}
    try:
        vals: Dict[str, int] = {}
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                num = v.strip().split()[0]
                if num.isdigit():
                    vals[k.strip()] = int(num)
        total_kb = vals.get("MemTotal", 0)
        avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        pct = round((used_kb / total_kb) * 100.0, 1) if total_kb > 0 else 0.0
        return {
            "total_gb": round(total_kb / (1024 * 1024), 2),
            "used_gb": round(used_kb / (1024 * 1024), 2),
            "percent": pct,
        }
    except Exception:
        return {"total_gb": None, "used_gb": None, "percent": None}


def _read_temperature_c() -> Optional[float]:
    for zone in (
        "/sys/class/thermal/thermal_zone0/temp",
        "/sys/devices/virtual/thermal/thermal_zone0/temp",
    ):
        p = Path(zone)
        if p.exists():
            try:
                raw = int(p.read_text(encoding="utf-8").strip())
                return round(raw / 1000.0, 1) if raw > 200 else round(float(raw), 1)
            except Exception:
                pass
    return None


def _read_disk(path: str = "/") -> Dict[str, Any]:
    try:
        usage = shutil.disk_usage(path)
        total_gb = round(usage.total / (1024**3), 1)
        used_gb = round(usage.used / (1024**3), 1)
        pct = round((usage.used / usage.total) * 100.0, 1) if usage.total > 0 else 0.0
        return {"total_gb": total_gb, "used_gb": used_gb, "percent": pct}
    except Exception:
        return {"total_gb": None, "used_gb": None, "percent": None}


def _read_os_pretty_name() -> str:
    os_release = Path("/etc/os-release")
    if os_release.exists():
        try:
            for line in os_release.read_text(encoding="utf-8").splitlines():
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
        except Exception:
            pass
    return f"{platform.system()} {platform.release()}"


def _read_device_model() -> str:
    model_file = Path("/proc/device-tree/model")
    if model_file.exists():
        try:
            return model_file.read_text(encoding="utf-8", errors="ignore").replace("\x00", "").strip()
        except Exception:
            pass
    return f"Linux Host ({platform.machine()})"


def _read_uptime_seconds() -> int:
    up = Path("/proc/uptime")
    if up.exists():
        try:
            return int(float(up.read_text(encoding="utf-8").split()[0]))
        except Exception:
            pass
    return 0


def _read_lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def _read_selinux_enforcing() -> bool:
    enforce = Path("/sys/fs/selinux/enforce")
    if enforce.exists():
        try:
            return enforce.read_text(encoding="utf-8").strip() == "1"
        except Exception:
            pass
    return False


def _read_unprivileged_port_start() -> int:
    p = Path("/proc/sys/net/ipv4/ip_unprivileged_port_start")
    if p.exists():
        try:
            return int(p.read_text(encoding="utf-8").strip())
        except Exception:
            pass
    return 1024


def get_host_tailscale_status() -> Dict[str, Any]:
    """Check if native host tailscale CLI is installed and connected."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return {"installed": False, "connected": False, "ip": None, "hostname": None}
    try:
        proc = subprocess.run(
            [ts_bin, "ip", "-4"],
            capture_output=True,
            text=True,
            timeout=3,
            shell=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            ip = proc.stdout.strip().splitlines()[0]
            return {
                "installed": True,
                "connected": True,
                "ip": ip,
                "hostname": socket.gethostname(),
            }
        return {"installed": True, "connected": False, "ip": None, "hostname": socket.gethostname()}
    except Exception:
        return {"installed": True, "connected": False, "ip": None, "hostname": None}


def collect_system_metrics() -> Dict[str, Any]:
    temp = _read_temperature_c()
    return {
        "hostname": socket.gethostname(),
        "model": _read_device_model(),
        "os": _read_os_pretty_name(),
        "arch": platform.machine(),
        "is_root": hasattr(os, "geteuid") and os.geteuid() == 0,
        "unprivileged_port_start": _read_unprivileged_port_start(),
        "selinux_enforcing": _read_selinux_enforcing(),
        "lan_ip": _read_lan_ip(),
        "uptime_seconds": _read_uptime_seconds(),
        "cpu_percent": _read_cpu_percent(),
        "memory": _read_memory(),
        "disk": _read_disk("/"),
        "temperature_c": temp,
        "tailscale_host": get_host_tailscale_status(),
    }
