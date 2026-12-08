#!/usr/bin/env bash
# PiDeck Universal First-Boot Installer v1.7 (Raspberry Pi OS / Ubuntu / Fedora 45 ARM64)
set -euo pipefail

PROJECT_URL="https://github.com/Naya-Kami/Pi-Deck"
LOG_FILE="/var/log/pideck-firstboot.log"
mkdir -p "$(dirname "${LOG_FILE}")" 2>/dev/null || true
exec > >(tee -a "${LOG_FILE}") 2>&1

SRC_DIR="${1:-}"
if [[ -z "${SRC_DIR}" ]]; then
  for candidate in /boot/firmware/pideck /boot/pideck /boot/efi/pideck "$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"; do
    if [[ -f "${candidate}/server.py" ]]; then
      SRC_DIR="${candidate}"
      break
    fi
  done
fi

if [[ -z "${SRC_DIR}" || ! -f "${SRC_DIR}/check-release.sh" ]]; then
  echo "[PiDeck] 配布ファイルが不足しています。入手先 ${PROJECT_URL}" >&2
  exit 1
fi

INSTALL_DIR="/opt/pideck"
DATA_DIR="/var/lib/pideck"
PORT="${PIDECK_PORT:-8090}"
if [[ ! "${PORT}" =~ ^[0-9]+$ ]] || (( 10#${PORT} < 1 || 10#${PORT} > 65535 )); then
  echo "[PiDeck] ポート番号は 1〜65535 の整数で指定してください: ${PORT}" >&2
  exit 1
fi
PORT="$((10#${PORT}))"
PREINSTALL_APPS="${PIDECK_PREINSTALL_APPS-tailscale,nginx,uptime-kuma}"
TS_HOSTNAME_VAL="${TS_HOSTNAME:-$(hostname -s)}"
TS_AUTHKEY_VAL="${TS_AUTHKEY:-}"
PIDECK_PASS_VAL="${PIDECK_PASSWORD:-}"

OS_ID="unknown"
if [[ -f /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
  OS_ID="${ID:-unknown}"
fi

if ! command -v python3 >/dev/null; then
  if [[ "${OS_ID}" == "debian" || "${OS_ID}" == "ubuntu" || "${OS_ID}" == "raspbian" ]]; then
    apt-get update && apt-get install -y python3 || true
  fi
  if ! command -v python3 >/dev/null; then
    echo "[PiDeck] Python 3 を導入してください。入手方法 ${PROJECT_URL}" >&2
    exit 1
  fi
fi
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "[PiDeck] Python 3.10 以降が必要です。Raspberry Pi OS を確認してください。 ${PROJECT_URL}" >&2
  exit 1
fi

echo "[PiDeck] 配布ファイルを確認中..."
bash "${SRC_DIR}/check-release.sh"

install_from_bundle() (
  apt_state="$(mktemp -d)"
  trap 'rm -rf -- "${apt_state}"' EXIT
  chmod 0755 "${apt_state}"
  mkdir -p "${apt_state}/lists/partial" "${apt_state}/archives/partial"
  uri="$(python3 -c 'from pathlib import Path; import sys; print(Path(sys.argv[1]).resolve().as_uri())' "$1")"
  shift
  printf 'deb [trusted=yes] %s ./\n' "${uri}" > "${apt_state}/sources.list"
  # Use only the repository checked against the release manifest.
  apt_opts=(
    -o "Dir::Etc::sourcelist=${apt_state}/sources.list"
    -o "Dir::Etc::sourceparts=-"
    -o "Dir::State::lists=${apt_state}/lists"
    -o "Dir::Cache::archives=${apt_state}/archives"
    -o "Dir::Cache::pkgcache="
    -o "Dir::Cache::srcpkgcache="
    -o "Acquire::Languages=none"
  )
  apt-get "${apt_opts[@]}" update &&
    apt-get "${apt_opts[@]}" --no-install-recommends --no-remove install -y "$@"
)

if [[ "${OS_ID}" == "fedora" || "${OS_ID}" == "rocky" || "${OS_ID}" == "almalinux" ]]; then
  command -v openssl >/dev/null 2>&1 || dnf install -y openssl
  command -v podman >/dev/null 2>&1 || dnf install -y podman
  dnf install -y avahi nss-mdns 2>/dev/null || true
  systemctl enable --now avahi-daemon 2>/dev/null || true
  systemctl enable --now podman-restart.service 2>/dev/null || true
elif [[ "${OS_ID}" == "debian" || "${OS_ID}" == "ubuntu" || "${OS_ID}" == "raspbian" ]]; then
  needed=()
  command -v openssl >/dev/null 2>&1 || needed+=(openssl)
  if ! command -v docker >/dev/null 2>&1; then
    needed+=(docker.io)
    if [[ "${VERSION_CODENAME:-}" == "trixie" ]]; then
      needed+=(docker-cli)
    fi
  elif [[ "${VERSION_CODENAME:-}" == "trixie" ]] && ! command -v dockerd >/dev/null 2>&1; then
    needed+=(docker.io)
  fi
  command -v avahi-daemon >/dev/null 2>&1 || needed+=(avahi-daemon)
  if (( ${#needed[@]} )); then
    repo="${SRC_DIR}/offline/apt"
    if [[ "${VERSION_CODENAME:-}" == "trixie" && "$(dpkg --print-architecture)" == "arm64" ]] &&
       python3 -c 'import json, sys; sys.exit(json.load(open(sys.argv[1])).get("profile") != "offline")' "${SRC_DIR}/release-manifest.json"; then
      if ! install_from_bundle "${repo}" "${needed[@]}"; then
        echo "[PiDeck] 同梱パッケージを導入できません。ログと Raspberry Pi OS の版を確認してください。 ${PROJECT_URL}"
      fi
    elif ! { apt-get update && apt-get install -y "${needed[@]}"; }; then
      echo "[PiDeck] Docker / Avahi の導入に失敗しました。設定の「必要ファイルを確認」から入手方法を確認できます。"
    fi
  fi
  systemctl enable --now docker avahi-daemon 2>/dev/null || true
fi

if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld; then
  firewall-cmd --add-port="${PORT}/tcp" --permanent || true
  firewall-cmd --add-service=mdns --permanent || true
  # Open firewall ports for pre-installed web/monitor apps automatically on Fedora
  [[ ",${PREINSTALL_APPS}," == *",nginx,"* ]] && firewall-cmd --add-port=8080/tcp --permanent || true
  [[ ",${PREINSTALL_APPS}," == *",caddy,"* ]] && firewall-cmd --add-port=8081/tcp --permanent || true
  [[ ",${PREINSTALL_APPS}," == *",uptime-kuma,"* ]] && firewall-cmd --add-port=3001/tcp --permanent || true
  [[ ",${PREINSTALL_APPS}," == *",adguard-home,"* ]] && firewall-cmd --add-port=3000/tcp --permanent || true
  [[ ",${PREINSTALL_APPS}," == *",wg-easy,"* ]] && firewall-cmd --add-port=51821/tcp --permanent && firewall-cmd --add-port=51820/udp --permanent || true
  firewall-cmd --reload || true
fi

if systemctl is-active --quiet pideck.service; then
  systemctl stop pideck.service
fi
mkdir -p "${INSTALL_DIR}" "${DATA_DIR}"
chmod 0700 "${DATA_DIR}"
if [[ "$(realpath "${SRC_DIR}")" != "${INSTALL_DIR}" ]]; then
  cp -a "${SRC_DIR}/." "${INSTALL_DIR}/"
fi
chown -R root:root "${INSTALL_DIR}"
chmod -R go-w "${INSTALL_DIR}"

if [[ -n "${PREINSTALL_APPS}" || -n "${PIDECK_PASS_VAL}" ]]; then
  if [[ -n "${PREINSTALL_APPS}" ]]; then
    echo "[PiDeck] 初期アプリ (${PREINSTALL_APPS}) を自動セットアップ中..."
  else
    echo "[PiDeck] 初回ログインパスワードを設定中..."
  fi
  TS_AUTHKEY="${TS_AUTHKEY_VAL}" \
  PIDECK_PASSWORD="${PIDECK_PASS_VAL}" \
  python3 "${INSTALL_DIR}/preinstall.py" \
    --data-dir "${DATA_DIR}" \
    --apps "${PREINSTALL_APPS}" \
    --port "${PORT}" \
    --ts-hostname "${TS_HOSTNAME_VAL}"
fi

cat <<SVC > /etc/systemd/system/pideck.service
[Unit]
Description=PiDeck Raspberry Pi Home Server Manager
After=network-online.target docker.service
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
ExecStartPre=/bin/bash -c 'if test -f "${INSTALL_DIR}/check-release.sh"; then exec /bin/bash "${INSTALL_DIR}/check-release.sh"; else echo "check-release.sh が不足しています。 ${PROJECT_URL}" >&2; exit 1; fi'
ExecStart=/usr/bin/python3 "${INSTALL_DIR}/server.py" --host 0.0.0.0 --port ${PORT} --data-dir "${DATA_DIR}"
TimeoutStartSec=600
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
SVC

systemctl daemon-reload
systemctl enable pideck.service
systemctl restart pideck.service

USER_DATA_FILE="$(dirname "${SRC_DIR%/}")/user-data"
if [[ "${SRC_DIR}" == /boot/* && -f "${USER_DATA_FILE}" ]]; then
  python3 - "${USER_DATA_FILE}" <<'PYEOF'
import re
import sys
from pathlib import Path

path = Path(sys.argv[1])
text = path.read_text(encoding="utf-8", errors="replace")
if "#cloud-config" in text and "pideck-firstboot.sh" in text:
    cleaned = re.sub(
        r"(?m)^([ \t]*(?:export[ \t]+)?(?:TS_AUTHKEY|PIDECK_PASSWORD)=).*$",
        r"\1''",
        text,
    )
    if cleaned != text:
        path.write_text(cleaned, encoding="utf-8")
PYEOF
fi

echo "[PiDeck] セットアップ完了。https://$(hostname -s).local:${PORT} でアクセスできます。(ログ: ${LOG_FILE})"
