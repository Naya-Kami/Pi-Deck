"""Check a PiDeck release and make bundled images available to the installer."""

import argparse
import hashlib
import json
import platform
import shutil
import struct
import subprocess
import sys
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent
PROJECT_URL = "https://github.com/Naya-Kami/Pi-Deck"
STANDARD_URL = f"{PROJECT_URL}/raw/refs/heads/main/pideck-rpi-server.zip"
OFFLINE_URL = f"{PROJECT_URL}/releases"
DOCKER_DOCS = "https://docs.docker.com/engine/install/raspberry-pi-os/"
DEFAULT_APPS = ("tailscale", "nginx", "uptime-kuma")


def local_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        return "arm64" if struct.calcsize("P") == 8 else "arm"
    if machine in ("x86_64", "amd64"):
        return "amd64"
    return "arm" if machine.startswith("arm") else machine


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _matches(path: Path, expected: str) -> bool:
    try:
        return path.is_file() and checksum(path) == expected
    except OSError:
        return False


def _relative_filename(value: str) -> bool:
    path = PurePosixPath(value)
    return bool(path.parts) and not path.is_absolute() and ".." not in path.parts


def _read_manifest(root: Path) -> dict:
    manifest = json.loads((root / "release-manifest.json").read_text(encoding="utf-8"))
    if manifest.get("format") not in ("pideck-release-v1", "pideck-release-v2") or not manifest["files"].get("server.py"):
        raise ValueError()
    files = manifest["files"]
    packages = manifest.get("packages", {})
    if manifest.get("profile") == "offline":
        if "offline/apt/Packages.gz" not in packages or set(DEFAULT_APPS) - manifest["images"].keys():
            raise ValueError()
    for entries in (files, packages):
        for name, expected in entries.items():
            if not _relative_filename(name) or not isinstance(expected, str):
                raise ValueError()
    for bundle in manifest["images"].values():
        if not _relative_filename(bundle["file"]) or not all(isinstance(bundle[key], str) for key in ("arch", "image", "sha256")):
            raise ValueError()
    return manifest


def check_files(root: Path = ROOT) -> tuple[list[dict], dict]:
    try:
        manifest = _read_manifest(root)
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return [{"name": "release-manifest.json", "ok": False, "detail": "配布ファイル一覧が見つからないか、読み取れません。", "url": PROJECT_URL}], {}

    url = OFFLINE_URL if manifest.get("profile") == "offline" else STANDARD_URL
    expected_files = dict(manifest["files"])
    expected_files.update({item["file"]: item["sha256"] for item in manifest["images"].values()})
    expected_files.update(manifest.get("packages", {}))
    checks = []
    for filename, expected in expected_files.items():
        ok = _matches(root / filename, expected)
        checks.append({"name": filename, "ok": ok,
                       "detail": "確認済み" if ok else "ファイルがないか、配布時の内容と異なります。",
                       "url": url})
    return checks, manifest.get("images", {})


def available_image(engine: str, image: str) -> bool:
    if engine not in ("docker", "podman"):
        return False
    try:
        result = subprocess.run([engine, "image", "inspect", "--format", "{{.Architecture}}", image],
                                capture_output=True, text=True, timeout=7)
        return result.returncode == 0 and result.stdout.strip() == local_arch()
    except (OSError, subprocess.TimeoutExpired):
        return False


def image_checks(engine: str, templates: list[dict], bundles: dict) -> list[dict]:
    checks = []
    for template in templates:
        image = template["image"]
        ok = available_image(engine, image)
        bundle = bundles.get(template["id"], {})
        bundled = bundle.get("arch") == local_arch()
        detail = "同梱イメージを優先して読み込みます。" if bundled else "必要になったときにコンテナランタイムが取得します。"
        checks.append({"name": template["name"], "ok": ok, "url": template["source_url"],
                       "detail": "使用可能" if ok else detail,
                       "command": f"{engine if engine in ('docker', 'podman') else 'docker'} pull {image}"})
    return checks


