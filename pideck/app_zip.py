"""Explicit, local-only preview of an operator's own ZIP. Never run its code here."""
import json
import re
import shutil
import stat
import struct
import tempfile
import threading
import unicodedata
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from dynamic_samples import CleanupPending, SampleError, SessionExpired
from public_files import contains_private_key, private_name

MAX_ZIP = 25 * 1024 * 1024
MAX_EXPANDED = 50 * 1024 * 1024
MAX_ENTRIES = 500
MAX_SOURCE = 256 * 1024
MAX_JSON = 64 * 1024
ENTRY = {
    "server.mjs": ("node", "Node.js"),
    "server.mts": ("typescript", "TypeScript"),
    "app.py": ("python", "Python"),
    "app.php": ("php", "PHP"),
    "app.rb": ("ruby", "Ruby"),
    "app.pl": ("perl", "Perl"),
}
ASSETS = {
    ".html": ("HTML", "text/html; charset=utf-8"),
    ".htm": ("HTML", "text/html; charset=utf-8"),
    ".css": ("CSS", "text/css; charset=utf-8"),
    ".js": ("JavaScript", "text/javascript; charset=utf-8"),
    ".mjs": ("JavaScript", "text/javascript; charset=utf-8"),
    ".json": ("JSON", "application/json; charset=utf-8"),
    ".txt": ("テキスト", "text/plain; charset=utf-8"),
    ".svg": ("画像", "image/svg+xml"),
    ".ico": ("画像", "image/x-icon"),
    **{"." + ext: ("画像", "image/" + mime) for ext, mime in
       (("jpg", "jpeg"), ("jpeg", "jpeg"), ("png", "png"), ("gif", "gif"),
        ("webp", "webp"), ("avif", "avif"))},
    **{"." + ext: ("フォント", "font/" + ext) for ext in ("woff", "woff2", "ttf", "otf")},
    **{"." + ext: ("メディア", mime) for ext, mime in
       (("mp3", "audio/mpeg"), ("ogg", "audio/ogg"), ("wav", "audio/wav"),
        ("mp4", "video/mp4"), ("webm", "video/webm"))},
}
SOURCE_TYPES = {
    ".ts": "TypeScript", ".tsx": "TypeScript", ".mts": "TypeScript", ".jsx": "JSX",
    ".go": "Go", ".java": "Java", ".rs": "Rust", ".cs": "C#", ".lua": "Lua",
    ".sh": "Shell", ".rb": "Ruby", ".pl": "Perl", ".php": "PHP", ".py": "Python",
    ".cjs": "Node.js", ".cpp": "C++", ".c": "C", ".swift": "Swift", ".kt": "Kotlin",
}
RESERVED = {
    "package.json", "package-lock.json", "composer.json", "tsconfig.json", "auth.json",
    "credentials.json", "secrets.json", "node_modules", "vendor", "requirements.txt",
}
CHUNK = 64 * 1024


class InvalidArchive(ValueError):
    def __init__(self, message, detected=()):
        super().__init__(message)
        self.detected = list(detected)


def _check_directory(stream, length):
    # Check the central directory limits *before* ZipFile allocates a ZipInfo
    # per record. This preview accepts ordinary, single-disk, non-ZIP64 ZIPs.
    if not 0 < length <= MAX_ZIP:
        raise InvalidArchive("ZIP は 25 MiB 以内にしてください。")
    stream.seek(max(0, length - 65557))
    tail = stream.read(65557)
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + 22 > len(tail):
        raise InvalidArchive("有効な ZIP ファイルを選んでください。")
    disk, first, local, total, size, offset, comment = struct.unpack_from("<4H2IH", tail, pos + 4)
    if not 0 < total <= MAX_ENTRIES:
        raise InvalidArchive("ZIP はフォルダーを含めて 1〜500 件にしてください。")
    if (disk or first or total != local or size > 2 * 1024 * 1024
            or offset + size + 22 + comment != length):
        raise InvalidArchive("分割・ZIP64・特殊形式ではなく、通常の ZIP を選んでください。")
    return total


