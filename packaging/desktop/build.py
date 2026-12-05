"""Build the desktop package from the same runtime as the published Raspberry Pi ZIP."""
import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]


def build(root):
    app = root / "usr/share/pideck-desktop"
    app.mkdir(parents=True)
    manifest = {"format": "pideck-release-v1", "files": {}, "images": {}}
    with ZipFile(REPO / "pideck-rpi-server.zip") as archive:
        names = json.loads(archive.read("pideck/release-manifest.json"))["files"]
        for name, expected in names.items():
            if not (name == "static/index.html" or ("/" not in name and name.endswith(".py"))):
                continue
            content = archive.read("pideck/" + name)
            if hashlib.sha256(content).hexdigest() != expected:
                raise ValueError(f"Checksum mismatch: {name}")
            target = app / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            manifest["files"][name] = expected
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
    subprocess.run(["dpkg-deb", "--build", "--root-owner-group", str(root),
                    str(REPO / "pideck-desktop.deb")], check=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        build(Path(directory))
