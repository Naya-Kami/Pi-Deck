"""Run this checkout on loopback, or an archive-only legacy distribution."""
import runpy
import sys
from pathlib import Path


def launch():
    if sys.version_info < (3, 10):
        sys.exit("PiDeck には Python 3.10 以上が必要です。")
    root = Path(__file__).resolve().parent
    app = root / "pideck"
    if app.exists():
        if not (app / "server.py").is_file():
            sys.exit("pideck/server.py が不足しています。ソース一式を取得し直してください。")
        # A repository download may also contain an older release ZIP.
        # Never silently run that ZIP instead of the sources being reviewed.
        sys.path.insert(0, str(app))
        if (app / "release-manifest.json").exists():
            from readiness import verify_files
            if not verify_files(app):
                sys.exit(1)
        from server import main
        main(default_host="127.0.0.1")
        return
    bundle = root / "pideck-rpi-server.zip"
    if not bundle.is_file():
        sys.exit("PiDeck のソースまたは配布 ZIP が必要です。"
                 "\nhttps://github.com/Naya-Kami/Pi-Deck/releases")
    runpy.run_path(str(bundle), run_name="__main__")


if __name__ == "__main__":
    launch()