def _entries(archive, expected):
    entries = archive.infolist()
    if len(entries) != expected:
        raise InvalidArchive("ZIP のファイル一覧を確認できません。")
    files, seen, expanded = {}, set(), 0
    for info in entries:
        name = info.filename.removesuffix("/") if info.is_dir() else info.filename
        parts = name.split("/")
        key = unicodedata.normalize("NFC", name).casefold()
        kind = stat.S_IFMT(info.external_attr >> 16)
        if (info.orig_filename != info.filename or len(name.encode()) > 1024 or len(parts) > 20
                or any(not part or part in (".", "..") or len(part.encode()) > 255
                       or not part.isprintable() or "\\" in part or ":" in part for part in parts)
                or key in seen or kind not in (0, stat.S_IFDIR if info.is_dir() else stat.S_IFREG)):
            raise InvalidArchive("ZIP 内の名前が重複しているか、通常のファイル・フォルダーではありません。")
        seen.add(key)
        if info.flag_bits & 1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise InvalidArchive("パスワードなしの標準 ZIP を使ってください。")
        expanded += info.file_size
        if expanded > MAX_EXPANDED:
            raise InvalidArchive("展開後の合計サイズを 50 MiB 以内にしてください。")
        if info.is_dir() or parts[0] == "__MACOSX" or parts[-1] == ".DS_Store":
            continue
        if any(part.startswith(".") or private_name(part) for part in parts):
            raise InvalidArchive("非公開ファイルや隠しファイルは ZIP から取り除いてください。")
        files[name] = info
    # Allow one enclosing project folder, but never relocate a source from public/.
    if files and not any(p in files for p in ("index.html", "public/index.html")):
        roots = {p.partition("/")[0] for p in files}
        if len(roots) == 1 and "public" not in roots and all("/" in p for p in files):
            files = {p.partition("/")[2]: info for p, info in files.items()}
    return files


def _detect(files, supported):
    labels, entries, unknown, unsupported = set(), [], False, set()
    for name in files:
        leaf = Path(name).name.casefold()
        ext = Path(leaf).suffix
        if name in ENTRY:
            entries.append(name)
            labels.add(ENTRY[name][1])
        elif leaf in ("server.mjs", "server.js"):
            labels.add("Node.js")
            unsupported.add("Node.js")
        elif ext in SOURCE_TYPES:
            labels.add(SOURCE_TYPES[ext])
            unsupported.add(SOURCE_TYPES[ext])
        elif ext in ASSETS:
            labels.add(ASSETS[ext][0])
        else:
            unknown = True
    detected = sorted(labels)
    if len(entries) > 1:
        raise InvalidArchive("複数のサーバーをどう連携させるかは自動判定できません。"
                             "起動ファイルを 1 つだけ残してください。", detected)
    if unsupported:
        raise InvalidArchive("、".join(sorted(unsupported)) +
                             " のソースを検出しました。指定の単一ファイル形式以外は起動できません。", detected)
    if any(any(p.casefold() in RESERVED for p in name.split("/")) for name in files):
        raise InvalidArchive("依存関係のインストールや設定・認証ファイルの配信はできません。", detected)
    if unknown:
        raise InvalidArchive("未対応のファイルを検出しました。必要な公開素材と起動ファイルだけにしてください。", detected)
    if ("index.html" in files) == ("public/index.html" in files):
        raise InvalidArchive("index.html は ZIP 直下か public/ 直下の片方だけに置いてください。", detected)
    entry = entries[0] if entries else None
    runtime = ENTRY[entry][0] if entry else "static"
    if entry and runtime not in supported:
        raise InvalidArchive(ENTRY[entry][1] + " を検出しましたが、この環境では未対応です。", detected)
    prefix = "public/" if "public/index.html" in files else ""
    public = {}
    for name, info in files.items():
        if name == entry:
            if not 0 < info.file_size <= MAX_SOURCE:
                raise InvalidArchive("起動ファイルは空でない 256 KiB 以内の UTF-8 テキストにしてください。", detected)
            continue
        if not name.startswith(prefix):
            raise InvalidArchive("公開する素材はすべて public/ 内にまとめてください。", detected)
        filename = name.removeprefix(prefix)
        if filename.partition("/")[0].casefold() == "api":
            raise InvalidArchive("api/ はアプリ通信用です。公開素材には別の名前を使ってください。", detected)
        public[filename] = info
    if public["index.html"].file_size == 0:
        raise InvalidArchive("index.html が空です。", detected)
    return entry, runtime, detected, public


