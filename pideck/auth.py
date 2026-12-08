#!/usr/bin/env python3
"""
PiDeck Optional Local Passcode / Password Authentication (v1.2).
Thread-safe PBKDF2-HMAC-SHA256 + random salt + atomic config writes +
bearer sessions + per-IP brute-force rate limiting.
"""

import hashlib
import hmac
import json
import os
import re
import stat
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours
RATE_LIMIT_WINDOW_SEC = 60
RATE_LIMIT_MAX_ATTEMPTS = 5
MIN_PASSWORD_CHARS = 15
MAX_PASSWORD_CHARS = 256
LEGACY_ITERATIONS = 200_000
HASH_ITERATIONS = 600_000
MAX_SESSIONS = 128
MAX_FAILED_IPS = 1024


def _stamp(info):
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size)


class AuthConfigError(RuntimeError):
    pass


class LoginRateLimited(Exception):
    pass


class AuthManager:
    def __init__(self, config_path: Path, *, local_initialization: bool = False):
        self.config_path = config_path
        self._marker = config_path.with_suffix(".initialized")
        self._local_initialization = local_initialization
        self.password_required = False
        self._lock = threading.RLock()
        self.sessions: Dict[str, float] = {}
        self._failed_attempts: Dict[str, List[float]] = {}
        self._enabled = False
        self.salt = self.password_hash = ""
        self.iterations = HASH_ITERATIONS
        self._config_stamp = None
        self._seen_config = False
        self._load()

    def _load(self) -> None:
        # Check for atomic replacements from local setup, even on loopback.
        with self._lock:
            try:
                try:
                    info = self.config_path.lstat()
                except FileNotFoundError:
                    if self._seen_config or (not self._local_initialization and os.path.lexists(self._marker)):
                        raise
                    return
                self._seen_config = True
                stamp = _stamp(info)
                if stamp == self._config_stamp:
                    return
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("通常の認証ファイルが必要です。")
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                with os.fdopen(os.open(self.config_path, flags), "rb") as stream:
                    opened = os.fstat(stream.fileno())
                    if not os.path.samestat(info, opened):
                        raise ValueError("認証ファイルが読み込み中に変更されました。")
                    raw = stream.read(4097)
                    if len(raw) > 4096:
                        raise ValueError("認証ファイルのサイズが不正です。")
                    data = json.loads(raw)
                    if not isinstance(data, dict) or type(data.get("enabled")) is not bool:
                        raise ValueError("認証設定の形式が不正です。")
                    enabled = data["enabled"]
                    salt, digest = data.get("salt", ""), data.get("password_hash", "")
                    iterations = data.get("iterations", LEGACY_ITERATIONS)
                    if type(iterations) is not int or iterations not in (LEGACY_ITERATIONS, HASH_ITERATIONS):
                        raise ValueError("認証設定の反復回数が不正です。")
                    if enabled:
                        if not (re.fullmatch(r"[a-fA-F0-9]{32}", salt) and re.fullmatch(r"[a-fA-F0-9]{64}", digest)):
                            raise ValueError("認証設定のハッシュが不正です。")
                    elif salt != "" or digest != "":
                        raise ValueError("無効な認証設定に資格情報が残っています。")
                    if info.st_mode & 0o077 and hasattr(os, "fchmod"):
                        os.fchmod(stream.fileno(), 0o600)
                        stamp = _stamp(os.fstat(stream.fileno()))
                if enabled:
                    self._mark_initialized()
                self._enabled, self.salt, self.password_hash = enabled, salt, digest.lower()
                self.iterations = iterations
                self._config_stamp = stamp
                self.sessions.clear()
            except (OSError, TypeError, ValueError, RecursionError) as exc:
                self.sessions.clear()
                self._config_stamp = None
                raise AuthConfigError(f"認証設定を読み込めません。Pi 本体で {self.config_path} を確認してください。") from exc

    @property
    def enabled(self) -> bool:
        with self._lock:
            self._load()
            return self._enabled

    def _mark_initialized(self) -> None:
        # A missing password file after a restart must not look like a new install.
        try:
            fd = os.open(self._marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return
        os.close(fd)

    def _save(self, enabled: bool, salt: str, password_hash: str) -> None:
        if not self.config_path.parent.exists():
            self.config_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = {"enabled": enabled, "salt": salt, "password_hash": password_hash, "iterations": HASH_ITERATIONS}
        fd, tmp = tempfile.mkstemp(prefix=".pideck-auth-", dir=self.config_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2)
            os.chmod(tmp, 0o600)
            if enabled:
                self._mark_initialized()
            os.replace(tmp, self.config_path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        self._config_stamp = None
        self._load()
        self._failed_attempts.clear()

    @staticmethod
    def _hash_password(password: str, salt_hex: str, iterations: int = HASH_ITERATIONS) -> str:
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            iterations,
        )
        return dk.hex()

    def is_rate_limited(self, client_ip: str) -> bool:
        now = time.time()
        with self._lock:
            recent = [t for t in self._failed_attempts.get(client_ip, []) if now - t < RATE_LIMIT_WINDOW_SEC]
            if recent:
                self._failed_attempts[client_ip] = recent
            else:
                self._failed_attempts.pop(client_ip, None)
            return len(recent) >= RATE_LIMIT_MAX_ATTEMPTS

    def record_failed_login(self, client_ip: str) -> None:
        now = time.time()
        with self._lock:
            if client_ip not in self._failed_attempts and len(self._failed_attempts) >= MAX_FAILED_IPS:
                stale = [
                    ip for ip, ts in self._failed_attempts.items()
                    if not any(now - t < RATE_LIMIT_WINDOW_SEC for t in ts)
                ]
                for ip in stale:
                    self._failed_attempts.pop(ip, None)
                if len(self._failed_attempts) >= MAX_FAILED_IPS:
                    oldest_ip = min(self._failed_attempts, key=lambda ip: max(self._failed_attempts[ip], default=0.0))
                    self._failed_attempts.pop(oldest_ip, None)
            recent = [t for t in self._failed_attempts.get(client_ip, []) if now - t < RATE_LIMIT_WINDOW_SEC]
            recent.append(now)
            self._failed_attempts[client_ip] = recent

    def clear_failed_logins(self, client_ip: str) -> None:
        with self._lock:
            self._failed_attempts.pop(client_ip, None)

    def set_password(self, password: str) -> None:
        if not isinstance(password, str) or len(password) < MIN_PASSWORD_CHARS:
            raise ValueError("パスワードは15文字以上にしてください。")
        if len(password) > MAX_PASSWORD_CHARS:
            raise ValueError(f"パスワードが長すぎます（{MAX_PASSWORD_CHARS}文字以内）。")
        with self._lock:
            self._load()
            salt = secrets.token_hex(16)
            self._save(True, salt, self._hash_password(password, salt))

    def disable(self) -> None:
        with self._lock:
            self._load()
            if self.password_required:
                raise ValueError("LAN からの管理にはパスワードが必要です。")
            self._save(False, "", "")

    def verify_password(self, password: str) -> bool:
        if not isinstance(password, str) or len(password) > MAX_PASSWORD_CHARS:
            return False
        with self._lock:
            enabled = self.enabled
            password_required = self.password_required
            salt = self.salt
            password_hash = self.password_hash
            iterations = self.iterations
        if not enabled:
            return not password_required
        if not salt or not password_hash:
            return False
        try:
            candidate = self._hash_password(password, salt, iterations)
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(candidate, password_hash)

    def login(self, password: str, client_ip: str) -> Optional[str]:
        with self._lock:
            if self.is_rate_limited(client_ip):
                raise LoginRateLimited()
            if self.setup_required:
                return None
            self._load()
            # Reserve the attempt before hashing so concurrent requests share the limit.
            self.record_failed_login(client_ip)
            stamp = self._config_stamp
        if not self.verify_password(password):
            return None
        with self._lock:
            self._load()
            if stamp != self._config_stamp:
                return None
            if self._enabled and self.iterations == LEGACY_ITERATIONS:
                salt = secrets.token_hex(16)
                self._save(True, salt, self._hash_password(password, salt))
            self.clear_failed_logins(client_ip)
            return self.create_session()

    def configure(self, enabled: bool, current_password: str, new_password: str, client_ip: str) -> Optional[str]:
        with self._lock:
            if not enabled and self.password_required:
                raise ValueError("LAN からの管理にはパスワードが必要です。")
            if self.enabled:
                if self.is_rate_limited(client_ip):
                    raise LoginRateLimited()
                if not self.verify_password(current_password):
                    self.record_failed_login(client_ip)
                    raise ValueError("現在のパスワードを確認してください。")
            if enabled:
                self.set_password(new_password)
                return self.create_session()
            self.disable()
            return None

    def create_session(self) -> str:
        now = time.time()
        with self._lock:
            self.sessions = {k: exp for k, exp in self.sessions.items() if exp > now}
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = min(self.sessions, key=self.sessions.get)
                self.sessions.pop(oldest, None)
            token = secrets.token_urlsafe(32)
            self.sessions[token] = now + SESSION_TTL_SECONDS
            return token

    def validate_session(self, token: Optional[str]) -> bool:
        with self._lock:
            if not self.enabled:
                return not self.password_required
            if not token:
                return False
            expiry = self.sessions.get(token)
            if not expiry:
                return False
            if time.time() > expiry:
                self.sessions.pop(token, None)
                return False
            return True

    @property
    def setup_required(self) -> bool:
        return self.password_required and not self.enabled

    def revoke_session(self, token: Optional[str]) -> None:
        with self._lock:
            if token:
                self.sessions.pop(token, None)