def load_bundled_image(engine: str, app_id: str, image: str, root: Path = ROOT) -> None:
    if engine not in ("docker", "podman") or available_image(engine, image):
        return
    try:
        manifest = _read_manifest(root)
        bundle = manifest["images"].get(app_id)
        if not bundle or bundle["arch"] != local_arch() or bundle["image"] != image:
            return
        archive = root / bundle["file"]
        if not _matches(archive, bundle["sha256"]):
            print(f"[PiDeck] {archive.name}: 再取得先 {OFFLINE_URL if manifest.get('profile') == 'offline' else STANDARD_URL}", flush=True)
            return
        result = subprocess.run([engine, "load", "-i", str(archive)], capture_output=True, text=True, timeout=900)
        if result.returncode == 0:
            print(f"[PiDeck] 同梱イメージを読み込みました: {image}", flush=True)
        else:
            print(f"[PiDeck] 同梱イメージを読み込めません。オンラインで取得を試みます: {image}", flush=True)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.TimeoutExpired):
        print(f"[PiDeck] 同梱イメージが利用できません。再取得先 {PROJECT_URL}", flush=True)


def report(engine: str, templates: list[dict], root: Path = ROOT) -> dict:
    files, bundles = check_files(root)
    verified = {item["name"] for item in files if item["ok"]}
    bundles = {app: bundle for app, bundle in bundles.items() if bundle["file"] in verified}
    usable = False
    if engine in ("docker", "podman"):
        try:
            usable = subprocess.run([engine, "info"], capture_output=True, timeout=7).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            pass
    if usable:
        engine_detail = f"{engine} を使えます。"
    elif shutil.which("docker"):
        engine_detail = "Docker はインストール済みです。PiDeck を起動したユーザーの端末で docker info を実行してください。サービス停止中なら sudo systemctl start docker で起動し、もう一度確認します。"
    elif shutil.which("podman"):
        engine_detail = "Podman はインストール済みです。PiDeck を起動したユーザーの端末で podman info を実行し、表示されたエラーを確認してください。"
    else:
        engine_detail = "アプリを動かすソフトが見つかりません。Raspberry Pi OS は「入手方法」から Docker の導入手順を開けます。Ubuntu・Debian・Fedora はソフトウェア管理から Podman を導入し、「必要ファイルを確認」をもう一度押してください。"
    runtime = [{"name": "Docker / Podman", "ok": usable, "url": DOCKER_DOCS,
                "detail": engine_detail}]
    if sys.platform == "linux":
        runtime.append({"name": "Avahi (.local)", "ok": bool(shutil.which("avahi-daemon")),
                        "url": PROJECT_URL, "detail": "Pi の名前で接続するために使用します。LAN IP でも接続できます。"})
    return {"files": files, "runtime": runtime, "images": image_checks(engine, templates, bundles),
            "repository": PROJECT_URL}


def verify_files(root: Path = ROOT, *, verbose: bool = False) -> bool:
    files, _ = check_files(root)
    failed = False
    for check in files:
        if verbose or not check["ok"]:
            print(f"{check['name']}  {check['detail']}")
        if not check["ok"]:
            failed = True
            print(f"同じ版の ZIP を入手し、空のフォルダへ展開してください。 {check['url']}")
    if failed:
        print(f"配布 ZIP の入手先 {PROJECT_URL}")
    return not failed


def main() -> None:
    parser = argparse.ArgumentParser(description="PiDeck 配布ファイルの確認")
    parser.add_argument("--files", action="store_true", help="配布ファイルを確認")
    parser.add_argument("--check-copy-space", type=Path, metavar="VOLUME", help="SD カードへのコピーに必要な空き容量を確認")
    args = parser.parse_args()
    if args.check_copy_space:
        target = args.check_copy_space / "pideck"
        needed = 0
        for source in ROOT.rglob("*"):
            if source.is_file():
                dest = target / source.relative_to(ROOT)
                previous = dest.stat().st_size if dest.is_file() else 0
                needed += max(0, source.stat().st_size - previous)
        if needed > shutil.disk_usage(args.check_copy_space).free:
            sys.exit("SD カードの空き容量が不足しています。ZIP を USB メモリか scp で Pi に渡してください。")
        if not args.files:
            return
    if not verify_files(verbose=True):
        sys.exit(1)


if __name__ == "__main__":
    main()
