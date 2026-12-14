"""Build each example separately. Do not ZIP this entire source folder."""
import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

SOURCE = Path(__file__).resolve().parent
ENTRIES = {
    "static": None, "node": "server.mjs", "typescript": "server.mts",
    "python": "app.py", "php": "app.php", "ruby": "app.rb", "perl": "app.pl",
}
PUBLIC = ("public/index.html", "public/app.js", "public/style.css")


def build(destination):
    destination.mkdir(parents=True, exist_ok=True)
    for name, entry in ENTRIES.items():
        files = (*PUBLIC, entry) if entry else ("static/index.html",)
        target = destination / f"hello-{name}.zip"
        with ZipFile(target, "x") as archive:
            for path in files:
                member = ZipInfo(path.removeprefix("static/"))
                member.external_attr = 0o100644 << 16
                archive.writestr(member, (SOURCE / path).read_bytes(), compress_type=ZIP_DEFLATED)
        yield target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="個別の動作確認用 ZIP を作ります。空の出力先を指定してください。")
    parser.add_argument("destination", type=Path)
    for example in build(parser.parse_args().destination):
        print(example)
