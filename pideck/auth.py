#!/usr/bin/env python3
"""
PiDeck Optional Local Passcode / Password Authentication (v1.2).
Thread-safe PBKDF2-HMAC-SHA256 + random salt + atomic config writes +
HttpOnly sessions + per-IP brute-force rate limiting.
"""

import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional

SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours
RATE_LIMIT_WINDOW_SEC = 60
RATE_LIMIT_MAX_ATTEMPTS = 5
MAX_PASSWORD_CHARS = 256
MAX_SESSIONS = 128
MAX_FAILED_IPS = 1024


class AuthManager:
    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.password_required = False
        self._lock = threading.RLock()
        self.sessions: Dict[str, float] = {}
        self._failed_attempts: Dict[str, List[float]] = {}
        self._load()

    def _load(self) -> None:
        with self._lock:
            if self.config_path.exists() and not self.config_path.is_symlink():
                try:
                    if (self.config_path.stat().st_mode & 0o077) != 0:
                        self.config_path.chmod(0o600)
                except OSError:
                    pass
                try:
                    data = json.loads(self.config_path.read_text(encoding="utf-8"))
                    self._enabled: bool = bool(data.get("enabled", False))
                    self.salt: str = str(data.get("salt", ""))
                    self.password_hash: str = str(data.get("password_hash", ""))
                    return
                except Exception:
                    pass
            self._enabled = False
            self.salt = ""
            self.password_hash = ""

    @property
    def enabled(self) -> bool:
        with self._lock:
            if self.password_required and not self._enabled:
                # The local setup command can initialize a running LAN server.
                self._load()
            return self._enabled

    def _save(self, enabled: bool, salt: str, password_hash: str) -> None:
        if not self.config_path.parent.exists():
            self.config_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        payload = {"enabled": enabled, "salt": salt, "password_hash": password_hash}
        fd, tmp = tempfile.mkstemp(prefix=".pideck-auth-", dir=self.config_path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.config_path)
        finally:
            Path(tmp).unlink(missing_ok=True)
        self._enabled = enabled
        self.salt = salt
        self.password_hash = password_hash
        self.sessions.clear()
        self._failed_attempts.clear()

    @staticmethod
    def _hash_password(password: str, salt_hex: str) -> str:
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            200_000,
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
        if not isinstance(password, str) or len(password) < 4:
            raise ValueError("パスワードは4文字以上にしてください。")
        if len(password) > MAX_PASSWORD_CHARS:
            raise ValueError(f"パスワードが長すぎます（{MAX_PASSWORD_CHARS}文字以内）。")
        with self._lock:
            salt = secrets.token_hex(16)
            self._save(True, salt, self._hash_password(password, salt))

    def disable(self) -> None:
        with self._lock:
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
        if not enabled:
            return not password_required
        if not salt or not password_hash:
            return False
        candidate = self._hash_password(password, salt)
        return hmac.compare_digest(candidate, password_hash)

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
