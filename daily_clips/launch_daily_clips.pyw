"""Crit & Quip — Daily Clips launcher (pythonw, no console window).

Starts the paste-window server (if not already running) and opens the
approval board in the default browser. Run at logon by the
"Crit and Quip - Daily Clips" Startup shortcut, by the Desktop shortcut,
or by start_daily_clips.bat.

Behaviour:
  * If a paste-window server is already running, just open its URL (never
    start a second server).
  * Otherwise start one detached (no console), wait for it to answer, then
    open the URL it actually bound to.
"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PORT = 8765

HERE = Path(__file__).resolve().parent
APP = HERE / "appdata"
LOGS = APP / "logs"
PORT_FILE = LOGS / "server_url.txt"
DEFAULT_URL = "http://127.0.0.1:8765/"
PYTHONW = Path(sys.executable)
if PYTHONW.name.lower() == "python.exe":
    cand = PYTHONW.with_name("pythonw.exe")
    if cand.exists():
        PYTHONW = cand


def server_up(url: str) -> bool:
    try:
        with urllib.request.urlopen(url + "api/state", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def read_url() -> str:
    try:
        u = PORT_FILE.read_text(encoding="utf-8").strip()
        if u:
            return u if u.endswith("/") else u + "/"
    except OSError:
        pass
    return DEFAULT_URL


def find_running() -> str | None:
    """URL of an already-running paste window, or None."""
    seen: list[str] = []
    for cand in (read_url(), DEFAULT_URL):
        if cand not in seen:
            seen.append(cand)
    for cand in seen:
        if server_up(cand):
            return cand
    # Fallback: the server may have bound the next free port.
    for p in range(8765, 8790):
        cand = f"http://127.0.0.1:{p}/"
        if cand not in seen and server_up(cand):
            return cand
    return None


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def read_token() -> str:
    """Access token from appdata/access.json (so the board opens authenticated)."""
    try:
        import json as _json
        acc = _json.loads((APP / "access.json").read_text(encoding="utf-8"))
        return str(acc.get("token") or "").strip()
    except Exception:
        return ""


def with_token(url: str) -> str:
    tok = read_token()
    if not tok or "token=" in url:
        return url
    sep = "&" if "?" in url else "?"
    return f"{url}{sep}token={tok}"


def main() -> int:
    LOGS.mkdir(parents=True, exist_ok=True)
    url = find_running()
    if url is None:
        # Only start one if nobody else is already starting/holding the default port.
        if not port_in_use(PORT):
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            log = open(LOGS / "paste_window.log", "a", encoding="utf-8")
            subprocess.Popen([str(PYTHONW), str(HERE / "paste_window.py"), "--no-browser"],
                             cwd=str(HERE), stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                             creationflags=flags, close_fds=True)
        for _ in range(120):  # up to ~30 s
            url = find_running()
            if url:
                break
            time.sleep(0.25)
    if not url:
        # Last resort: open the default URL anyway so the user sees something actionable.
        import webbrowser
        webbrowser.open(with_token(DEFAULT_URL))
        return 1
    import webbrowser
    webbrowser.open(with_token(url))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
