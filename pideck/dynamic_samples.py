"""Opt-in, loopback-only dynamic samples. Never accepts uploaded code or commands."""
import argparse
import os
from pathlib import Path
import re
import secrets
import selectors
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class Sample:
    image: str
    args: Tuple[str, ...]
    code: str


# Official Docker Hub library multi-platform indexes, 2026-12-14.
# Each included linux/amd64 and linux/arm64 on that date; see DYNAMIC.md.
# Only these embedded programs run. stdin is a count, never source or a filename.
SAMPLES = {
    "php": Sample(
        "docker.io/library/php:8.4-cli-alpine@sha256:27dfa2ee8fca616cd19da27b5e14393f0345e531a258d19182fbb0534b17353f",
        ("php", "-n", "-r"),
        r'''echo "ready\n";
while (($line = fgets(STDIN)) !== false) {
    echo ((int) $line + 1), "\n";
}
''',
    ),
    "python": Sample(
        "docker.io/library/python:3.13-alpine@sha256:b47659d21a60135f52f162f9a9234784dcef99bdbaf6cd57c8486bfd0eddb29d",
        ("python3", "-I", "-B", "-S", "-u", "-c"),
        '''import sys
print("ready")
for line in sys.stdin:
    print(int(line) + 1)
''',
    ),
    "node": Sample(
        "docker.io/library/node:24-alpine@sha256:0b019592717d952c939500c73f855a8441f7b6d0b9ad4b4cdcaf086c7de477c4",
        ("node", "-e"),
        '''const lines = require("node:readline").createInterface({input: process.stdin});
console.log("ready");
lines.on("line", (line) => console.log(Number(line) + 1));
''',
    ),
}

# Verify effective limits before the interpreter starts. A rootless daemon
# can accept flags while the required cgroup controllers are not delegated.
# This is fixed code; all script arguments are constants from SAMPLES.
_PREFLIGHT = r'''
set -eu
[ "$(id -u)" = 65532 ]
grep -Eq '^NoNewPrivs:[[:space:]]*1$' /proc/self/status
grep -Eq '^CapEff:[[:space:]]*0+$' /proc/self/status
awk '$2 == "/" && $4 ~ /^ro(,|$)/ {ok=1} END {exit !ok}' /proc/self/mounts
read -r quota period < /sys/fs/cgroup/cpu.max
read -r memory < /sys/fs/cgroup/memory.max
read -r swap < /sys/fs/cgroup/memory.swap.max
read -r pids < /sys/fs/cgroup/pids.max
[ "$quota" -gt 0 ]
[ "$((quota * 2))" -le "$period" ]
[ "$memory" -gt 0 ]
[ "$memory" -le 134217728 ]
[ "$swap" -eq 0 ]
[ "$pids" -gt 0 ]
[ "$pids" -le 32 ]
exec "$@"
'''


class SampleError(RuntimeError):
    """A safe error message for the dashboard, never raw Docker output."""


class CleanupPending(SampleError):
    """Keep the exact worker available for a safe, idempotent cleanup retry."""

    def __init__(self, worker):
        super().__init__("停止を確認できません。Docker を確認し、「状態を確認」で再試行してください。")
        self.worker = worker


class SessionExpired(PermissionError):
    pass


def _require_session(authorized):
    if not authorized():
        raise SessionExpired("もう一度ログインしてください。")


def _docker(config: Path):
    # Do not forward the operator's Docker context, credentials or proxy settings.
    binary = shutil.which("docker")
    if not sys.platform.startswith("linux") or not binary:
        raise SampleError("ローカルの Linux Docker CLI が必要です。ホスト上では代わりに実行しません。")
    for path in (Path(f"/run/user/{os.getuid()}/docker.sock"), Path("/var/run/docker.sock")):
        if path.is_socket():
            return [str(Path(binary).resolve()), "--config", str(config), "--host", f"unix://{path}"]
    raise SampleError("本体の Docker ソケットがありません。Docker Engine の起動状態を確認してください。")


_DOCKER_ENV = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C"}


