"""Open a local PiDeck dashboard from the Linux applications menu."""
import errno
import json
import os
import signal
import subprocess
import sys
import tkinter as tk
import webbrowser
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from tkinter import ttk

PORT = 8090
URL = f"http://127.0.0.1:{PORT}"
SERVER = Path(__file__).with_name("server.py")
PACKAGE = "https://github.com/Naya-Kami/Pi-Deck/raw/refs/heads/main/pideck-desktop.deb"


def dashboard_is_ready():
    connection = HTTPConnection("127.0.0.1", PORT, timeout=0.5)
    try:
        connection.request("GET", "/api/health")
        response = connection.getresponse()
        if response.status != 200:
            return False
        info = json.loads(response.read(4096))
        return (isinstance(info, dict) and info.get("ok") is True
                and info.get("engine") in ("docker", "podman", "unavailable")
                and isinstance(info.get("version"), str))
    except (OSError, HTTPException, ValueError, UnicodeError):
        return False
    finally:
        connection.close()


class Launcher:
    def __init__(self, window):
        self.window = window
        self.server = None
        self.log_path = None
        window.title("PiDeck")
        panel = ttk.Frame(window, padding=24)
        panel.pack(fill="both", expand=True)
        ttk.Label(panel, text="PiDeck 管理画面", font=("sans-serif", 16)).pack(anchor="w")
        self.message = tk.StringVar(value="この本体の PiDeck を確認しています…")
        ttk.Label(panel, textvariable=self.message, wraplength=400, justify="left").pack(anchor="w", pady=14)
        self.open_button = ttk.Button(panel, text="管理画面を開く", command=self.open_browser, state="disabled")
        self.open_button.pack(anchor="w")
        self.download_button = ttk.Button(panel, text="デスクトップ版を再取得", command=lambda: webbrowser.open(PACKAGE))
        self.close_button = ttk.Button(panel, text="閉じる", command=self.close)
        self.close_button.pack(anchor="e", pady=(16, 0))
        window.protocol("WM_DELETE_WINDOW", self.close)
        window.after(50, self.start)

    def start(self):
        try:
            from readiness import check_files

            files, _ = check_files(SERVER.parent)
            missing = [item["name"] for item in files if not item["ok"]]
        except (ImportError, SyntaxError):
            missing = ["readiness.py"]
        if missing:
            self.message.set(f"配布ファイルを確認できません。デスクトップ版を入れ直してください。\n{', '.join(missing)}")
            self.download_button.pack(anchor="w", pady=(8, 0))
            return
        if dashboard_is_ready():
            self.ready()
            return
        try:
            state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "pideck"
            state.mkdir(parents=True, mode=0o700, exist_ok=True)
            self.log_path = state / "startup.log"
            if self.log_path.is_symlink():
                raise OSError("startup.log にシンボリックリンクは使用できません。")
            with self.log_path.open("w", encoding="utf-8") as log:
                os.chmod(self.log_path, 0o600)
                self.server = subprocess.Popen(
                    [sys.executable, "-u", str(SERVER), "--host", "127.0.0.1", "--port", str(PORT)],
                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                )
        except OSError as error:
            self.message.set(f"起動できませんでした。保存先の空き容量と書き込み権限を確認してください。\n{error}")
            return
        self.close_button.configure(text="PiDeck を終了")
        self.message.set("アプリを動かすソフトを確認中です。準備ができるとブラウザが開きます。")
        self.wait_for_server()

    def wait_for_server(self):
        if self.server.poll() is not None:
            self.server = None
            self.close_button.configure(text="閉じる")
            if dashboard_is_ready():
                self.ready()
                return
            try:
                detail = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-1]
            except (IndexError, OSError):
                detail = ""
            if f"[Errno {errno.EADDRINUSE}]" in detail:
                detail = f"{PORT} 番を別のアプリが使用しています。そのアプリのポート設定を確認してください。"
            self.message.set(f"管理画面を起動できませんでした。\n{detail}\n起動記録は {self.log_path} にあります。")
        elif dashboard_is_ready():
            self.ready()
        else:
            self.window.after(300, self.wait_for_server)

    def ready(self):
        self.open_button.configure(state="normal")
        self.message.set("このウィンドウを開いたまま、ブラウザで管理してください。" if self.server
                         else "すでに起動している PiDeck の管理画面を開きます。")
        self.open_browser()

    def open_browser(self):
        if not webbrowser.open(URL):
            self.message.set(f"ブラウザのアドレス欄に {URL} を入力してください。")

    def close(self):
        if self.server and self.server.poll() is None:
            self.server.send_signal(signal.SIGINT)
            try:
                self.server.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.server.terminate()
                try:
                    self.server.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.server.kill()
        self.window.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    Launcher(root)
    root.mainloop()
