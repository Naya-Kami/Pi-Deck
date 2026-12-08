"""Portable backups of registered apps and their bind-mounted data."""

import gzip
import io
import json
import os
import posixpath
import shutil
import subprocess
import tarfile
import tempfile
import zlib
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from runtime import ContainerRuntime, sanitize_name

MAX_MANIFEST = 2 * 1024 * 1024
MAX_BACKUP_MEMBERS = 25_000
FORMAT = "pideck-data-v1"


def _check_link(path: PurePosixPath, linkname: str, *, relative: bool) -> None:
    destination = posixpath.normpath(posixpath.join(str(path.parent), linkname) if relative else linkname)
    prefix = f"apps/{path.parts[1]}"
    if not linkname or linkname.startswith("/") or (destination != prefix and not destination.startswith(prefix + "/")):
        raise ValueError(f"アプリのデータ領域外を指すリンクが含まれています: {path}")


def _safe_member(member: tarfile.TarInfo) -> tarfile.TarInfo:
    path = PurePosixPath(member.name)
    if path.is_absolute() or len(path.parts) < 2 or path.parts[0] != "apps" or ".." in path.parts:
        raise ValueError("不正なバックアップパスです。")
    if member.issym() or member.islnk():
        _check_link(path, member.linkname, relative=member.issym())
    elif not (member.isfile() or member.isdir()):
        raise ValueError(f"バックアップに対応していないファイル形式です: {member.name}")
    return member


