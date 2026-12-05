#!/usr/bin/env bash
set -euo pipefail
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT="https://github.com/Naya-Kami/Pi-Deck"

if [[ ! -f "${APP_DIR}/readiness.py" ]]; then
  echo "pideck/readiness.py が不足しています。配布 ZIP をもう一度展開してください。 ${PROJECT}" >&2
  exit 1
fi
if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "Python 3.10 以降が必要です。導入手順 ${PROJECT}" >&2
  exit 1
fi
if ! python3 "${APP_DIR}/readiness.py" --files; then
  echo "配布ファイルの確認に失敗しました。復旧手順 ${PROJECT}" >&2
  exit 1
fi
