"""Build a Debian package from a freshly generated, source-matched standard ZIP."""
import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(REPO / "tools"))
from verify_release import check_zip, desktop_runtime


def build(root: Path, server_zip: Path, output: Path) -> None:
    if output.resolve() in (server_zip.resolve(), REPO / "pideck-rpi-server.zip",
                            REPO / "pideck-desktop.deb") or output.exists():
        raise ValueError("Choose a new output file outside the tracked distribution files")
    app = root / "usr/share/pideck-desktop"
    app.mkdir(parents=True)
    manifest = {"format": "pideck-release-v1", "files": {}, "images": {}}
    with ZipFile(server_zip) as archive:
        manifest["source_manifest_sha256"] = check_zip(archive, "standard")
        for name in desktop_runtime():
            content = archive.read("pideck/" + name)
            target = app / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            manifest["files"][name] = hashlib.sha256(content).hexdigest()
    shutil.copyfile(HERE / "launcher.py", app / "launcher.py")
    manifest["files"]["launcher.py"] = hashlib.sha256((app / "launcher.py").read_bytes()).hexdigest()
    (app / "release-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    for source, destination in [(HERE / "control", root / "DEBIAN/control"),
                                (HERE / "pideck.desktop", root / "usr/share/applications/pideck.desktop"),
                                (REPO / "LICENSE", root / "usr/share/doc/pideck-desktop/copyright")]:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root), str(output)], check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-zip", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        build(Path(directory), args.server_zip, args.output)
