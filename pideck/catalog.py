#!/usr/bin/env python3
"""
PiDeck Verified Official App Catalog.
Every image is strictly pinned to an official Docker Library or verified upstream
organization registry (Docker Hub / GHCR) with ARM64 (Raspberry Pi 4B/5) support.
Default host ports are all >= 1024 so Rootless Podman (Fedora 45 default) works
out of the box without requiring root privileges.
"""

from typing import Any, Dict, List, Optional

TRUSTED_REGISTRIES = (
    "docker.io/library/",
    "docker.io/tailscale/",
    "docker.io/jc21/",
    "docker.io/adguard/",
    "docker.io/louislam/",
    "docker.io/jellyfin/",
    "ghcr.io/wg-easy/",
    "ghcr.io/gethomepage/",
    "lscr.io/linuxserver/",
)

APP_CATALOG: List[Dict[str, Any]] = [
    {
        "id": "nginx",
        "setup_hint": "起動後に「ページを開く」を押すと、最初の Web ページが表示されます。ホームの「ZIP で更新」で自分のサイトに差し替えられます。",
        "name": "Nginx Web Server",
        "category": "web",
        "category_label": "Webサーバー",
        "tagline": "軽量・高速な定番HTTP/静的サイトWebサーバー",
        "description": "HTML/CSS/JSサイトやリバースプロキシを省メモリで高速配信。Raspberry Pi 4Bでも複数同時稼働が可能です。",
        "image": "docker.io/library/nginx:alpine",
        "publisher": "Docker Official Image (NGINX)",
        "source_url": "https://hub.docker.com/_/nginx",
        "default_port": 8080,
        "container_port": 80,
        "protocol": "http",
        "icon": "globe",
        "accent": "#34C759",
        "volumes": [{"host": "html", "container": "/usr/share/nginx/html"}],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "editable_web_sub": "html",
        "notes": "ホームの「ZIP で更新」からサイトのファイルをまとめて差し替えられます。",
    },
    {
        "id": "caddy",
        "setup_hint": "この本体で Web サイトを公開します。起動したら「ページを開く」で表示を確認できます。",
        "name": "Caddy Web Server",
        "category": "web",
        "category_label": "Webサーバー",
        "tagline": "自動HTTPS対応のモダンWebサーバー＆リバースプロキシ",
        "description": "Let's Encryptによる自動SSL証明書発行に対応。複数のWebアプリをドメインごとに安全に振り分けられます。",
        "image": "docker.io/library/caddy:alpine",
        "publisher": "Docker Official Image (Caddy)",
        "source_url": "https://hub.docker.com/_/caddy",
        "default_port": 8081,
        "container_port": 80,
        "protocol": "http",
        "icon": "shield-globe",
        "accent": "#007AFF",
        "volumes": [
            {"host": "site", "container": "/usr/share/caddy"},
            {"host": "data", "container": "/data"},
            {"host": "config", "container": "/config"},
        ],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "editable_web_sub": "site",
        "notes": "ルートレスPodmanでも動作するよう既定ポートは8081です。自動HTTPS利用時は80/443を割り当ててください。",
    },
    {
        "id": "nginx-proxy-manager",
        "setup_hint": "複数のサイトにそれぞれのアドレスを割り当てます。起動後に管理画面を開いて、接続先を登録してください。",
        "name": "Nginx Proxy Manager",
        "category": "web",
        "category_label": "Webサーバー",
        "tagline": "GUIで簡単に設定できるリバースプロキシ＆SSL管理",
        "description": "設定ファイルを直接書かずに、ブラウザ上から複数Webサーバーの振り分け・無料SSL証明書・アクセス制限を管理できます。",
        "image": "docker.io/jc21/nginx-proxy-manager:latest",
        "publisher": "NginxProxyManager Official (GitHub)",
        "source_url": "https://github.com/NginxProxyManager/nginx-proxy-manager",
        "default_port": 8181,
        "container_port": 81,
        "extra_ports": [{"host": 8088, "container": 80}, {"host": 8443, "container": 443}],
        "protocol": "http",
        "icon": "layers",
        "accent": "#FF9500",
        "volumes": [
            {"host": "data", "container": "/data"},
            {"host": "letsencrypt", "container": "/etc/letsencrypt"},
        ],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "notes": "Fedora 45のRootless Podmanでもそのまま起動できるよう、管理UIは既定でポート8181（コンテナ内81）に割り当てています。",
    },
    {
        "id": "tailscale",
        "setup_hint": "自宅の機器をつなぐためのアプリです。起動後、「VPN・Tailscale」からアカウントにログインしてください。",
        "name": "Tailscale",
        "category": "vpn",
        "category_label": "VPN・リモート",
        "tagline": "ポート開放不要のゼロ設定メッシュVPN",
        "description": "WireGuardベースの安全なメッシュVPN。外出先のiPhoneやPCから自宅のRaspberry Piへ安全に直接アクセスできます。",
        "image": "docker.io/tailscale/tailscale:stable",
        "publisher": "Tailscale Inc. (Official)",
        "source_url": "https://hub.docker.com/r/tailscale/tailscale",
        "default_port": 0,
        "container_port": 0,
        "protocol": "vpn",
        "icon": "network",
        "accent": "#5856D6",
        "volumes": [{"host": "state", "container": "/var/lib/tailscale"}],
        "env": {
            "TS_STATE_DIR": "/var/lib/tailscale",
            "TS_HOSTNAME": "pideck-rpi",
            "TS_AUTHKEY": "",
        },
        "env_hints": {
            "TS_AUTHKEY": "Tailscale管理コンソールで発行した Auth Key (tskey-auth-...) を入力",
            "TS_HOSTNAME": "Tailnet上に表示されるマシン名",
        },
        "cap_add": ["NET_ADMIN", "NET_RAW"],
        "devices": ["/dev/net/tun:/dev/net/tun"],
        "network_mode": "host",
        "arm64_verified": True,
        "notes": "ルーターのポート開放は不要です。Auth Keyを設定して起動するだけでTailnetに参加します。",
    },
    {
        "id": "wg-easy",
        "setup_hint": "スマホを自宅のネットワークに接続できます。自宅の接続先を確認してください。外出先から使うには、ルーターで UDP 51820 番の転送も設定します。",
        "name": "WireGuard Easy",
        "category": "vpn",
        "category_label": "VPN・リモート",
        "tagline": "QRコードでスマホ接続できるWireGuard VPNサーバー",
        "description": "高速なWireGuard VPNと分かりやすい管理Web UIを一体化。スマホやPC用の接続QRコードをワンクリックで発行できます。",
        "image": "ghcr.io/wg-easy/wg-easy:15",
        "publisher": "wg-easy Official (GHCR / GitHub)",
        "source_url": "https://github.com/wg-easy/wg-easy",
        "default_port": 51821,
        "container_port": 51821,
        "extra_ports": [{"host": 51820, "container": 51820, "proto": "udp"}],
        "protocol": "http",
        "icon": "lock",
        "accent": "#FF3B30",
        "volumes": [{"host": "config", "container": "/etc/wireguard"}],
        "env": {
            "WG_HOST": "",
            "INIT_ENABLED": "true",
        },
        "env_hints": {
            "WG_HOST": "自宅のグローバルIPまたはDDNSドメイン（例: home.example.com）",
        },
        "cap_add": ["NET_ADMIN", "SYS_MODULE"],
        "sysctls": {
            "net.ipv4.conf.all.src_valid_mark": "1",
            "net.ipv4.ip_forward": "1",
        },
        "network_mode": "bridge",
        "arm64_verified": True,
        "notes": "外部から接続するにはルーターでUDP 51820番ポートの転送が必要です。",
    },
    {
        "id": "adguard-home",
        "setup_hint": "自宅で広告や追跡用の通信を減らすアプリです。起動したら「ページを開く」で初回設定に進んでください。",
        "name": "AdGuard Home",
        "category": "network",
        "category_label": "ネットワーク",
        "tagline": "家中の広告・トラッカーをブロックするDNSサーバー",
        "description": "Raspberry Piを自宅用DNSサーバー化し、スマホ・PC・テレビの広告や危険なドメインをネットワーク全体でブロックします。",
        "image": "docker.io/adguard/adguardhome:latest",
        "publisher": "AdGuard Team (Official)",
        "source_url": "https://hub.docker.com/r/adguard/adguardhome",
        "default_port": 3000,
        "container_port": 3000,
        "extra_ports": [
            {"host": 5353, "container": 53, "proto": "tcp"},
            {"host": 5353, "container": 53, "proto": "udp"},
        ],
        "protocol": "http",
        "icon": "shield-check",
        "accent": "#30B0C7",
        "volumes": [
            {"host": "work", "container": "/opt/adguardhome/work"},
            {"host": "conf", "container": "/opt/adguardhome/conf"},
        ],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "notes": "初期セットアップ画面はポート3000で開きます。systemd-resolvedやRootless制限との衝突を避けるため既定DNSポートは5353です。",
    },
    {
        "id": "uptime-kuma",
        "setup_hint": "サイトが開けるかを定期的に確認します。起動後に管理画面を開き、確認したいサイトを登録してください。",
        "name": "Uptime Kuma",
        "category": "monitor",
        "category_label": "監視・運用",
        "tagline": "美しいリアルタイム稼働監視ダッシュボード",
        "description": "稼働中のWebサーバーやVPN、自宅ルーターの死活監視を行い、ダウン時に通知する軽量モニタリングツールです。",
        "image": "docker.io/louislam/uptime-kuma:2",
        "publisher": "Louis Lam (Official GitHub)",
        "source_url": "https://github.com/louislam/uptime-kuma",
        "default_port": 3001,
        "container_port": 3001,
        "protocol": "http",
        "icon": "activity",
        "accent": "#34C759",
        "volumes": [{"host": "data", "container": "/app/data"}],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "notes": "SQLite内蔵のため追加DBなしで動作します。",
    },
    {
        "id": "nextcloud",
        "setup_hint": "ファイルを保存・共有できます。初回は管理画面を開いて、管理者アカウントを作成してください。",
        "name": "Nextcloud",
        "category": "cloud",
        "category_label": "クラウド・メディア",
        "tagline": "自宅に作るプライベートiCloud（ファイル・写真・カレンダー）",
        "description": "ファイル同期・写真バックアップ・メモ共有を完全に自分のRaspberry Pi内で完結できるオープンソースのクラウドです。",
        "image": "docker.io/library/nextcloud:stable",
        "publisher": "Docker Official Image (Nextcloud)",
        "source_url": "https://hub.docker.com/_/nextcloud",
        "default_port": 8082,
        "container_port": 80,
        "protocol": "http",
        "icon": "cloud",
        "accent": "#0A84FF",
        "volumes": [{"host": "html", "container": "/var/www/html"}],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "notes": "初回アクセス時に管理者アカウントを作成します。外付けSSDをデータ保存先にするのがおすすめです。",
    },
    {
        "id": "jellyfin",
        "setup_hint": "自分の動画や音楽をまとめて再生できます。起動したら管理画面でアカウントとライブラリを設定してください。",
        "name": "Jellyfin",
        "category": "cloud",
        "category_label": "クラウド・メディア",
        "tagline": "完全無料の自宅動画・音楽ストリーミングサーバー",
        "description": "手元の動画や音楽ライブラリを、iPhone・iPad・PC・テレビへ綺麗に整理してストリーミング再生できます。",
        "image": "docker.io/jellyfin/jellyfin:latest",
        "publisher": "Jellyfin Official (Docker Hub / GHCR)",
        "source_url": "https://jellyfin.org/docs/general/installation/container/",
        "default_port": 8096,
        "container_port": 8096,
        "protocol": "http",
        "icon": "play",
        "accent": "#AF52DE",
        "volumes": [
            {"host": "config", "container": "/config"},
            {"host": "cache", "container": "/cache"},
            {"host": "media", "container": "/media"},
        ],
        "env": {},
        "cap_add": [],
        "network_mode": "bridge",
        "arm64_verified": True,
        "notes": "media フォルダに動画や音楽を配置するとライブラリに自動反映されます。",
    },
]


def get_catalog() -> List[Dict[str, Any]]:
    return APP_CATALOG


def get_app_template(app_id: Optional[str]) -> Optional[Dict[str, Any]]:
    if not app_id:
        return None
    for app in APP_CATALOG:
        if app["id"] == app_id:
            return app
    return None


def is_trusted_image(image: str) -> bool:
    normalized = image.strip()
    if not normalized:
        return False
    if "/" not in normalized:
        normalized = f"docker.io/library/{normalized}"
    elif normalized.count("/") == 1 and "." not in normalized.split("/")[0]:
        normalized = f"docker.io/{normalized}"
    return any(normalized.startswith(prefix) for prefix in TRUSTED_REGISTRIES)