def _command(docker, cidfile, language, *, label=None):
    sample = SAMPLES[language]
    return [
        *docker, "run", "--rm", "--interactive", "--init", "--pull=never",
        "--cidfile", str(cidfile), "--name", "pideck-sample-" + secrets.token_hex(12),
        "--label", label or "io.pideck.sample=" + secrets.token_hex(16),
        "--network=none", "--read-only", "--user=65532:65532", "--cap-drop=ALL",
        "--security-opt=no-new-privileges=true", "--cgroupns=private",
        "--cpus=0.5", "--memory=128m", "--memory-swap=128m", "--pids-limit=32",
        "--ulimit=nofile=128:128", "--ipc=none", "--log-driver=none",
        "--entrypoint=/bin/sh", sample.image, "-c", _PREFLIGHT, "pideck",
        *sample.args, sample.code,
    ]


class DockerWorker:
    """A single fixed worker attached by pipes. No socket or mount inside it."""

    def __init__(self, language):
        self.tmp = tempfile.TemporaryDirectory(prefix="pideck-sample-")
        self.cidfile = Path(self.tmp.name) / "cid"
        self.proc = None
        self.label = "io.pideck.sample=" + secrets.token_hex(16)
        try:
            self.docker = _docker(Path(self.tmp.name))
            self.proc = subprocess.Popen(
                _command(self.docker, self.cidfile, language, label=self.label),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                bufsize=0, env=_DOCKER_ENV,
            )
            # A short pipe write must never hold the manager lock indefinitely.
            os.set_blocking(self.proc.stdin.fileno(), False)
            if self._read(12) != b"ready\n" or not self.running():
                raise SampleError("起動できません。イメージの準備と cgroup v2 の制限を確認してください。")
        except BaseException:
            self.close()
            raise

    def _read(self, timeout):
        with selectors.DefaultSelector() as poller:
            poller.register(self.proc.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + timeout
            line = b""
            while len(line) <= 16:
                if not poller.select(max(0, deadline - time.monotonic())):
                    raise SampleError("サンプルの応答がタイムアウトしました。")
                chunk = os.read(self.proc.stdout.fileno(), 17)
                if not chunk:
                    return b""
                line += chunk
                if b"\n" in line:
                    return line
            raise SampleError("サンプルの応答が不正です。")

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def increment(self, count):
        payload = f"{count}\n".encode("ascii")
        if self.proc.stdin.write(payload) != len(payload):
            raise SampleError("入力を送信できませんでした。")
        return self._read(4)

    def close(self):
        # Even a clean CLI exit is not confirmation of removal. Keep the
        # private config/ID until the daemon confirms that our worker is gone.
        if self.proc is None:
            self.tmp.cleanup()
            return
        try:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=3)
            finally:
                self.proc.stdout.close()
            self._confirm_removal()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise CleanupPending(self) from exc
        self.proc = None
        self.tmp.cleanup()

    def _owned_ids(self):
        # No broad listing: the daemon filters on this invocation's random label.
        result = subprocess.run(
            [*self.docker, "ps", "--all", "--quiet", "--no-trunc", "--filter", "label=" + self.label],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=3, env=_DOCKER_ENV, check=True,
        )
        return result.stdout.splitlines()

    def _confirm_removal(self):
        ids = self._owned_ids()
        if not ids:
            return  # --rm already finished, or run failed before creating anything.
        with self.cidfile.open("rb") as stream:
            cid = stream.read(66)
        if not re.fullmatch(rb"[0-9a-f]{64}\n?", cid) or ids != [cid.rstrip()]:
            raise ValueError("Docker worker identity unconfirmed")
        # Never remove by a possibly reused name, label, or short ID.
        subprocess.run([*self.docker, "rm", "--force", ids[0].decode("ascii")],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=4, env=_DOCKER_ENV)
        # A non-zero return code may simply race --rm. Verify either way.
        if self._owned_ids():
            raise ValueError("Docker worker still present")


