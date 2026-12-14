#!/usr/bin/env python3
"""Build the standard ZIP or the full Raspberry Pi OS Trixie ARM64 ZIP."""

import argparse
import hashlib
import json
import tarfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

REPO = Path(__file__).resolve().parents[1]
APP = REPO / "pideck"
IMAGE_TAGS = {
    "nginx": "docker.io/library/nginx:alpine",
    "tailscale": "docker.io/tailscale/tailscale:stable",
    "uptime-kuma": "docker.io/louislam/uptime-kuma:2",
}


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def check_image(path: Path, image: str) -> None:
    with tarfile.open(path) as archive:
        records = json.load(archive.extractfile("manifest.json"))
        if len(records) != 1 or image not in records[0]["RepoTags"]:
            raise ValueError(f"{path} is missing {image}")
        config = json.load(archive.extractfile(records[0]["Config"]))
        if config["architecture"] != "arm64" or config["os"] != "linux":
            raise ValueError(f"{path} is not a Linux ARM64 image")


def source_files() -> dict[str, Path]:
    return {
        file.relative_to(APP).as_posix(): file
        for file in APP.rglob("*")
        if file.is_file() and "__pycache__" not in file.parts and "offline" not in file.relative_to(APP).parts
        and file.suffix != ".pyc" and file.name != "release-manifest.json"
    }


def package(assets: Path, output: Path, profile: str) -> None:
    if output.resolve() in (REPO / "pideck-rpi-server.zip", REPO / "pideck-desktop.deb"):
        raise ValueError("Choose a separate output directory instead of overwriting tracked assets")
    files = source_files()
    expected = {name: checksum(path) for name, path in sorted(files.items())}
    media = {}
    images = {}
    packages = {}
    for app, image in IMAGE_TAGS.items():
        if app == "uptime-kuma" and profile == "standard":
            continue
        filename = f"{app}-arm64.tar"
        path = assets / filename
        check_image(path, image)
        name = f"offline/{filename}"
        images[app] = {"image": image, "file": name, "sha256": checksum(path),
                       "size": path.stat().st_size, "arch": "arm64"}
        media[name] = path
    if profile == "offline":
        repository = assets / "apt"
        sources = sorted(repository.glob("*.deb"))
        if not sources or not all(any(file.name.startswith(package + "_") for file in sources)
                                   for package in ("docker.io", "docker-cli", "avahi-daemon", "openssl")):
            raise ValueError("docker.io, docker-cli, avahi-daemon and openssl are required for the offline edition")
        for path in [repository / "Packages.gz", *sources]:
            name = f"offline/apt/{path.name}"
            packages[name] = checksum(path)
            media[name] = path

    manifest = {"format": "pideck-release-v2", "profile": profile, "files": expected,
                "images": images, "packages": packages}
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as zip_file:
        for name, path in sorted(files.items()):
            zip_file.write(path, f"pideck/{name}")
        for name, path in media.items():
            zip_file.write(path, f"pideck/{name}", compress_type=ZIP_STORED)
        for name in ("README.md", "sd_setup_mac_linux.sh", "sd_setup_windows.bat"):
            zip_file.write(APP / name, name)
        for name in ("meta-data", "user-data"):
            zip_file.write(APP / "sd_card_boot" / name, name)
        for name in ("LICENSE", "install-pideck.sh"):
            zip_file.write(REPO / name, name)
        zip_file.write(REPO / "tools/zip_main.py", "__main__.py")
        zip_file.writestr("pideck/release-manifest.json", json.dumps(manifest, indent=2) + "\n")
    with ZipFile(output) as zip_file:
        damaged = zip_file.testzip()
        if damaged:
            raise ValueError(f"invalid ZIP entry: {damaged}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--profile", choices=("offline", "standard"), default="standard")
    args = parser.parse_args()
    package(args.assets, args.output, args.profile)


if __name__ == "__main__":
    main()
