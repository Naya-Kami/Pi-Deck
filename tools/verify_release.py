#!/usr/bin/env python3
"""Require all PiDeck outputs to contain this checkout, not just self-consistent files."""

import argparse
import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

from package_release import APP, REPO, checksum, source_files


def desktop_runtime() -> list[str]:
    return sorted(name for name in source_files()
                  if name.startswith("static/") or ("/" not in name and name.endswith(".py")))


def check_zip(archive: ZipFile, profile: str) -> str:
    if len(set(archive.namelist())) != len(archive.namelist()):
        raise ValueError(f"{profile}: duplicate ZIP entry")
    raw = archive.read("pideck/release-manifest.json")
    manifest = json.loads(raw)
    if manifest.get("format") != "pideck-release-v2" or manifest.get("profile") != profile:
        raise ValueError(f"Expected a {profile} ZIP")
    files = source_files()
    if set(manifest["files"]) != set(files):
        raise ValueError(f"{profile}: source inventory differs from checkout")
    expected_entries = {"pideck/" + name for name in files}
    actual_entries = {name for name in archive.namelist()
                      if name.startswith("pideck/") and not name.startswith("pideck/offline/")
                      and name != "pideck/release-manifest.json"}
    if actual_entries != expected_entries:
        raise ValueError(f"{profile}: extra or missing application file")
    for name, source in files.items():
        actual = hashlib.sha256(archive.read("pideck/" + name)).hexdigest()
        if actual != manifest["files"][name] or actual != checksum(source):
            raise ValueError(f"{profile}: source mismatch: {name}")
    for name, source in {"__main__.py": REPO / "tools/zip_main.py",
                         "install-pideck.sh": REPO / "install-pideck.sh",
                         "LICENSE": REPO / "LICENSE",
                         "README.md": APP / "README.md",
                         "sd_setup_mac_linux.sh": APP / "sd_setup_mac_linux.sh",
                         "sd_setup_windows.bat": APP / "sd_setup_windows.bat",
                         "meta-data": APP / "sd_card_boot/meta-data",
                         "user-data": APP / "sd_card_boot/user-data"}.items():
        if archive.read(name) != source.read_bytes():
            raise ValueError(f"{profile}: entry point mismatch: {name}")
    return hashlib.sha256(raw).hexdigest()


def check_deb(package: Path, standard_digest: str) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["dpkg-deb", "--raw-extract", str(package), tmp], check=True)
        root = Path(tmp)
        app = root / "usr/share/pideck-desktop"
        desktop = REPO / "packaging/desktop"
        manifest = json.loads((app / "release-manifest.json").read_text())
        if (manifest.get("format") != "pideck-release-v1"
                or manifest.get("source_manifest_sha256") != standard_digest):
            raise ValueError("desktop: built from a different standard ZIP manifest")
        expected = {name: checksum(APP / name) for name in desktop_runtime()}
        expected["launcher.py"] = checksum(desktop / "launcher.py")
        installed = {p.relative_to(app).as_posix() for p in app.rglob("*") if p.is_file()}
        if installed != set(expected) | {"release-manifest.json"} or manifest.get("files") != expected:
            raise ValueError("desktop: runtime inventory or hashes differ from checkout")
        for name, digest in expected.items():
            if checksum(app / name) != digest:
                raise ValueError(f"desktop: source mismatch: {name}")
        for name, source in {"DEBIAN/control": desktop / "control",
                             "usr/share/applications/pideck.desktop": desktop / "pideck.desktop",
                             "usr/share/doc/pideck-desktop/copyright": REPO / "LICENSE"}.items():
            if checksum(root / name) != checksum(source):
                raise ValueError(f"desktop: packaging mismatch: {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", required=True, type=Path, help="Directory of newly built packages")
    parser.add_argument("--standard-only", action="store_true", help="Verify only the standard ZIP and Deb")
    args = parser.parse_args()
    for profile, suffix in (("standard", "server"), ("offline", "offline")):
        if profile == "offline" and args.standard_only:
            continue
        with ZipFile(args.dist / f"pideck-rpi-{suffix}.zip") as archive:
            digest = check_zip(archive, profile)
        if profile == "standard":
            standard_digest = digest
        print(f"{profile}: source files match, manifest sha256={digest}")
    check_deb(args.dist / "pideck-desktop.deb", standard_digest)
    print("desktop: source manifest and runtime match")


if __name__ == "__main__":
    main()
