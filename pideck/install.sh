#!/usr/bin/env bash
# PiDeck Safe Local Installer v1.2 (Fedora 45 ARM64 / Raspberry Pi OS / Ubuntu)
# - Zero curl|bash remote execution
# - Installs Podman (Fedora + podman-restart.service) or Docker (Debian/RPi OS)
# - Registers user-level systemd service with linger enabled for reboot persistence

set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${PIDECK_PORT:-8090}"
if [[ ! "${PORT}" =~ ^[0-9]+$ ]] || (( 10#${PORT} < 1 || 10#${PORT} > 65535 )); then
  echo "[PiDeck] ポート番号は 1〜65535 の整数で指定してください: ${PORT}" >&2
  exit 1
fi
PORT="$((10#${PORT}))"
DATA_DIR="${PIDECK_DATA_DIR:-$HOME/.pideck}"

echo "=============================================="
echo "  PiDeck インストーラー v1.2 (Raspberry Pi)"
echo "=============================================="
echo "インストール元: ${APP_DIR}"
echo "データ保存先  : ${DATA_DIR}"
echo "待受ポート    : ${PORT}"
echo ""

echo "[1/4] 配布ファイルを確認中..."
bash "${APP_DIR}/check-release.sh"

OS_ID="unknown"
if [[ -f /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
  OS_ID="${ID:-unknown}"
fi

echo "[2/4] OS (${OS_ID}) とコンテナランタイムを確認中..."
if command -v podman >/dev/null 2>&1; then
  echo "  -> Podman が検出されました（そのまま利用します）。"
elif command -v docker >/dev/null 2>&1; then
  echo "  -> Docker が検出されました（そのまま利用します）。"
else
  if [[ "${OS_ID}" == "fedora" || "${OS_ID}" == "rocky" || "${OS_ID}" == "almalinux" ]]; then
    echo "  -> Fedora/RHEL系を検出: Podman を公式リポジトリから導入します。"
    sudo dnf install -y podman
  elif [[ "${OS_ID}" == "debian" || "${OS_ID}" == "ubuntu" || "${OS_ID}" == "raspbian" ]]; then
    echo "  -> Debian/Raspberry Pi OS系を検出: Docker を公式リポジトリから導入します。"
    sudo apt-get update
    sudo apt-get install -y docker.io
    sudo systemctl enable --now docker
    sudo usermod -aG docker "${USER}" || true
  else
    echo "  -> 未対応OSです。Podman または Docker を手動でインストールしてください。"
  fi
fi

if ! command -v openssl >/dev/null 2>&1; then
  if command -v apt-get >/dev/null 2>&1; then
    sudo apt-get update && sudo apt-get install -y openssl
  else
    sudo dnf install -y openssl
  fi
fi

# Ensure rootless Podman containers auto-restart after Raspberry Pi reboot on Fedora
if command -v podman >/dev/null 2>&1; then
  systemctl --user enable --now podman-restart.service 2>/dev/null || true
fi

echo "[3/4] ファイアウォール設定を確認中..."
if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld; then
  sudo firewall-cmd --add-port="${PORT}/tcp" --permanent
  sudo firewall-cmd --reload
  echo "  -> firewalld でポート ${PORT}/tcp を許可しました。"
else
  echo "  -> firewalld は無効のためスキップしました。"
fi

echo "[4/4] 自動起動サービス (systemd --user) を登録中..."
mkdir -p "${HOME}/.config/systemd/user" "${DATA_DIR}"
chmod 0700 "${DATA_DIR}"
cat <<EOF > "${HOME}/.config/systemd/user/pideck.service"
[Unit]
Description=PiDeck Raspberry Pi Server Manager
After=network-online.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
ExecStartPre=/bin/bash "${APP_DIR}/check-release.sh"
ExecStart=/usr/bin/python3 "${APP_DIR}/server.py" --host 0.0.0.0 --port ${PORT} --data-dir "${DATA_DIR}"
TimeoutStartSec=600
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now pideck.service
loginctl enable-linger "${USER}" 2>/dev/null || true

if [[ ! -f "${DATA_DIR}/auth.json" ]]; then
  if [[ -t 0 ]]; then
    echo "[PiDeck] 初回ログイン用のパスワードを設定します..."
    python3 "${APP_DIR}/server.py" --init-password --data-dir "${DATA_DIR}" || true
  else
    echo "  初回パスワード設定: python3 \"${APP_DIR}/server.py\" --init-password --data-dir \"${DATA_DIR}\""
  fi
fi

LAN_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo ""
echo "=============================================="
echo "  インストールが完了しました！"
echo "  ブラウザで開く: https://${LAN_IP:-localhost}:${PORT}"
echo "=============================================="
