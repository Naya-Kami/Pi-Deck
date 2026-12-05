#!/usr/bin/env bash
# Run on Raspberry Pi OS from the extracted distribution.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="https://github.com/Naya-Kami/Pi-Deck"

for required in pideck/check-release.sh pideck/sd_card_boot/pideck-firstboot.sh; do
  if [[ ! -f "${ROOT}/${required}" ]]; then
    echo "${required} が不足しています。ZIP をもう一度展開してください。 ${PROJECT}" >&2
    exit 1
  fi
done

if [[ "${1:-}" == "--check" ]]; then
  exec bash "${ROOT}/pideck/check-release.sh"
fi

if [[ "${EUID}" != 0 ]]; then
  echo "Pi で sudo bash install-pideck.sh を実行してください。" >&2
  exit 1
fi

if [[ "${1:-}" == "--restore" ]]; then
  export PIDECK_PREINSTALL_APPS=""
elif [[ -n "${1:-}" ]]; then
  echo "使い方: sudo bash install-pideck.sh [--restore] または bash install-pideck.sh --check" >&2
  exit 1
fi

bash "${ROOT}/pideck/sd_card_boot/pideck-firstboot.sh" "${ROOT}/pideck"
if [[ -t 0 ]]; then
  python3 /opt/pideck/server.py --init-password --data-dir /var/lib/pideck
fi
