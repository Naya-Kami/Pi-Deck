"""Local preview of a trusted, self-contained handler. Not an untrusted-code sandbox.

The caller validates the ZIP, authorizes each request, and separately serves public/.
Only a private snapshot of the single entry file is mounted into Docker. No image
download on startup, host execution fallback, package installation or build step.
"""
import argparse
import json
import os
from pathlib import Path
import secrets
import selectors
import stat
import subprocess
import tempfile
import threading
import time

import dynamic_samples as ds
from dynamic_samples import CleanupPending, SampleError

MAX_SCRIPT_BYTES = 256 * 1024
MAX_JSON_BYTES = 64 * 1024
REQUEST_TIMEOUT = 5
START_TIMEOUT = 12

# Each frame is one ASCII request ID, a space, compact UTF-8 JSON, then LF.
# Only the JSON request reaches handle(). Diagnostics never go to the browser.
# A non-JSON "-" payload signals a handler/serialization failure.
_NODE = r'''
(async () => {
  const write = process.stdout.write.bind(process.stdout);
  console.log = console.info = console.debug = console.error;
  const {default: handle} = await import("file://" + process.argv[1]);
  if (typeof handle !== "function") throw Error("default function required");
  const lines = require("node:readline").createInterface({input: process.stdin, crlfDelay: Infinity});
  write("ready\n");
  for await (const line of lines) {
    const prefix = line.slice(0, 17);
    try {
      const value = await handle(JSON.parse(line.slice(17)));
      const result = JSON.stringify(value, (_, v) => {
        if (typeof v === "number" && !Number.isFinite(v)) throw Error("invalid number");
        return v;
      });
      if (typeof result !== "string") throw Error("no result");
      write(prefix + result + "\n");
    } catch { write(prefix + "-\n"); }
  }
})().catch(() => process.exit(1));
'''

_PYTHON = r'''
import json, runpy, sys
out = sys.stdout.buffer
sys.stdout = sys.stderr
handle = runpy.run_path("/app.py").get("handle")
if not callable(handle):
    raise TypeError("handle required")
out.write(b"ready\n")
for line in sys.stdin.buffer:
    try:
        value = handle(json.loads(line[17:]))
        data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except Exception:
        data = b"-"
    out.write(line[:17] + data + b"\n")
'''

_PHP = r'''
ini_set("display_errors", "stderr");
ob_start(static function ($s) {return "";}, 8192);
require "/app.php";
if (!is_callable("handle")) exit(1);
fwrite(STDOUT, "ready\n");
while (($line = fgets(STDIN)) !== false) {
    try {
        $value = handle(json_decode(substr($line, 17), true, 512, JSON_THROW_ON_ERROR));
        $data = json_encode($value, JSON_THROW_ON_ERROR | JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
    } catch (Throwable $e) { $data = "-"; }
    fwrite(STDOUT, substr($line, 0, 17) . $data . "\n");
}
'''

_RUBY = r'''
STDOUT.sync = true
$stdout = $stderr
load "/app.rb"
raise "handle required" unless respond_to?(:handle, true)
STDOUT.write("ready\n")
STDIN.each_line do |line|
  begin
    data = JSON.generate(handle(JSON.parse(line.byteslice(17..))))
  rescue StandardError
    data = "-"
  end
  STDOUT.write(line.byteslice(0, 17), data, "\n")
end
'''

_PERL = r'''
use strict;
use warnings;
use IO::Handle;
open(my $writer, ">&", \*STDOUT) or die;
$writer->autoflush(1);
open(STDOUT, ">&", \*STDERR) or die;
my $json = JSON::PP->new->utf8->allow_nonref;
do "/app.pl";
die "handle required" if $@ || !defined &main::handle;
print {$writer} "ready\n";
while (defined(my $line = <STDIN>)) {
    my $data = eval { $json->encode(scalar main::handle($json->decode(substr($line, 17)))) };
    print {$writer} substr($line, 0, 17), ($@ ? "-" : $data), "\n";
}
'''

