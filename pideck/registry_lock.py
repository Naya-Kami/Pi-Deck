"""Keep one PiDeck registry writer per data directory."""
import os
from contextlib import contextmanager
from pathlib import Path


class RegistryInUse(RuntimeError):
    pass


@contextmanager
def registry_writer(data_dir: Path):
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the inode in place across restarts. Closing the descriptor releases
    # the OS lock even when the owning process is terminated.
    with (data_dir / ".registry.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except PermissionError as exc:
                raise RegistryInUse(f"PiDeck がこのデータフォルダーを使用中です: {data_dir}") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RegistryInUse(f"PiDeck がこのデータフォルダーを使用中です: {data_dir}") from exc
        yield
