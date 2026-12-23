#!/usr/bin/env pythonw
"""Open Crit & Quip Studio: make sure the headless studio server (8770) and the
approval board (8765) are up, then show the studio page in the default browser."""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import webbrowser
from pathlib import Path

HERE = Path(__file__).resolve().parent
DAILY = HERE.parent / "daily_clips"
LOGS = DAILY / "appdata" / "logs"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def server_url() -> str | None:
    for port in [8770, *range(8771, 8790)]:
        if port_in_use(port):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/studio", timeout=3) as r:
                    if r.status == 200:
                        return f"http://127.0.0.1:{port}/"
            except Exception:
                pass
    return None


def board_running() -> str | None:
    cands: list[str] = []
    try:
        u = (LOGS / "server_url.txt").read_text(encoding="utf-8").strip()
        if u:
            cands.append(u.split("?")[0].rstrip("/"))
    except OSError:
        pass
    if "http://127.0.0.1:8765" not in cands:
        cands.append("http://127.0.0.1:8765")
    for base in cands:
        try:
            with urllib.request.urlopen(base + "/api/state", timeout=1) as r:
                if r.status == 200:
                    return base
        except Exception:
            pass
    for port in range(8765, 8790):
        base = f"http://127.0.0.1:{port}"
        if base in cands:
            continue
        try:
            with urllib.request.urlopen(base + "/api/state", timeout=0.5) as r:
                if r.status == 200:
                    return base
        except Exception:
            pass
    return None


def spawn(args: list[str], cwd: Path) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)
    logf = open(LOGS / "studio_launch.log", "a", encoding="utf-8")
    subprocess.Popen(args, cwd=str(cwd), stdout=logf, stderr=logf, stdin=subprocess.DEVNULL,
                     creationflags=NO_WINDOW, close_fds=True)


def main() -> int:
    url = server_url()
    if url is None:
        spawn([sys.executable, str(HERE / "studio_server.py"), "--no-open"], HERE)
        for _ in range(40):
            time.sleep(0.25)
            url = server_url()
            if url:
                break
    if url is None:
        url = "http://127.0.0.1:8770/"
    # the studio server also brings the approval board up on its own; the board
    # may bind the next free port (8765 is sometimes reserved by Windows), so
    # check the URL it recorded in server_url.txt plus the usual range.
    if board_running() is None:
        if (DAILY / "launch_daily_clips.pyw").exists():
            spawn([sys.executable, str(DAILY / "launch_daily_clips.pyw"), "--no-browser"], DAILY)
            for _ in range(40):
                time.sleep(0.25)
                if board_running():
                    break
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    try:
        (LOGS / "studio_url.txt").write_text(url, encoding="utf-8")
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