# Fixed, reviewed multi-platform indexes. The CLI never accepts arbitrary images.
IMAGES = {key: ds.SAMPLES[key].image for key in ("node", "php", "python")}
IMAGES.update({
    "typescript": IMAGES["node"],
    "ruby": "docker.io/library/ruby:3.4-alpine@sha256:3af758c1d12f4eb19bd17502f489eadea68849810d609a4cf700ae323934b3ea",
    "perl": "docker.io/library/perl:5.42@sha256:a57e00583222735e5da1a78c038f7ad13f55810142ed509171e4e456cc2a8d6e",
})
ENTRY_FILES = {"node": "server.mjs", "typescript": "server.mts", "python": "app.py",
               "php": "app.php", "ruby": "app.rb", "perl": "app.pl"}
_RUNNERS = {
    "node": ("node", "-e", _NODE, "/server.mjs"),
    "typescript": ("node", "-e", _NODE, "/server.mts"),
    "python": ("python3", "-I", "-B", "-S", "-u", "-c", _PYTHON),
    "php": ("php", "-n", "-r", _PHP),
    "ruby": ("ruby", "-rjson", "-e", _RUBY),
    "perl": ("perl", "-MJSON::PP", "-e", _PERL),
}
SUPPORTED_RUNTIMES = frozenset(ENTRY_FILES)
assert SUPPORTED_RUNTIMES == IMAGES.keys() == _RUNNERS.keys()

_CHECK_BIND = r'''
set -eu
test -f "$1" && test -r "$1"
awk -v file="$1" '$2 == file && $4 ~ /^ro(,|$)/ {ok=1} END {exit !ok}' /proc/self/mounts
shift
exec "$@"
'''


def _stage(directory, runtime, scratch):
    """Copy one regular file, never the uploaded tree or the owner's settings."""
    name = ENTRY_FILES[runtime]
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    absolute = Path(directory).absolute()
    parent = os.open("/", flags)
    try:
        for part in absolute.parts[1:]:
            if part in ("", ".", ".."):
                raise ValueError("プレビューのフォルダーを確認してください。")
            child = os.open(part, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or not 0 < before.st_size <= MAX_SCRIPT_BYTES):
            raise ValueError(f"{name} は 256 KiB 以内の通常ファイルで用意してください。")
        data = stream.read(MAX_SCRIPT_BYTES + 1)
        after = os.fstat(fd)
        if (len(data) != before.st_size or before.st_mtime_ns != after.st_mtime_ns
                or before.st_ctime_ns != after.st_ctime_ns or b"\x00" in data):
            raise ValueError(f"{name} の内容を確認してください。")
        try:
            data.decode("utf-8")
        except UnicodeError as exc:
            raise ValueError(f"{name} は UTF-8 で保存してください。") from exc
    target = scratch / name
    with target.open("xb") as copy:
        copy.write(data)
        copy.flush()
        # Only this file is visible to UID 65532; its parent is private (0700).
        os.fchmod(copy.fileno(), 0o444)
    return target


def _command(docker, cidfile, runtime, script, label):
    # Use the fixed-sample isolation flags and in-container cgroup/UID check.
    # Never pass a project name, environment variable or upload path as code.
    base = ds._command(docker, cidfile, "node", label=label)
    options = base[:base.index(ds.SAMPLES["node"].image)]
    dest = "/" + ENTRY_FILES[runtime]
    return [*options, "--mount", f"type=bind,src={script},dst={dest},readonly",
            IMAGES[runtime], "-c", ds._PREFLIGHT, "pideck",
            "/bin/sh", "-c", _CHECK_BIND, "pideck", dest, *_RUNNERS[runtime]]


