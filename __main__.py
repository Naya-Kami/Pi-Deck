"""Start the packaged PiDeck server from a downloaded repository folder."""
import runpy
import sys
from pathlib import Path


if __name__ == "__main__":
    bundle = Path(__file__).resolve().with_name("pideck-rpi-server.zip")
    if not bundle.is_file():
        sys.exit("pideck-rpi-server.zip を README.md と同じフォルダーに置いてください。"
                 "\nhttps://github.com/Naya-Kami/Pi-Deck/raw/refs/heads/main/pideck-rpi-server.zip")
    runpy.run_path(str(bundle), run_name="__main__")