def stage(stream, length, directory, supported):
    """Finish identification and validation before writing to a private staging tree."""
    expected = _check_directory(stream, length)
    try:
        with zipfile.ZipFile(stream) as archive:
            files = _entries(archive, expected)
            entry, runtime, detected, public = _detect(files, supported)
            targets = [("public/" + filename, info) for filename, info in public.items()]
            if entry:
                targets.append((entry, files[entry]))
            total = 0
            for name, info in targets:
                target = directory / name
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with archive.open(info) as source, target.open("xb") as output:
                    while block := source.read(CHUNK):
                        total += len(block)
                        if total > MAX_EXPANDED:
                            raise InvalidArchive("展開後のサイズが 50 MiB を超えました。", detected)
                        output.write(block)
                    if output.tell() != info.file_size:
                        raise InvalidArchive("ZIP の展開サイズが一致しません。", detected)
                with target.open("rb") as data:
                    if contains_private_key(data):
                        raise InvalidArchive("秘密鍵を含むファイルは取り除いてください。", detected)
                if name == entry:
                    try:
                        text = target.read_text(encoding="utf-8")
                        if not text.strip() or "\0" in text:
                            raise InvalidArchive("起動ファイルを確認してください。", detected)
                    except UnicodeDecodeError as exc:
                        raise InvalidArchive("起動ファイルは UTF-8 にしてください。", detected) from exc
                target.chmod(0o400)
            return runtime, detected, {
                name: (directory / "public" / name, ASSETS[Path(name).suffix.casefold()][1], info.file_size)
                for name, info in public.items()
            }
    except InvalidArchive:
        raise
    except (zipfile.BadZipFile, zlib.error, EOFError, RuntimeError, UnicodeError,
            FileExistsError, NotADirectoryError, IsADirectoryError) as exc:
        raise InvalidArchive("ZIP を展開できません。形式とファイル名を確認してください。") from exc


def _encode(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(data) > MAX_JSON:
        raise ValueError("JSON が上限を超えました。")
    return data


def content_length(headers, kind, maximum):
    lengths = headers.get_all("Content-Length", [])
    if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
            or not 0 < int(lengths[0]) <= maximum or headers.get("Transfer-Encoding") is not None
            or len(headers.get_all("Content-Type", [])) != 1 or headers.get_content_type() != kind):
        raise ValueError("リクエストの形式とサイズを確認してください。")
    return int(lengths[0])


class _PreviewHandler(BaseHTTPRequestHandler):
    """A distinct HTTP origin. No app management, credentials, CGI or directory listing."""

    def setup(self):
        super().setup()
        self.connection.settimeout(8)

    def log_message(self, *args):
        pass  # No app paths, query strings, headers or response bodies in management logs.

    def _headers(self, status, kind, length):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        # HTML is operator-owned. Permit inline UI and same-origin assets only.
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                         "connect-src 'self'; img-src 'self' data:; media-src 'self'; font-src 'self'; "
                         "frame-ancestors 'none'; form-action 'none'; base-uri 'none'; worker-src 'none'")
        self.end_headers()

    def _reply(self, status, data):
        body = _encode(data)
        self._headers(status, "application/json; charset=utf-8", len(body))
        if self.command != "HEAD":
            self.wfile.write(body)

    def _dispatch(self):
        host = f"127.0.0.1:{self.server.server_port}"
        origin = "http://" + host
        supplied = self.headers.get_all("Origin", [])
        if (self.headers.get_all("Host") != [host] or self.headers.get("Authorization") is not None
                or (supplied and supplied != [origin]) or not self.server.live.is_set()):
            return self._reply(403, {"error": "本体のプレビューを使用してください。"})
        if len(self.path) > 4096:
            return self._reply(414, {"error": "URL が長すぎます。"})
        target = urlsplit(self.path)
        if target.scheme or target.netloc or target.fragment or not target.path.startswith("/"):
            return self._reply(400, {"error": "URL を確認してください。"})
        path = unquote(target.path, errors="strict")
        if path == "/api" or path.startswith("/api/"):
            if (self.server.worker is None or self.command == "HEAD"
                    or not (path == "/api/app" or path.startswith("/api/app/"))
                    or any(part in (".", "..") for part in path.split("/"))
                    or not path.isprintable() or "\\" in path):
                return self._reply(404, {"error": "対象の API がありません。"})
            if (self.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
                    or (self.command == "POST" and supplied != [origin])):
                return self._reply(403, {"error": "プレビュー画面から操作してください。"})
            query = parse_qs(target.query, keep_blank_values=True, max_num_fields=64, errors="strict")
            query = {k: v[0] if len(v) == 1 else v for k, v in query.items()}
            body = None
            if self.command == "POST":
                size = content_length(self.headers, "application/json", MAX_JSON)
                raw = self.rfile.read(size)
                if len(raw) != size:
                    raise ValueError
                body = json.loads(raw.decode("utf-8"))
            _encode({"method": self.command, "path": path, "query": query, "body": body})
            if not self.server.live.is_set():
                return self._reply(503, {"error": "終了処理中です。"})
            return self._reply(200, self.server.worker.request(self.command, path, query, body))

        name = "index.html" if path == "/" else path[1:]
        asset = self.server.assets.get(name)
        if asset is None or self.command == "POST":
            return self._reply(404, {"error": "公開ファイルが見つかりません。"})
        filename, mime, length = asset
        with filename.open("rb") as data:
            self._headers(200, mime, length)
            if self.command != "HEAD":
                shutil.copyfileobj(data, self.wfile, CHUNK)

    def do_GET(self):
        try:
            self._dispatch()
        except (ValueError, RecursionError, OverflowError):
            self._reply(400, {"error": "URL または JSON の形式・サイズを確認してください。"})
        except SampleError:
            self._reply(503, {"error": "アプリの状態を試作画面で確認してください。"})
        except OSError:
            self.close_connection = True

    do_POST = do_HEAD = do_GET


