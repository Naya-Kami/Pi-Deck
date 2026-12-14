"""Offline packaging regression: tiny metadata fixtures, no network, image runs or installs."""
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from zipfile import ZipFile

from package_release import IMAGE_TAGS, REPO


class ReleaseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        base = Path(temp.name)
        cls.repo = base / "repo"
        cls.dist = base / "dist"
        cls.dist.mkdir()
        assets = base / "assets"
        apt = assets / "apt"
        apt.mkdir(parents=True)
        for name in ("LICENSE", "install-pideck.sh", "__main__.py", "tools/zip_main.py",
                     "tools/package_release.py", "tools/verify_release.py"):
            (cls.repo / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(REPO / name, cls.repo / name)
        shutil.copytree(REPO / "packaging/desktop", cls.repo / "packaging/desktop")
        shutil.copytree(REPO / "pideck", cls.repo / "pideck",
                        ignore=shutil.ignore_patterns("offline", "release-manifest.json", "__pycache__"))
        # A checkout should ignore old binaries. Include a second static page in both formats.
        (cls.repo / "pideck-rpi-server.zip").write_bytes(b"stale")
        (cls.repo / "pideck-desktop.deb").write_bytes(b"stale")
        (cls.repo / "pideck/static/extra-release-test.html").write_bytes(b"same page")
        for name, tag in IMAGE_TAGS.items():
            with tarfile.open(assets / f"{name}-arm64.tar", "w") as image:
                for entry, value in [("manifest.json", [{"RepoTags": [tag], "Config": "config.json"}]),
                                     ("config.json", {"os": "linux", "architecture": "arm64"})]:
                    data = json.dumps(value).encode()
                    member = tarfile.TarInfo(entry)
                    member.size = len(data)
                    image.addfile(member, io.BytesIO(data))
        for package in ("docker.io", "docker-cli", "avahi-daemon", "openssl"):
            (apt / f"{package}_fixture.deb").write_bytes(b"test metadata only")
        (apt / "Packages.gz").write_bytes(b"test metadata only")
        cls.standard = cls.dist / "pideck-rpi-server.zip"
        cls.deb = cls.dist / "pideck-desktop.deb"
        for profile, dest in (("standard", cls.standard), ("offline", cls.dist / "pideck-rpi-offline.zip")):
            cls.cli("tools/package_release.py", "--profile", profile, "--assets", assets, "--output", dest)
        cls.cli("packaging/desktop/build.py", "--server-zip", cls.standard, "--output", cls.deb)

    @classmethod
    def cli(cls, *args, expected_ok=True, cwd=None):
        result = subprocess.run([sys.executable, "-B", *args], cwd=cwd or cls.repo,
                                capture_output=True, text=True, timeout=60)
        if (result.returncode == 0) != expected_ok:
            raise AssertionError(f"{args}: {result.stdout} {result.stderr}")
        return result.stdout + result.stderr

    def test_source_and_archive_only_launchers(self):
        legacy = self.dist / "legacy"
        legacy.mkdir()
        shutil.copyfile(self.repo / "__main__.py", legacy / "__main__.py")
        shutil.copyfile(self.standard, legacy / self.standard.name)
        for root in (self.repo, legacy):
            with self.subTest(root=root):
                self.assertIn("127.0.0.1", self.cli(".", "--help", cwd=root))
        self.assertEqual((self.repo / self.standard.name).read_bytes(), b"stale")
        self.assertEqual((self.repo / self.deb.name).read_bytes(), b"stale")

    def test_both_zips_and_deb_match_the_source(self):
        self.cli("tools/verify_release.py", "--dist", self.dist)
        self.cli("tools/verify_release.py", "--dist", self.dist, "--standard-only")
        app = self.dist / "deb-root/usr/share/pideck-desktop"
        subprocess.run(["dpkg-deb", "--extract", self.deb, self.dist / "deb-root"], check=True)
        self.assertEqual((app / "static/extra-release-test.html").read_bytes(), b"same page")
        self.assertIn("PiDeck", self.cli(app / "server.py", "--help"))
        with ZipFile(self.standard) as archive:
            digest = hashlib.sha256(archive.read("pideck/release-manifest.json")).hexdigest()
        self.assertEqual(json.loads((app / "release-manifest.json").read_bytes())["source_manifest_sha256"],
                         digest)

    def test_internally_consistent_but_stale_zip_is_rejected(self):
        stale = self.dist / "stale.zip"
        with ZipFile(self.standard) as source, ZipFile(stale, "w") as out:
            manifest = json.loads(source.read("pideck/release-manifest.json"))
            for name in source.namelist():
                if name == "pideck/release-manifest.json":
                    continue
                content = source.read(name)
                if name == "pideck/static/index.html":
                    content += b"old"
                    manifest["files"]["static/index.html"] = hashlib.sha256(content).hexdigest()
                out.writestr(name, content)
            out.writestr("pideck/release-manifest.json", json.dumps(manifest))
        output = self.dist / "stale.deb"
        error = self.cli("packaging/desktop/build.py", "--server-zip", stale, "--output", output,
                         expected_ok=False)
        self.assertIn("source mismatch: static/index.html", error)
        self.assertFalse(output.exists())

    def test_mixed_desktop_manifest_is_rejected(self):
        mixed = self.dist / "mixed"
        mixed.mkdir()
        shutil.copyfile(self.standard, mixed / self.standard.name)
        unpacked = mixed / "unpacked"
        subprocess.run(["dpkg-deb", "--raw-extract", self.deb, unpacked], check=True)
        manifest = unpacked / "usr/share/pideck-desktop/release-manifest.json"
        content = json.loads(manifest.read_bytes())
        content["source_manifest_sha256"] = "0" * 64
        manifest.write_text(json.dumps(content))
        subprocess.run(["dpkg-deb", "--build", "--root-owner-group", unpacked, mixed / self.deb.name],
                       check=True, capture_output=True)
        error = self.cli("tools/verify_release.py", "--dist", mixed, "--standard-only", expected_ok=False)
        self.assertIn("different standard ZIP manifest", error)

    def test_reject_wrong_profile_and_protect_existing_deb(self):
        wrong = self.cli("packaging/desktop/build.py", "--server-zip", self.dist / "pideck-rpi-offline.zip",
                         "--output", self.dist / "wrong.deb", expected_ok=False)
        self.assertIn("Expected a standard ZIP", wrong)
        self.cli("packaging/desktop/build.py", "--server-zip", self.standard,
                 "--output", self.repo / self.deb.name, expected_ok=False)
        self.assertEqual((self.repo / self.deb.name).read_bytes(), b"stale")


if __name__ == "__main__":
    unittest.main()
