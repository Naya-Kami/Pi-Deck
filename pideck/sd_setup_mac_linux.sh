#!/usr/bin/env bash
# PiDeck SDカード かんたん配置ツール (macOS / Linux)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "${SCRIPT_DIR}/pideck/server.py" ]]; then
  APP_SRC="${SCRIPT_DIR}/pideck"
else
  APP_SRC="${SCRIPT_DIR}"
fi

TARGET="${1:-}"
TSKEY="${2:-}"
if [[ "${TSKEY}" == *$'\n'* || "${TSKEY}" == *$'\r'* ]]; then
  echo "[エラー] Tailscale Auth Key に改行を含めることはできません。" >&2
  exit 1
fi
TSKEY_QUOTED="'${TSKEY//\'/\'\\\'\'}'"

if [[ -z "${TARGET}" ]]; then
  echo "使い方: bash sd_setup_mac_linux.sh <SDカードのブートマウント先> [任意: Tailscale Auth Key]"
  echo "例 (macOS): bash sd_setup_mac_linux.sh /Volumes/bootfs tskey-auth-..."
  echo "例 (Linux): bash sd_setup_mac_linux.sh /run/media/$USER/bootfs"
  exit 1
fi
if [[ ! -d "${TARGET}" ]]; then
  echo "[エラー] パス ${TARGET} が見つかりません。" >&2
  exit 1
fi

echo "[1/3] 配布ファイルを確認中..."
if [[ ! -f "${APP_SRC}/check-release.sh" ]]; then
  echo "check-release.sh が不足しています。配布 ZIP の再取得先 https://github.com/Naya-Kami/Pi-Deck" >&2
  exit 1
fi
bash "${APP_SRC}/check-release.sh"
python3 "${APP_SRC}/readiness.py" --check-copy-space "${TARGET}"
echo "  -> OK"

echo "[2/3] PiDeck 本体を ${TARGET}/pideck へコピー中..."
mkdir -p "${TARGET}/pideck"
cp -R "${APP_SRC}/." "${TARGET}/pideck/"

echo "[3/3] 初回起動設定 (user-data / meta-data) を配置中..."
if [[ -e "${TARGET}/user-data" ]]; then
  sync 2>/dev/null || true
  echo "既存の user-data を使います。Pi を起動して SSH で接続し、次のコマンドを実行してください。"
  echo "sudo bash /boot/firmware/pideck/sd_card_boot/pideck-firstboot.sh"
  exit 0
fi
if [[ ! -e "${TARGET}/meta-data" ]]; then
  cp "${APP_SRC}/sd_card_boot/meta-data" "${TARGET}/meta-data"
fi
cat <<UD > "${TARGET}/user-data"
#cloud-config
hostname: pideck
manage_etc_hosts: true
runcmd:
  - |
    set -eu
    export PIDECK_PORT=8090
    export PIDECK_PREINSTALL_APPS="tailscale,nginx,uptime-kuma"
    export TS_HOSTNAME="pideck"
    export TS_AUTHKEY=${TSKEY_QUOTED}
    for candidate in /boot/firmware/pideck /boot/pideck /boot/efi/pideck; do
      if [ -f "\${candidate}/sd_card_boot/pideck-firstboot.sh" ]; then
        bash "\${candidate}/sd_card_boot/pideck-firstboot.sh" "\${candidate}"
        exit 0
      fi
    done
    echo 'PiDeck の配布ファイルが見つかりません。 https://github.com/Naya-Kami/Pi-Deck' >&2
    exit 1
UD

sync 2>/dev/null || true
echo "完了しました！SDカードを安全に取り外して Raspberry Pi を起動し、インストール後に https://pideck.local:8090 を開いてください。"