class _PreviewServer(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, assets, worker):
        self.assets, self.worker = assets, worker
        self.slots = threading.BoundedSemaphore(8)
        self.live = threading.Event()
        super().__init__(("127.0.0.1", 0), _PreviewHandler)
        self.thread = threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            return self.close_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def close(self):
        self.live.clear()
        if self.thread.is_alive():
            self.shutdown()
            self.thread.join()
        self.server_close()


def _require(authorized):
    if not authorized():
        raise SessionExpired("試作画面にもう一度ログインしてください。")


class AppZipManager:
    """One validated archive and at most one listener/worker per trial process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.staged = self.worker = self.preview = self.runtime = None
        self.detected = []
        self.assets = {}
        self.closed = False
        try:
            from preview_zip_runtime import SUPPORTED_RUNTIMES, PreviewZipWorker
        except ImportError:
            self.supported, self.factory = frozenset(), None
        else:
            self.supported, self.factory = SUPPORTED_RUNTIMES, PreviewZipWorker

    def _stop(self):
        if self.preview is not None:
            self.preview.close()
            self.preview = None
        if self.worker is not None:
            # Retain the handle across unconfirmed cleanup; never start over it.
            self.worker.close()
            self.worker = None

    def close(self):
        with self.lock:
            self.closed = True
            try:
                self._stop()
            finally:
                if self.staged is not None:
                    self.staged.cleanup()
                    self.staged = None

    def _upload(self, source, length, authorized):
        if self.preview is not None:
            raise SampleError("起動中のプレビューを停止してから ZIP を選択してください。")
        candidate = tempfile.TemporaryDirectory(prefix="pideck-zip-")
        try:
            with tempfile.TemporaryFile() as z:
                left = length
                while left:
                    block = source.read(min(CHUNK, left))
                    if not block:
                        raise InvalidArchive("ZIP の送信が途中で終了しました。")
                    z.write(block)
                    left -= len(block)
                _require(authorized)
                runtime, detected, assets = stage(z, length, Path(candidate.name), self.supported)
            _require(authorized)
        except BaseException:
            candidate.cleanup()
            raise
        previous = self.staged
        self.staged, self.runtime, self.detected, self.assets = candidate, runtime, detected, assets
        if previous is not None:
            previous.cleanup()

    def _start(self, authorized):
        if self.staged is None:
            raise SampleError("先に ZIP を選んでください。")
        if self.preview is not None:
            return
        try:
            if self.runtime != "static":
                if not self.factory or self.runtime not in self.supported:
                    raise SampleError("この言語の実行環境を利用できません。")
                self.worker = self.factory(Path(self.staged.name), self.runtime)
            _require(authorized)
            self.preview = _PreviewServer(self.assets, self.worker)
            _require(authorized)
            self.preview.live.set()
            self.preview.thread.start()
        except CleanupPending as exc:
            self.worker = exc.worker
            raise
        except BaseException:
            self._stop()
            raise

    def _state(self, message):
        running = self.preview is not None
        return {"ok": True, "ready": self.staged is not None,
                "detected_languages": self.detected, "runtime": self.runtime,
                "running": running, "message": message,
                "preview_url": f"http://127.0.0.1:{self.preview.server_port}/" if running else None}

    def request(self, action, authorized, source=None, length=0):
        if not self.lock.acquire(blocking=False):
            raise SampleError("別の操作中です。状態を再確認してください。")
        try:
            if self.closed:
                raise SampleError("試作サーバーは終了処理中です。")
            _require(authorized)
            if self.worker is not None and (self.preview is None or not self.worker.running()):
                self._stop()
            if action == "upload":
                if source is None or not 0 < length <= MAX_ZIP:
                    raise InvalidArchive("ZIP は 25 MiB 以内にしてください。")
                self._upload(source, length, authorized)
                message = "ファイルを判定しました。起動するまで実行しません。"
            elif action == "start":
                self._start(authorized)
                message = "本体限定のプレビューを起動しました。"
            elif action == "stop":
                self._stop()
                message = "プレビューを停止しました。"
            elif action == "status":
                message = "プレビューを実行中です。" if self.preview else (
                    "起動待ちです。" if self.staged else "自分で作成した ZIP を選んでください。")
            else:
                raise ValueError("操作を確認してください。")
            return self._state(message)
        finally:
            self.lock.release()
