#!/usr/bin/env python3
"""Fetch the pinned Uptime Kuma image and the verified Trixie APT packages."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen
from zipfile import ZipFile

from package_release import REPO, checksum

KUMA = "registry-1.docker.io/louislam/uptime-kuma@sha256:40531fec1d263ba23e07325de2fe32a21a9631e058e2393de9afd5f92a0dacc7"


def fetch_kuma(crane: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "upstream.tar"
        subprocess.run([str(crane), "pull", "--platform", "linux/arm64", KUMA, str(source)], check=True)
        with tarfile.open(source) as archive, tarfile.open(target, "w") as out:
            manifest = json.load(archive.extractfile("manifest.json"))
            image = manifest[0]
            config = image["Config"]
            image["Config"] = config.removeprefix("sha256:") + ".json"
            image["RepoTags"] = ["docker.io/louislam/uptime-kuma:2"]
            for member in archive:
                if member.name in ("manifest.json", "repositories"):
                    continue
                contents = archive.extractfile(member)
                if member.name == config:
                    member.name = image["Config"]
                out.addfile(member, contents)
            data = json.dumps(manifest).encode()
            index = tarfile.TarInfo("manifest.json")
            index.size = len(data)
            out.addfile(index, io.BytesIO(data))


def fetch_packages(target: Path) -> None:
    target.mkdir(exist_ok=True)
    records = json.loads((REPO / "tools/trixie-arm64-packages.json").read_text())

    def fetch(entry):
        path = target / entry["file"]
        if path.is_file() and checksum(path) == entry["sha256"]:
            return
        temp = path.with_suffix(".part")
        try:
            with urlopen(entry["url"], timeout=60) as remote, temp.open("wb") as out:
                shutil.copyfileobj(remote, out)
            if checksum(temp) != entry["sha256"]:
                raise ValueError(f"Checksum mismatch: {path.name}")
            temp.replace(path)
        except Exception:
            temp.unlink(missing_ok=True)
            raise

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, records))
    index = subprocess.check_output(["dpkg-scanpackages", "-m", ".", "/dev/null"], cwd=target)
    (target / "Packages.gz").write_bytes(gzip.compress(index, mtime=0))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--crane", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    # The tracked archive is a cache of two image tars, never an app/release input.
    with ZipFile(REPO / "pideck-rpi-server.zip") as standard:
        images = json.loads(standard.read("pideck/release-manifest.json"))["images"]
        for name in ("nginx", "tailscale"):
            target = args.output / f"{name}-arm64.tar"
            with standard.open(f"pideck/offline/{target.name}") as source, target.open("wb") as out:
                shutil.copyfileobj(source, out)
            if (images[name]["file"] != f"offline/{target.name}"
                    or checksum(target) != images[name]["sha256"]):
                raise ValueError(f"Cached image checksum mismatch: {target.name}")
    fetch_packages(args.output / "apt")
    fetch_kuma(args.crane.resolve(), args.output / "uptime-kuma-arm64.tar")


if __name__ == "__main__":
    main()
