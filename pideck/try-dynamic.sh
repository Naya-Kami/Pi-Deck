#!/bin/sh
# Explicit local, separate-data-dir trial; never touches the main dashboard.
set -eu
cd "$(dirname "$0")"
case "$#" in 1) ;; *) echo "使い方: sh pideck/try-dynamic.sh python|node|php" >&2; exit 2;; esac
case "$1" in python|node|php) ;; *) echo "python / node / php を選んでください。" >&2; exit 2;; esac
data="$HOME/.pideck-samples"
python3 dynamic_samples.py --prepare "$1"
python3 server.py --data-dir "$data" --init-password
printf '%s\n' "http://127.0.0.1:8091/ → アプリを追加 → $1 を選択 → 起動"
exec python3 -u server.py --host 127.0.0.1 --port 8091 --data-dir "$data" --dynamic-samples
