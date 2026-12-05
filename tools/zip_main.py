"""Launch the dashboard from the distribution ZIP or its extracted directory."""

import errno
import sys
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile

PROJECT = "https://github.com/Naya-Kami/Pi-Deck"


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
                    for entry in package.infolist():
                        if entry.filename.startswith("pideck/"):
                            package.extract(entry, tmp)
            except BadZipFile:
                sys.exit(f"配布 ZIP を読み取れません。ZIP の再取得先 {PROJECT}")
            launch(Path(tmp) / "pideck")
