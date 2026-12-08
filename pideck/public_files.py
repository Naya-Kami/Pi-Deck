"""Keep private project files outside directories served by web containers."""
import os
import re
import stat
import tempfile
from pathlib import Path

_PRIVATE_NAMES = {
    ".git", ".hg", ".svn", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc",
    ".envrc", ".git-credentials", ".docker", ".kube", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
}
_PRIVATE_SUFFIXES = (".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx")
_KEY_HEADER = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]{1,40} )?PRIVATE KEY(?: BLOCK)?-----")


def private_name(name: str) -> bool:
    lower = name.casefold().rstrip(" .")
    return lower in _PRIVATE_NAMES or lower in (".env", ".env~") or lower.startswith(".env.") or lower.endswith(_PRIVATE_SUFFIXES)


def contains_private_key(stream) -> bool:
    previous = b""
    while block := stream.read(65536):
        data = previous + block
        if _KEY_HEADER.search(data):
            return True
        previous = data[-96:]
    return False


def quarantine_old_files(web: Path, data_dir: Path, app_name: str) -> None:
    """Move legacy files out of an existing Linux web mount, keeping recoverable copies."""
    if not web.exists():
        return
    if web.parent.is_symlink() or web.is_symlink():
        raise ValueError("公開ディレクトリにはシンボリックリンクを使用できません。")
    quarantine = None

    def move(parent, name, directory_fd):
        nonlocal quarantine
        if quarantine is None:
            base = data_dir / "site-quarantine"
            base.mkdir(mode=0o700, exist_ok=True)
            quarantine = Path(tempfile.mkdtemp(prefix=app_name + "-", dir=base))
        destination = quarantine / Path(parent).relative_to(web) / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        source = Path(parent) / name if directory_fd is None else name
        os.rename(source, destination, src_dir_fd=directory_fd)

    def raise_error(error):
        raise error

    if hasattr(os, "fwalk"):
        walk = os.fwalk(web, onerror=raise_error)
    else:
        walk = ((parent, dirs, files, None) for parent, dirs, files in os.walk(web, onerror=raise_error))
    for parent, dirs, files, directory_fd in walk:
        for name in dirs.copy():
            if private_name(name):
                move(parent, name, directory_fd)
                dirs.remove(name)
            elif directory_fd is None:
                attrs = getattr((Path(parent) / name).lstat(), "st_file_attributes", 0)
                if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    dirs.remove(name)
        for name in files:
            if private_name(name):
                move(parent, name, directory_fd)
                continue
            source = Path(parent) / name if directory_fd is None else name
            info = os.stat(source, dir_fd=directory_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                continue
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
            with os.fdopen(os.open(source, flags, dir_fd=directory_fd), "rb") as stream:
                sensitive = stat.S_ISREG(os.fstat(stream.fileno()).st_mode) and contains_private_key(stream)
            if sensitive:
                move(parent, name, directory_fd)
    if quarantine:
        print(f"[PiDeck] {app_name} の非公開ファイルを移動しました: {quarantine}", flush=True)
