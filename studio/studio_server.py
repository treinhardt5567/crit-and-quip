#!/usr/bin/env python3
"""Crit & Quip Studio — standalone local hub ("the studio", not the Space RS office).

One place for the three jobs of the channel:
  FIND     paste YouTube links / recordings, or search a phrase across the archive
  REFINE   review clips one at a time; the clip desk opens the approval board (port 8765)
  PUBLISH  today's clip, the daily schedule, copy-ready titles/descriptions, upload folder

Runs headless on http://127.0.0.1:8770 (next free port if taken) and proxies the
approval board API so both apps always show the same live state.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
DAILY = PROJECT / "daily_clips"
APP = DAILY / "appdata"
PENDING = APP / "Pending approval"
OUTPUT = APP / "Output"
LOGS = APP / "logs"
WEB = HERE / "web"
BOARD = "http://127.0.0.1:8765"
PORT_DEFAULT = 8770


def _resolve_board() -> str:
    """Find the approval board: its recorded URL first, then the 8765..8789 range."""
    cands: list[str] = []
    try:
        u = (APP / "logs" / "server_url.txt").read_text(encoding="utf-8").strip()
        if u:
            cands.append(u.split("?")[0].rstrip("/"))
    except OSError:
        pass
    if "http://127.0.0.1:8765" not in cands:
        cands.append("http://127.0.0.1:8765")
    for port in range(8766, 8790):
        base = f"http://127.0.0.1:{port}"
        if base not in cands:
            cands.append(base)
    for base in cands:
        try:
            with urllib.request.urlopen(base + "/api/state", timeout=0.6) as r:
                if r.status == 200:
                    return base
        except Exception:
            continue
    return cands[0]


BOARD = _resolve_board()


def ensure_dirs() -> None:
    for d in (LOGS, PENDING, OUTPUT, APP / "queue"):
        d.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOGS / "studio.log", "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


def board_token() -> str:
    """Access token for the approval board (appdata/access.json), if it is token-locked."""
    try:
        return str(json.loads((APP / "access.json").read_text(encoding="utf-8")).get("token") or "")
    except Exception:
        return ""


def board_call(path: str, method: str = "GET", body: dict | None = None, timeout: float = 15.0, _retry: bool = True) -> tuple[int, bytes]:
    global BOARD
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    tok = board_token()
    if tok:
        headers["X-CQ-Token"] = tok
    req = urllib.request.Request(BOARD + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()
    except Exception:
        if _retry:
            # board may have rebound to another port -> re-resolve once
            new_board = _resolve_board()
            if new_board != BOARD:
                BOARD = new_board
                return board_call(path, method, body, timeout, _retry=False)
        return 502, b'{"error":"approval board not reachable"}'


def board_raw(path: str, headers: dict | None = None, timeout: float = 30.0) -> tuple[int, dict, bytes]:
    """GET raw bytes from the board (clips/thumbs), preserving Range + headers."""
    h = dict(headers or {})
    tok = board_token()
    if tok:
        h["X-CQ-Token"] = tok
    req = urllib.request.Request(BOARD + path, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()
    except Exception:
        return 502, {}, b""


def board_up() -> bool:
    try:
        with urllib.request.urlopen(BOARD + "/api/state", timeout=2) as r:
            return r.status == 200
    except Exception:
        return False


def ensure_board() -> None:
    """If the approval board (8765) isn't running, start it headless via its launcher."""
    if board_up():
        return
    launcher = DAILY / "launch_daily_clips.pyw"
    if launcher.exists():
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
            subprocess.Popen([sys.executable, str(launcher), "--no-browser"], cwd=str(DAILY),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                             creationflags=flags, close_fds=True)
        except Exception as exc:
            log(f"ensure_board: {exc}")


def full_state() -> dict:
    status, raw = board_call("/api/state")
    try:
        st = json.loads(raw.decode("utf-8"))
    except Exception:
        st = {"error": "approval board offline", "pending": [], "decided": [], "jobs": [], "history": [], "days": [], "today": None}
    tok = board_token()
    st["board"] = {"url": BOARD + "/" + ("?token=" + urllib.parse.quote(tok) if tok else ""), "up": status == 200}
    st["paths"] = {"studio": str(HERE), "pending": str(PENDING), "output": str(OUTPUT), "project": str(PROJECT)}
    # recent renders (for the publish bin)
    try:
        recent = sorted([p for p in OUTPUT.iterdir() if p.is_dir()], key=lambda p: p.stat().st_mtime, reverse=True)[:8]
        st["recent_output"] = [{"name": p.name, "path": str(p), "when": time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))} for p in recent]
    except OSError:
        st["recent_output"] = []
    return st


