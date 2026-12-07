"""Launch the dashboard from the distribution ZIP or its extracted directory."""

import errno
import os
import shutil
import sys
import tempfile
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

PROJECT = "https://github.com/Naya-Kami/Pi-Deck"


def _safe_extract_pideck(package: ZipFile, dest_dir: Path) -> None:
    root = dest_dir.resolve()
    os.chmod(root, 0o700)
    for entry in package.infolist():
        if "\\" in entry.filename:
            raise BadZipFile("Unsafe path separator in ZIP entry")
        rel = PurePosixPath(entry.filename)
        if rel.is_absolute() or ".." in rel.parts:
            raise BadZipFile("Path traversal detected in ZIP entry")
        if not rel.parts or rel.parts[0] != "pideck":
            continue
        if ((entry.external_attr >> 16) & 0o170000) == 0o120000:
            raise BadZipFile("Symbolic link entry rejected")
        target = (root / Path(*rel.parts)).resolve()
        if target != root and not target.is_relative_to(root):
            raise BadZipFile("Resolved path escapes destination")
        if entry.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            with package.open(entry, "r") as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            mode = (entry.external_attr >> 16) & 0o755
            os.chmod(target, 0o755 if (mode & 0o100) else 0o644)


def launch(app_dir: Path) -> None:
    sys.path.insert(0, str(app_dir))
    try:
        from readiness import verify_files
    except (ImportError, SyntaxError):
        sys.exit(f"pideck/readiness.py を読み込めません。ZIP の再取得先 {PROJECT}")
    if not verify_files(app_dir):
        sys.exit(1)

    from server import main

    try:
        main(default_host="127.0.0.1")
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        sys.exit("このポートは使用中です。--port 8091 などで別のポートを指定してください。")


if __name__ == "__main__":
    if sys.version_info < (3, 10):
        sys.exit(f"PiDeck には Python 3.10 以上が必要です。導入手順 {PROJECT}")
    bundle = Path(__file__).resolve().parent
    if bundle.is_dir():
        launch(bundle / "pideck")
    else:
        with tempfile.TemporaryDirectory(prefix="pideck-") as tmp:
            try:
                with ZipFile(bundle) as package:
                    _safe_extract_pideck(package, Path(tmp))
            except BadZipFile:
                sys.exit(f"配布 ZIP を読み取れません。ZIP の再取得先 {PROJECT}")
            launch(Path(tmp) / "pideck")