def _write_filter(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if member.isfifo() or member.ischr() or member.isblk():
        return None
    return _safe_member(member)


def _readable_tree(path: Path) -> bool:
    if path.is_symlink():
        return True

    def raise_error(exc):
        raise exc

    try:
        for parent, _, files in os.walk(path, onerror=raise_error):
            for name in files:
                entry = Path(parent) / name
                if not entry.is_symlink() and not os.access(entry, os.R_OK):
                    return False
    except PermissionError:
        return False
    return True


def _copy_volume(runtime: ContainerRuntime, name: str, mount: str, prefix: str, archive: tarfile.TarFile) -> None:
    # Read only the registered bind mount from the stopped container. Keep the
    # original ownership and modes in the archive without changing host files.
    command = [runtime.engine, "cp", f"pideck-{name}:{mount.rstrip('/')}/.", "-"]
    with tempfile.TemporaryFile() as errors, subprocess.Popen(command, stdout=subprocess.PIPE, stderr=errors) as proc:
        try:
            with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|") as contents:
                for member in contents:
                    path = PurePosixPath(member.name)
                    if path.is_absolute() or ".." in path.parts:
                        raise ValueError("コンテナの保存データに不正なパスがあります。")
                    data = contents.extractfile(member) if member.isfile() else None
                    member.name = str(PurePosixPath(prefix) / path)
                    if member.islnk():
                        member.linkname = str(PurePosixPath(prefix) / member.linkname)
                    member.pax_headers.pop("path", None)
                    member.pax_headers.pop("linkpath", None)
                    filtered = _write_filter(member)
                    if filtered is not None:
                        archive.addfile(filtered, data)
                # The engine may still be writing tar padding after the end marker.
                while proc.stdout.read(1024 * 1024):
                    pass
        except BaseException:
            proc.kill()
            raise
        if proc.wait():
            errors.seek(0)
            raise RuntimeError(f"{name} の保存データを取得できません: {errors.read(4096).decode(errors='replace')}")


def _archive_app(runtime: ContainerRuntime, folder: Path, archive: tarfile.TarFile) -> None:
    name = folder.name
    prefix = f"apps/{name}"
    mounts = {volume["host"]: volume["container"] for volume in runtime._state["apps"][name].get("volumes", [])}
    archive.add(folder, arcname=prefix, recursive=False, filter=_write_filter)
    for child in sorted(folder.iterdir()):
        target = f"{prefix}/{child.name}"
        if child.name in mounts and not _readable_tree(child):
            _copy_volume(runtime, name, mounts[child.name], target, archive)
        else:
            archive.add(child, arcname=target, filter=_write_filter)


def write_backup(runtime: ContainerRuntime, target: BinaryIO) -> None:
    with runtime._lock, tarfile.open(fileobj=target, mode="w:gz", compresslevel=3) as archive:
        if shutil.disk_usage(runtime.data_dir).free < 8 * 1024 * 1024:
            raise RuntimeError("バックアップを作成するためのディスク空き容量が不足しています。")
        apps = []
        for app in runtime._state["apps"].values():
            name = app["name"]
            status = runtime._live_container_status(name)
            if status in ("unknown", "paused", "restarting", "removing"):
                raise RuntimeError(f"{name} の状態を確定できません。状態を確認してから再実行してください。")
            settings = {field: app.get(field) for field in ("name", "template_id", "image", "port", "container_port",
                                                             "category", "display_name", "env")}
            settings["start"] = status == "running"
            if app.get("template_id") == "adguard-home":
                settings["extra_ports"] = app["extra_ports"]
            apps.append(settings)
        data = json.dumps({"format": FORMAT, "apps": apps}, ensure_ascii=False).encode()
        if len(data) > MAX_MANIFEST:
            raise ValueError("バックアップに含まれるアプリ設定が大きすぎます。")
        manifest = tarfile.TarInfo("manifest.json")
        manifest.size = len(data)
        archive.addfile(manifest, io.BytesIO(data))

        for settings in apps:
            name = settings["name"]
            folder = runtime.apps_dir / name
            if not folder.is_dir() or folder.is_symlink():
                raise RuntimeError(f"{name} のデータフォルダを確認してください。")
            if shutil.disk_usage(runtime.data_dir).free < 8 * 1024 * 1024:
                raise RuntimeError("バックアップを作成するためのディスク空き容量が不足しています。")
            should_resume = settings["start"]
            if should_resume:
                _container_action(runtime, "stop", name)
            try:
                _archive_app(runtime, folder, archive)
            finally:
                if should_resume:
                    _container_action(runtime, "start", name)


def _container_action(runtime: ContainerRuntime, action: str, name: str) -> None:
    result = runtime._run_cmd([action, f"pideck-{name}"], timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"{name} の {action} に失敗しました: {result.stderr.strip()}")


def _manifest(archive: tarfile.TarFile) -> dict[str, dict]:
    first = archive.next()
    if first is None or first.name != "manifest.json" or not first.isfile() or first.size > MAX_MANIFEST:
        raise ValueError("有効な PiDeck データバックアップを選んでください。")
    manifest = json.load(archive.extractfile(first))
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT or not isinstance(manifest.get("apps"), list):
        raise ValueError("このバックアップの形式に対応していません。")
    apps = {}
    for app in manifest["apps"]:
        name = app.get("name") if isinstance(app, dict) else None
        if not isinstance(name, str) or name != sanitize_name(name) or name in apps:
            raise ValueError("バックアップのアプリ名が不正です。")
        if not isinstance(app.get("start"), bool):
            raise ValueError("バックアップの起動状態が不正です。")
        apps[name] = app
    return apps


def _restore_metadata(path: Path, member: tarfile.TarInfo) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chown(path, member.uid, member.gid, follow_symlinks=False)
    if not member.issym():
        path.chmod(member.mode & 0o777)
        os.utime(path, (member.mtime, member.mtime))


def _unpack(archive: tarfile.TarFile, stage: Path, apps: dict[str, dict]) -> None:
    seen = set()
    directories = []
    links = []
    free = shutil.disk_usage(stage).free
    count = 0
    while member := archive.next():
        count += 1
        if count > MAX_BACKUP_MEMBERS:
            raise ValueError("バックアップ内のファイル数が上限を超えています。")
        _safe_member(member)
        path = PurePosixPath(member.name)
        if path.parts[1] not in apps or path in seen or (len(path.parts) == 2 and not member.isdir()):
            raise ValueError("バックアップのファイル一覧が不正です。")
        seen.add(path)
        dest = stage.joinpath(*path.parts[1:])
        if member.isdir():
            dest.mkdir(parents=True, exist_ok=True)
            directories.append((dest, member))
        elif member.issym() or member.islnk():
            links.append((dest, member))
        else:
            if member.size > free:
                raise ValueError("復元に必要なディスクの空き容量がありません。")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with archive.extractfile(member) as data, dest.open("xb") as out:
                while chunk := data.read(1024 * 1024):
                    free -= len(chunk)
                    if free < 0:
                        raise ValueError("復元に必要なディスクの空き容量がありません。")
                    out.write(chunk)
            _restore_metadata(dest, member)
    # Create links after writing files so extraction never follows an archive symlink.
    for dest, member in links:
        app_root = stage / dest.relative_to(stage).parts[0]
        if dest.parent.resolve() != dest.parent:
            raise ValueError("リンク配下への復元には対応していません。")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if member.islnk():
            target = stage.joinpath(*PurePosixPath(member.linkname).parts[1:])
            if not target.is_file() or target.resolve() != target or not target.is_relative_to(app_root):
                raise ValueError("バックアップ内のハードリンクが不正です。")
            os.link(target, dest)
        else:
            dest.symlink_to(member.linkname)
        _restore_metadata(dest, member)
    for dest, member in links:
        app_root = stage / dest.relative_to(stage).parts[0]
        if member.issym() and not dest.resolve().is_relative_to(app_root):
            raise ValueError("アプリのデータ領域外を指すリンクが含まれています。")
    for dest, member in reversed(directories):
        _restore_metadata(dest, member)
    if any(not (stage / name).is_dir() for name in apps):
        raise ValueError("バックアップにアプリのデータフォルダがありません。")


def restore_backup(runtime: ContainerRuntime, source: BinaryIO) -> dict:
    with tempfile.TemporaryDirectory(prefix=".pideck-restore-", dir=runtime.apps_dir) as tmp:
        stage = Path(tmp)
        try:
            with gzip.GzipFile(fileobj=source) as decoded:
                with tarfile.open(fileobj=decoded, mode="r|") as archive:
                    apps = _manifest(archive)
                    _unpack(archive, stage, apps)
                while decoded.read(1024 * 1024):
                    pass  # Verify the gzip trailer before changing the app registry.
        except (
            tarfile.TarError,
            gzip.BadGzipFile,
            zlib.error,
            EOFError,
            TypeError,
            OverflowError,
            RuntimeError,
            FileExistsError,
            IsADirectoryError,
            NotADirectoryError,
        ) as exc:
            raise ValueError("バックアップを読み取れません。") from exc
        restored = []
        skipped = []
        with runtime._lock:
            for name, settings in apps.items():
                target = runtime.apps_dir / name
                if target.exists() or target.is_symlink() or name in runtime._state["apps"]:
                    skipped.append({"name": name, "reason": "同名のアプリまたは保存データがあります。"})
                    continue
                try:
                    (stage / name).rename(target)
                    try:
                        runtime.install_from_backup(settings, full=True)
                    except Exception:
                        target.rename(stage / name)
                        raise
                    restored.append(name)
                except (OSError, RuntimeError, ValueError, TypeError, AttributeError) as exc:
                    skipped.append({"name": name, "reason": str(exc)})
        return {"imported": restored, "skipped": skipped}
