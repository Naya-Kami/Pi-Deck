"""TLS identity for the LAN dashboard. The private key stays outside app volumes."""
import os
import re
import socket
import ssl
import subprocess
import tempfile
from ipaddress import ip_address
from pathlib import Path

from metrics import get_host_tailscale_status, _read_lan_ip


def _generate_identity(target: Path, bind_address: str) -> None:
    hostname = socket.gethostname().split(".")[0]
    names = {"DNS:localhost", "IP:127.0.0.1"}
    if re.fullmatch(r"[A-Za-z0-9-]{1,63}", hostname):
        names.update((f"DNS:{hostname}", f"DNS:{hostname}.local"))
    for value in (bind_address, _read_lan_ip(), get_host_tailscale_status().get("ip")):
        if value:
            address = ip_address(value)
            if not address.is_unspecified:
                names.add(f"IP:{address}")

    # Publish the certificate and its key together, only after generation succeeds.
    with tempfile.TemporaryDirectory(dir=target.parent) as staging:
        identity = Path(staging) / "identity"
        identity.mkdir(mode=0o700)
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:3072", "-nodes", "-sha256",
            "-days", "365", "-subj", "/CN=PiDeck dashboard",
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "extendedKeyUsage=serverAuth",
            "-addext", "subjectAltName=" + ",".join(sorted(names)),
            "-keyout", str(identity / "server.key"), "-out", str(identity / "server.crt"),
        ], check=True, capture_output=True, timeout=90)
        (identity / "server.key").chmod(0o600)
        identity.rename(target)


def dashboard_tls(data_dir: Path, bind_address: str) -> ssl.SSLContext | None:
    cert = os.environ.get("PIDECK_TLS_CERT")
    key = os.environ.get("PIDECK_TLS_KEY")
    if bool(cert) != bool(key):
        raise RuntimeError("PIDECK_TLS_CERT と PIDECK_TLS_KEY は両方指定してください。")
    if not cert and ip_address(bind_address).is_loopback:
        return None
    try:
        if not cert:
            target = data_dir / "tls"
            if not target.exists():
                _generate_identity(target, bind_address)
            cert, key = target / "server.crt", target / "server.key"
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(cert, key)
        return context
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise RuntimeError("管理用 HTTPS を開始できません。OpenSSL と証明書・秘密鍵を確認してください。") from exc