def _tail(path: Path, n: int = 40) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 24000))
            lines = fh.read().splitlines()
        return lines[-n:]
    except OSError:
        return []


def activity() -> dict:
    """Live working status: daemon heartbeat, current job, queue, upload state and recent log lines."""
    out: dict = {"now": time.strftime("%Y-%m-%d %H:%M:%S"), "ts": time.time()}
    # daemon state (queue_daemon writes state.json: daemon_pid, heartbeat, current, paused)
    st = _read_json_any(APP / "state.json")
    beat = st.get("heartbeat")
    alive = False
    if isinstance(beat, (int, float)):
        alive = (time.time() - beat) < 45
    if not alive and st.get("daemon_pid"):
        alive = _pid_alive(int(st.get("daemon_pid")))
    cur = st.get("current") or {}
    out["daemon"] = {
        "pid": st.get("daemon_pid"), "alive": alive, "paused": bool(st.get("paused")),
        "heartbeat_ago": round(time.time() - beat, 1) if isinstance(beat, (int, float)) else None,
        "started": st.get("started"),
        "current": {"name": cur.get("name"), "job_id": cur.get("job_id"),
                    "status": cur.get("status"), "source": cur.get("source"),
                    "progress": cur.get("progress"), "phase": cur.get("phase"),
                    "started": cur.get("started")} if isinstance(cur, dict) and cur else None,
    }
    # queue files: jobs folder + outputs
    jobs = []
    try:
        for f in sorted((APP / "jobs").glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:20]:
            j = _read_json_any(f)
            jobs.append({"name": j.get("name") or f.stem, "status": j.get("status"),
                         "label": j.get("label"), "created": j.get("created")})
    except Exception:
        pass
    out["jobs"] = jobs
    out["log"] = _tail(LOGS / "daemon.log", 30)
    out["upload_log"] = []
    try:
        uf = APP / "upload_state.json"
        up = _read_json_any(uf)
        out["upload"] = {"day": up.get("day"), "count": up.get("count"), "per_day": up.get("per_day"),
                         "last_try": up.get("last_try"), "last_error": up.get("last_error"),
                         "last_result": up.get("last_result")}
    except Exception:
        out["upload"] = {}
    # upload history records (newest first)
    try:
        recs = _read_json_any(APP / "uploads.json") or {}
        rows = []
        for k, v in recs.items():
            if not isinstance(v, dict):
                continue
            rows.append({"key": k, "title": v.get("title"), "video_id": v.get("video_id"),
                         "url": v.get("url"), "privacy": v.get("privacy"),
                         "at": v.get("at"), "via": v.get("via"), "ok": v.get("ok"),
                         "needs_review": v.get("needs_review"),
                         "made_public_at": v.get("made_public_at"),
                         "error": v.get("error"), "file": v.get("file")})
        rows.sort(key=lambda r: str(r.get("at") or ""), reverse=True)
        out["uploads"] = rows[:60]
        out["uploads_total"] = len(rows)
        out["uploads_public"] = sum(1 for r in rows if r.get("ok") and (r.get("privacy") == "public" or r.get("made_public_at")))
        out["uploads_unlisted"] = sum(1 for r in rows if r.get("ok") and r.get("privacy") != "public" and not r.get("made_public_at"))
        out["uploads_failed"] = sum(1 for r in rows if not r.get("ok"))
    except Exception:
        out["uploads"] = []
    # Facebook Reels mirror (same reels as YouTube): status + pending count
    try:
        sys.path.insert(0, str(HERE.parent / "daily_clips"))
        import fb_upload
        out["facebook"] = {"ok": True, **fb_upload.status(), "hint": fb_upload.auth_status().get("hint", ""),
                           "recent": [{"video_id": r.get("video_id"), "url": r.get("url"), "title": r.get("title"),
                                       "ok": r.get("ok"), "error": r.get("error"), "at": r.get("at")}
                                      for r in sorted(fb_upload.uploads().values(), key=lambda r: str(r.get("at") or ""), reverse=True)[:20]]}
    except Exception as exc:
        out["facebook"] = {"ok": False, "error": str(exc)[:160]}
    # duplicate-safe: drop log lines that are very long
    out["log"] = [ln[:240] for ln in out.get("log", [])]
    return out


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        if os.name == "nt":
            import ctypes
            SYNCHRONIZE = 0x00100000
            h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not h:
                return False
            try:
                return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def _read_json_any(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def open_path(target: str) -> str:
    target = (target or "").strip().lower()
    paths = {"pending": PENDING, "output": OUTPUT, "studio": HERE, "project": PROJECT}
    p = paths.get(target)
    if not p:
        raise ValueError("unknown target")
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.startfile(str(p))  # type: ignore[attr-defined]
        return f"opened {p}"
    except Exception:
        return f"could not open {p}"


def posts_mod():
    import importlib
    if str(DAILY) not in sys.path:
        sys.path.insert(0, str(DAILY))
    return importlib.import_module("posts_lib")


def playlist_mod():
    """Import daily_clips/playlist_scan.py (same folder as the queue daemon)."""
    import importlib
    if str(DAILY) not in sys.path:
        sys.path.insert(0, str(DAILY))
    return importlib.import_module("playlist_scan")


def editor_office_mod():
    """Import the Editor & Reviewer QA module (studio/editor_office.py)."""
    import importlib
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    return importlib.import_module("editor_office")


_AUTO_UPLOAD = {"running": False, "started_at": None, "result": None, "error": None, "lock": threading.Lock()}


def _auto_upload_worker(limit, privacy):
    global _AUTO_UPLOAD
    with _AUTO_UPLOAD["lock"]:
        _AUTO_UPLOAD["running"] = True
        _AUTO_UPLOAD["started_at"] = time.time()
        _AUTO_UPLOAD["result"] = None
        _AUTO_UPLOAD["error"] = None
    try:
        sys.path.insert(0, str(DAILY))
        import qa_gate
        import yt_upload
        import re
        st = {}
        try:
            st = json.loads((APP / "upload_state.json").read_text(encoding="utf-8"))
        except Exception:
            st = {}
        if not privacy:
            privacy = st.get("privacy") or "public"
        keys = yt_upload.pending_keys()
        clean = []
        skipped = []
        for k in keys:
            ok, reason = qa_gate.clip_ok(k)
            if ok:
                clean.append(k)
            else:
                skipped.append({"key": k, "reason": reason})
        uploaded = []
        for k in clean[:max(1, int(limit or 3))]:
            try:
                rec = yt_upload.upload_post(k, privacy=privacy)
                uploaded.append({"key": k, "ok": bool(rec.get("ok")), "video_id": rec.get("video_id"),
                                 "url": rec.get("url"), "error": rec.get("error")})
            except Exception as exc:
                uploaded.append({"key": k, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        with _AUTO_UPLOAD["lock"]:
            _AUTO_UPLOAD["result"] = {"ok": True, "considered": len(keys), "clean": len(clean),
                                      "skipped": skipped[:50], "uploaded": uploaded,
                                      "privacy": privacy}
    except Exception as exc:
        with _AUTO_UPLOAD["lock"]:
            _AUTO_UPLOAD["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        with _AUTO_UPLOAD["lock"]:
            _AUTO_UPLOAD["running"] = False


class Handler(BaseHTTPRequestHandler):
    server_version = "CritQuipStudio/1.0"
    def log_message(self, fmt, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {}

    def do_GET(self):
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        if path in ("/", "/studio.html", "/index.html"):
            try:
                return self._send(200, (WEB / "studio.html").read_bytes(), "text/html; charset=utf-8")
            except OSError:
                return self._send(500, b"studio.html missing", "text/plain")
        if path == "/api/studio":
            st = full_state()
            try:
                st["playlist"] = playlist_mod().status()
            except Exception as exc:
                st["playlist"] = {"url": "", "last_error": str(exc)}
            try:
                st["posts"] = posts_mod().generate(force=False)
            except Exception as exc:
                st["posts"] = {"ok": False, "error": str(exc), "posts": []}
            try:
                hf = APP / "history_discovery.json"
                st["history_discovery"] = json.loads(hf.read_text(encoding="utf-8")) if hf.exists() else {}
            except Exception:
                st["history_discovery"] = {}
            try:
                # Rating summary across the pending queue (for the Refine panel + header).
                pend = [p for p in st.get("pending", []) if (p.get("status") or "pending") == "pending"]
                rs = [float(p.get("rating") or 0) for p in pend if p.get("rating") is not None]
                if rs:
                    st["rating_summary"] = {"avg": round(sum(rs) / len(rs), 1),
                                            "strong": sum(1 for x in rs if x >= 7.8),
                                            "good": sum(1 for x in rs if 6.2 <= x < 7.8),
                                            "okay": sum(1 for x in rs if 4.5 <= x < 6.2),
                                            "weak": sum(1 for x in rs if x < 4.5)}
            except Exception:
                pass
            try:
                uf = APP / "upload_state.json"
                st["upload"] = json.loads(uf.read_text(encoding="utf-8")) if uf.exists() else {}
                sys.path.insert(0, str(DAILY))
                import yt_upload
                api = {"configured": False, "hint": ""}
                try:
                    import yt_api_upload
                    api = dict(yt_api_upload.auth_status())
                    api["due"] = len(yt_api_upload.due_posts())
                except Exception as exc:
                    api["hint"] = str(exc)
                browser = {"configured": True,
                           "hint": "automatic via your signed-in Edge (YouTube Studio) — no login needed"}
                st["upload"]["api"] = api
                st["upload"]["auth"] = ({"configured": True, "hint": "YouTube Data API (headless) configured"} if api.get("configured") else browser)
                recs = yt_upload.uploads()
                st["upload"]["records"] = recs
                st["upload"]["unlisted"] = sum(1 for r in recs.values()
                                               if r.get("video_id") and str(r.get("privacy") or "public") != "public"
                                               and not r.get("made_public_at"))
            except Exception as exc:
                st["upload"] = {"auth": {"configured": False, "hint": str(exc)}, "records": {}}
            return self._json(st)
        if path == "/api/activity":
            return self._json(activity())
        if path == "/api/upload/auto_clean/status":
            with _AUTO_UPLOAD["lock"]:
                return self._json({"ok": True, "running": _AUTO_UPLOAD["running"],
                                    "started_at": _AUTO_UPLOAD["started_at"],
                                    "result": _AUTO_UPLOAD["result"], "error": _AUTO_UPLOAD["error"]})
        if path == "/api/editor_office":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            force = (qs.get("refresh", ["0"])[0] == "1")
            mod = editor_office_mod()
            if force or mod.latest() is None:
                mod.start_scan(force=force)
            return self._json({"ok": True, "scanning": mod.is_scanning(), "status": mod.scan_status(), "report": mod.latest()})
        if path == "/api/playlist":
            try:
                return self._json({"ok": True, **playlist_mod().status()})
            except Exception as exc:
                return self._json({"ok": False, "error": str(exc)}, 500)
        if path.startswith("/clip/") or path.startswith("/thumb/"):
            # Proxy clip/thumbnail bytes from the approval board so the Studio works
            # regardless of which port the board ended up on. Pass Range through so
            # <video> can seek without downloading the whole file.
            headers = {}
            if self.headers.get("Range"):
                headers["Range"] = self.headers["Range"]
            status, hdrs, raw = board_raw(path, headers)
            if status in (200, 206):
                ctype = "video/mp4" if path.startswith("/clip/") else "image/jpeg"
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(raw)))
                if hdrs.get("Content-Range"):
                    self.send_header("Content-Range", hdrs["Content-Range"])
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            return self._send(status if status >= 400 else 404, b"not found", "text/plain")
        if path.startswith("/api/"):
            code, raw = board_call(path)
            return self._send(code, raw, "application/json; charset=utf-8")
        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            body = self._body()
            if path == "/api/open":
                return self._json({"ok": True, "message": open_path(str(body.get("target", "")))})
            if path == "/api/playlist":
                mod = playlist_mod()
                url = body.get("url")
                if url is not None:
                    mod.save_cfg(url=url, enabled=bool(str(url).strip()))
                if "enabled" in body:
                    mod.save_cfg(enabled=bool(body["enabled"]))
                return self._json({"ok": True, **mod.status()})
            if path == "/api/posts/generate":
                return self._json(posts_mod().generate(force=True))
            if path == "/api/posts/status":
                return self._json({"ok": True, "post": posts_mod().set_status(str(body.get("key", "")), str(body.get("status", "draft")))})
            if path == "/api/playlist_scan":
                res = playlist_mod().scan(force=True)
                return self._json(res)
            if path == "/api/channels":
                mod = playlist_mod()
                chans = mod.load_channels()
                for ch in chans:
                    if str(ch.get("name", "")).lower() == str(body.get("name", "")).lower():
                        if "handle" in body:
                            ch["handle"] = str(body["handle"]).strip()
                        if body.get("resolve") and ch.get("handle"):
                            ch["channel_id"] = mod.discover_channel_id(ch["handle"])
                        if "channel_id" in body:
                            ch["channel_id"] = str(body["channel_id"]).strip()
                        if "enabled" in body:
                            ch["enabled"] = bool(body["enabled"])
                mod.save_channels(chans)
                cfg = mod.load_cfg()
                if "channels_enabled" in body:
                    cfg["channels_enabled"] = bool(body["channels_enabled"]); mod.save_json(mod.CFG, cfg)
                if body.get("min_views") is not None:
                    cfg["min_views"] = int(body["min_views"]); mod.save_json(mod.CFG, cfg)
                if body.get("max_per_day") is not None:
                    cfg["max_per_day"] = int(body["max_per_day"]); mod.save_json(mod.CFG, cfg)
                return self._json({"ok": True, **mod.status()})
            if path == "/api/history_discover":
                # Run history-driven discovery now (uses approvals/denials to pick new sources).
                sys.path.insert(0, str(PROJECT / "daily_clips"))
                import history_discovery
                try:
                    limit = int(body.get("limit") or 3)
                except Exception:
                    limit = 3
                res = history_discovery.discover(limit=limit, use_channels=True, dry=False)
                try:
                    hf = APP / "history_discovery.json"
                    st = json.loads(hf.read_text(encoding="utf-8")) if hf.exists() else {}
                    st["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    st["last_run_ts"] = time.time()
                    st.setdefault("runs", []).append({"at": st["last_run"],
                                                      "picked": [c.get("id") for c in res.get("picked", [])],
                                                      "titles": [c.get("title") for c in res.get("picked", [])],
                                                      "queries": res.get("queries")})
                    st["runs"] = st["runs"][-30:]
                    hf.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
                return self._json({"ok": True, "picked": res.get("picked", []), "queries": res.get("queries"),
                                   "candidates": res.get("candidates"), "enqueued": res.get("enqueued", ""),
                                   "profile": res.get("profile", {})})
            if path in ("/api/upload/make_public", "/api/make_public"):
                # Turn unlisted/unposted uploads into Public on YouTube (signed-in Edge).
                sys.path.insert(0, str(DAILY))
                import yt_upload
                vid = str(body.get("video_id") or "").strip()
                if vid:
                    res = yt_upload.make_public_video_ids([vid])
                else:
                    res = yt_upload.make_public_all()
                return self._json(res)
            if path == "/api/upload":
                # Upload today's approved clip (or a specific post key) to YouTube Shorts
                # through the signed-in Edge browser session.
                sys.path.insert(0, str(DAILY))
                import yt_upload
                # Prefer the headless Data API uploader when it is configured; fall back to browser.
                try:
                    import yt_api_upload
                    if yt_api_upload.auth_status().get("configured"):
                        key = str(body.get("key") or "").strip() or None
                        privacy = str(body.get("privacy") or "public")
                        if key:
                            res = yt_api_upload.upload_post(key, privacy=privacy, dry=bool(body.get("dry")))
                        else:
                            res = yt_api_upload.upload_pending(limit=1, privacy=privacy, dry=bool(body.get("dry")))
                            if not res.get("ok"):
                                return self._json({"ok": False, "error": res.get("error") or "upload failed"})
                            done = res.get("done") or []
                            if not done and res.get("due", 0) == 0:
                                return self._json({"ok": True, "skipped": True, "message": "nothing due"})
                            res = done[0] if done else {"ok": False, "error": "upload failed"}
                        return self._json(res)
                except ImportError:
                    pass
                key = str(body.get("key") or "").strip() or None
                if not key:
                    keys = yt_upload.pending_keys()
                    key = keys[0] if keys else None
                if not key:
                    return self._json({"ok": False, "error": "no approved clip to upload — approve one on the board first"})
                privacy = str(body.get("privacy") or "public")
                if privacy not in ("private", "unlisted", "public"):
                    privacy = "public"
                res = yt_upload.upload_post(key, privacy=privacy, dry=bool(body.get("dry")))
                try:
                    uf = APP / "upload_state.json"
                    ust = json.loads(uf.read_text(encoding="utf-8")) if uf.exists() else {}
                    ust["last_try"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    ust["last_key"] = key
                    ust["last_result"] = {"ok": res.get("ok"), "video_id": res.get("video_id"), "url": res.get("url"), "error": res.get("error")}
                    if res.get("video_id"):
                        today = time.strftime("%Y-%m-%d")
                        if ust.get("day") != today:
                            ust["day"] = today
                            ust["count"] = 0
                        ust["count"] = int(ust.get("count") or 0) + 1
                    uf.write_text(json.dumps(ust, indent=2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
                return self._json(res if res.get("ok") else {
                    "ok": False, "error": res.get("error") or "upload failed"})
            if path == "/api/upload/auto_clean":
                limit = int(body.get("limit") or 3)
                privacy = body.get("privacy")
                with _AUTO_UPLOAD["lock"]:
                    if _AUTO_UPLOAD["running"]:
                        return self._json({"ok": True, "running": True, "message": "auto-upload already running"})
                threading.Thread(target=_auto_upload_worker, args=(limit, privacy), daemon=True).start()
                return self._json({"ok": True, "running": True, "message": f"started auto-upload (limit {limit})"})
            if path == "/api/facebook":
                sys.path.insert(0, str(DAILY))
                import fb_upload
                if body.get("page_id") is not None or body.get("page_token") is not None:
                    fb_upload.save_cfg({"page_id": str(body.get("page_id") or "").strip(),
                                        "page_token": str(body.get("page_token") or "").strip()})
                if "privacy" in body:
                    fb_upload.save_cfg({"privacy": str(body["privacy"])})
                if body.get("upload"):
                    res = fb_upload.upload_pending(limit=int(body.get("limit") or 1), dry=bool(body.get("dry")))
                    return self._json(res)
                return self._json({"ok": True, "status": fb_upload.status(),
                                   "auth": fb_upload.auth_status(), "due": [d["key"] for d in fb_upload.due_posts()][:20]})
            if path == "/api/retrim":
                # Re-cut pending clips on clean sentence boundaries (can take a few minutes).
                cmd = [sys.executable, str(PROJECT / "retrim_pending.py")]
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
                subprocess.Popen(cmd, cwd=str(PROJECT), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
                return self._json({"ok": True, "message": "Re-cutting pending clips on clean sentence boundaries…"})
            if path.startswith("/api/"):
                code, raw = board_call(path, "POST", body)
                return self._send(code, raw, "application/json; charset=utf-8")
            return self._send(404, b"not found", "text/plain")
        except Exception as exc:
            return self._json({"ok": False, "error": str(exc)}, 400)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Crit & Quip Studio server")
    ap.add_argument("--port", type=int, default=PORT_DEFAULT)
    ap.add_argument("--no-open", action="store_true", help="do not open the browser")
    ap.add_argument("--no-board", action="store_true", help="do not auto-start the approval board")
    args = ap.parse_args(argv)
    ensure_dirs()
    if not args.no_board:
        threading.Thread(target=ensure_board, daemon=True).start()
    port = args.port
    server = None
    for _ in range(20):
        try:
            server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            port += 1
    if server is None:
        print("could not bind a port", file=sys.stderr)
        return 1
    url = f"http://127.0.0.1:{port}/"
    try:
        (LOGS / "studio_url.txt").write_text(url, encoding="utf-8")
    except OSError:
        pass
    log(f"studio serving {url}")
    print(f"Crit & Quip Studio: {url}")
    if not args.no_open:
        try:
            import webbrowser
            threading.Timer(0.5, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