class SampleManager:
    """One resident worker at most, with separate host-managed integer state."""

    def __init__(self, data_dir, worker_factory=DockerWorker):
        self.directory = Path(data_dir)
        self.factory = worker_factory
        self.lock = threading.Lock()
        self.worker = self.active = None
        self.closing = False

    def _file(self, language):
        return self.directory / f"sample-{language}.count"

    def _count(self, language):
        try:
            fd = os.open(self._file(language), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return 0
        with os.fdopen(fd, "rb") as f:
            info = os.fstat(fd)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                value = f.read(11)
                if re.fullmatch(rb"[0-9]{1,9}\n", value):
                    return int(value)
        raise SampleError("カウンターの保存値を確認してください。上書きはしていません。")

    def _save(self, language, count, authorized):
        fd, tmp = tempfile.mkstemp(dir=self.directory, prefix=".sample-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(f"{count}\n".encode("ascii"))
                f.flush()
                os.fsync(f.fileno())
            _require_session(authorized)  # slow fsync must not outlive the login
            os.replace(tmp, self._file(language))
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _stop(self):
        if self.worker is not None:
            # A worker with active=None is cleanup-only. If close fails, retain
            # the handle and retry before accepting any other command.
            self.active = None
            self.worker.close()
            self.worker = None

    def close(self):
        with self.lock:
            self.closing = True
            self._stop()

    def request(self, data, authorized):
        language, action = data.get("language"), data.get("action")
        if (set(data) != {"language", "action"} or not isinstance(language, str)
                or language not in SAMPLES or action not in ("status", "start", "increment", "stop")):
            raise ValueError("サンプルと言語を選んでください。コードは受け付けません。")
        if not self.lock.acquire(blocking=False):
            raise SampleError("別の操作中です。少し待って再度お試しください。")
        try:
            if self.closing:
                raise SampleError("サーバーは終了処理中です。")
            _require_session(authorized)
            if self.worker is not None and (self.active is None or not self.worker.running()):
                self._stop()
            if action == "stop":
                if self.active == language:
                    self._stop()
                elif self.active:
                    raise SampleError("起動中の言語を選んでください。")
            try:
                count = self._count(language)
            except (OSError, SampleError):
                if action not in ("status", "stop"):
                    raise
                # Do not confuse a failed read with a failed stop. Never
                # invent a zero or overwrite the existing counter file.
                return {"language": language, "active": self.active, "count": None,
                        "counter_error": "保存した回数を読み取れません。ファイルを確認してください。"}
            if action == "start":
                if self.active and self.active != language:
                    raise SampleError("起動中のサンプルを先に停止してください。")
                if not self.active:
                    try:
                        self.worker = self.factory(language)
                        _require_session(authorized)
                    except CleanupPending as exc:
                        self.worker = exc.worker
                        raise
                    except Exception:
                        self._stop()
                        raise
                    self.active = language
            elif action == "increment":
                if self.active != language:
                    raise SampleError("先にサンプルを起動してください。")
                if count >= 999999999:
                    raise SampleError("カウントの上限です。")
                try:
                    reply = self.worker.increment(count)
                    if reply != f"{count + 1}\n".encode("ascii"):
                        raise SampleError("応答を確認できなかったため、保存せず停止しました。")
                    _require_session(authorized)
                    self._save(language, count + 1, authorized)
                except Exception:
                    self._stop()
                    raise
                count += 1
            return {"language": language, "active": self.active, "count": count}
        finally:
            self.lock.release()


def _probe(docker):
    """Check the exact Unix socket used by the worker, never a remote context."""
    try:
        result = subprocess.run([*docker, "version", "--format", "{{.Server.Version}}"],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=8,
                                env=_DOCKER_ENV, check=True)
        if not result.stdout.strip():
            raise SampleError("Docker Engine のバージョンを取得できません。")
    except (OSError, subprocess.SubprocessError) as exc:
        raise SampleError(f"{docker[-1]} に接続できません。Docker Engine と接続権限を確認してください。") from exc


def prepare(language=None):
    """Only the explicit local setup command may download one pinned image."""
    with tempfile.TemporaryDirectory(prefix="pideck-prepare-") as tmp:
        docker = _docker(Path(tmp))
        _probe(docker)
        if language is None:
            print(f"Docker Engine に接続できました（{docker[-1]}）。実行制限・イメージは未確認です。")
            return
        subprocess.run([*docker, "pull", SAMPLES[language].image],
                       env=_DOCKER_ENV, check=True, timeout=600)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="動作確認用の Docker への接続を確認します。")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", choices=list(SAMPLES), help="指定した公式イメージを取得")
    mode.add_argument("--check", action="store_true", help="ダウンロードなしで接続だけを確認")
    try:
        prepare(parser.parse_args().prepare)
    except SampleError as exc:
        parser.exit(1, f"{exc}\n")
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, "イメージを準備できません。Docker の権限と接続を確認してください。\n")