def _encode(value):
    try:
        result = json.dumps(value, ensure_ascii=False, allow_nan=False,
                            separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("有効な JSON が必要です。") from exc
    if len(result) > MAX_JSON_BYTES:
        raise ValueError("JSON は 64 KiB 以内にしてください。")
    return result


def _wait(poller, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not poller.select(remaining):
        raise SampleError("アプリの応答がタイムアウトしました。")


def _read_frame(stream, deadline, limit):
    data = bytearray()
    with selectors.DefaultSelector() as poller:
        poller.register(stream, selectors.EVENT_READ)
        while len(data) <= limit:
            _wait(poller, deadline)
            chunk = os.read(stream.fileno(), min(8192, limit + 1 - len(data)))
            if not chunk:
                raise SampleError("アプリが応答せずに終了しました。")
            data.extend(chunk)
            if b"\n" in chunk:
                if data.index(10) != len(data) - 1:
                    raise SampleError("アプリの応答形式を確認してください。")
                return bytes(data[:-1])
    raise SampleError("アプリの応答が 64 KiB を超えました。")


def _write_frame(stream, payload, deadline):
    view = memoryview(payload)
    with selectors.DefaultSelector() as poller:
        poller.register(stream, selectors.EVENT_WRITE)
        while view:
            _wait(poller, deadline)
            written = os.write(stream.fileno(), view[:4096])
            if not written:
                raise SampleError("アプリへの送信に失敗しました。")
            view = view[written:]


class PreviewZipWorker(ds.DockerWorker):
    """One trusted handler in one container; retries only exact-ID cleanup."""

    def __init__(self, directory, runtime):
        if not isinstance(runtime, str) or runtime not in SUPPORTED_RUNTIMES:
            raise ValueError("対応していない実行環境です。")
        self._lock = threading.Lock()
        self._closing = False
        self.proc = None
        self.tmp = tempfile.TemporaryDirectory(prefix="pideck-preview-", dir="/tmp")
        scratch = Path(self.tmp.name)
        self.cidfile = scratch / "cid"
        self.label = "io.pideck.preview=" + secrets.token_hex(16)
        try:
            config = scratch / "docker"
            config.mkdir(mode=0o700)
            self.docker = ds._docker(config)
            script = _stage(directory, runtime, scratch)
            self.proc = subprocess.Popen(
                _command(self.docker, self.cidfile, runtime, script, self.label),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, env=ds._DOCKER_ENV,
            )
            os.set_blocking(self.proc.stdin.fileno(), False)
            if (_read_frame(self.proc.stdout, time.monotonic() + START_TIMEOUT, 16)
                    != b"ready" or not self.running()):
                raise SampleError("アプリが起動しませんでした。")
        except BaseException as exc:
            self.close()
            if isinstance(exc, (OSError, subprocess.SubprocessError, SampleError)):
                raise SampleError("起動できません。Docker・準備済みイメージ・制限・処理関数を確認してください。") from exc
            raise

    def running(self):
        return not self._closing and super().running()

    def close(self):
        with self._lock:
            self._closing = True
            super().close()

    def request(self, method, path, query, body):
        if (method not in ("GET", "POST") or not isinstance(path, str)
                or not (path == "/api/app" or path.startswith("/api/app/"))
                or not isinstance(query, dict)):
            raise ValueError("メソッド・API パス・クエリを確認してください。")
        payload = _encode({"method": method, "path": path, "query": query, "body": body})
        if not self._lock.acquire(blocking=False):
            raise SampleError("別のリクエストを処理中です。")
        try:
            if not self.running():
                raise SampleError("アプリが停止しています。")
            prefix = secrets.token_hex(8).encode("ascii") + b" "
            deadline = time.monotonic() + REQUEST_TIMEOUT
            try:
                _write_frame(self.proc.stdin, prefix + payload + b"\n", deadline)
                message = _read_frame(self.proc.stdout, deadline, MAX_JSON_BYTES + len(prefix))
                if not message.startswith(prefix):
                    raise SampleError("アプリの応答を照合できませんでした。")
                result = json.loads(message[len(prefix):].decode("utf-8"))
                _encode(result)  # Validate finite numbers, Unicode and encoded size.
                return result
            except (OSError, SampleError, ValueError, RecursionError, OverflowError) as exc:
                self._closing = True
                super().close()
                if isinstance(exc, SampleError):
                    raise
                raise SampleError("処理関数から有効な JSON が返りませんでした。") from exc
        finally:
            self._lock.release()


def prepare(runtime=None):
    if runtime is not None and runtime not in SUPPORTED_RUNTIMES:
        raise ValueError("対応していない実行環境です。")
    with tempfile.TemporaryDirectory(prefix="pideck-preview-prepare-") as tmp:
        docker = ds._docker(Path(tmp))
        ds._probe(docker)
        if runtime is None:
            print(f"Docker Engine に接続できました（{docker[-1]}）。実行制限・イメージは未確認です。")
            return
        subprocess.run([*docker, "pull", IMAGES[runtime]], env=ds._DOCKER_ENV,
                       check=True, timeout=600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="プレビュー用の固定イメージを準備します。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", choices=sorted(SUPPORTED_RUNTIMES))
    mode.add_argument("--check", action="store_true")
    try:
        prepare(parser.parse_args().prepare)
    except SampleError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, "イメージの準備に失敗しました。Docker の権限と接続を確認してください。\n")
