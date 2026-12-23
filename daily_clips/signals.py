#!/usr/bin/env python3
"""Shared signals for Crit & Quip automation.

Everything the pipeline decides on its own reads from here, so the rules live in
one place (and can be unit-tested): fetch health, upload/clearance status, queue
depth, and the store of auto-published videos.

    fetch_health()        -> is the YouTube fetch wall up? (drives discovery pace)
    clearance_status()    -> how much of the approved backlog is waiting for review?
    queue_depth()         -> what to do next (render / discover / idle)
    auto_publish_due()    -> unlisted uploads past their clearance hold that can go Public
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "appdata"
QUEUE = APP / "queue"
POSTS = APP / "Posts"
LOGS = APP / "logs"
UPLOADS = APP / "uploads.json"
UPLOAD_STATE = APP / "upload_state.json"
AUTO_PUBLISH = APP / "auto_publish.json"
HISTORY_CHECK = APP / "history_discovery.json"
RETRY = APP / "retry.json"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(path: Path, obj) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def load_auto_cfg() -> dict:
    """Auto-publish settings (defaults are conservative: on, 1-clip batches, short hold)."""
    cfg = _read(AUTO_PUBLISH, {}) or {}
    if not isinstance(cfg, dict):
        cfg = {}
    out = {"enabled": True, "min_age_hours": 2.0, "per_tick": 1,
           "require_compliance": "review", "max_per_day": 100}
    out.update({k: v for k, v in cfg.items() if k in out})
    return out


def save_auto_cfg(patch: dict) -> dict:
    cfg = load_auto_cfg()
    for k, v in (patch or {}).items():
        if k in cfg:
            cfg[k] = v
    _write(AUTO_PUBLISH, cfg)
    return cfg


# ---------------------------------------------------------------------------
# Fetch health (YouTube bot wall)
# ---------------------------------------------------------------------------
def fetch_health() -> dict:
    """Recent fetch health from the queue worker's retry book and logs.

    The queue worker retries failed fetches with backoff (retry.json: attempts,
    next, last_error).  A rising attempt count on several jobs = we are being
    bot-walled; pushing more URLs at that point only grows a backlog, so the
    daemon and the discovery step slow down instead.

    Returns {failing, recent_failures, healthy, wall, hint}
    """
    retry = _read(RETRY, {}) or {}
    now = time.time()
    failing = 0
    recent = 0
    for k, v in retry.items() if isinstance(retry, dict) else []:
        if not isinstance(v, dict):
            continue
        att = int(v.get("attempts") or 0)
        nxt = float(v.get("next") or 0)
        # "failing" = attempts >= 2 and the retry window is still in the last 6 h
        if att >= 2 and nxt > now - 6 * 3600:
            failing += 1
        if att >= 1 and nxt > now - 6 * 3600:
            recent += 1
    wall = failing >= 2
    hint = ""
    if wall:
        hint = ("YouTube is blocking downloads (\"confirm you're not a bot\"/DPAPI cookies). "
                "Refresh the YouTube cookies: run daily_clips\\export_cookies.py or log in to YouTube in Edge.")
    elif recent:
        hint = "some fetches failed recently; retrying with backoff"
    return {"failing": failing, "recent_failures": recent, "healthy": not wall, "wall": wall,
            "hint": hint, "at": time.strftime("%Y-%m-%d %H:%M:%S")}


# ---------------------------------------------------------------------------
# Queue depth / next action
# ---------------------------------------------------------------------------
def queue_depth() -> dict:
    """How much work is queued and what the worker should do next."""
    # same job file types the queue worker claims (JOB_EXTS in queue_daemon.py)
    qfiles = [f for f in QUEUE.iterdir() if f.is_file() and not f.name.startswith(".")
              and f.suffix.lower() in (".url", ".txt", ".path", ".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v")]
    qfiles = qfiles if QUEUE.exists() else []
    try:
        pend = sum(1 for _ in (APP / "Pending approval").glob("*.json"))
    except Exception:
        pend = 0
    try:
        w = sum(1 for f in (APP / "working").iterdir() if f.is_file()) if (APP / "working").exists() else 0
    except Exception:
        w = 0
    hs = _read(HISTORY_CHECK, {}) or {}
    return {"queued": len(qfiles), "working": w, "pending_files": pend,
            "last_discovery": hs.get("last_run") or "", "last_discovery_ts": float(hs.get("last_run_ts") or 0)}


# ---------------------------------------------------------------------------
# Clearance / upload state
# ---------------------------------------------------------------------------
def clearance_status() -> dict:
    """Approved-but-unreviewed uploads: how many are unlisted and how old."""
    up = _read(UPLOADS, {}) or {}
    now = time.time()
    unlisted = []
    for key, rec in up.items():
        if not isinstance(rec, dict) or not rec.get("video_id") or rec.get("removed"):
            continue
        if rec.get("privacy") == "unlisted" and (rec.get("needs_review") or rec.get("review_downgraded")):
            at = rec.get("at") or ""
            age_h = 0.0
            try:
                age_h = max(0.0, (now - time.mktime(time.strptime(at, "%Y-%m-%d %H:%M:%S"))) / 3600.0)
            except Exception:
                age_h = 0.0
            unlisted.append({"key": key, "video_id": rec.get("video_id"), "title": rec.get("title", ""),
                             "url": rec.get("url", ""), "at": at, "age_hours": round(age_h, 2),
                             "made_public_at": rec.get("made_public_at")})
    unlisted.sort(key=lambda x: x.get("at") or "")
    oldest = unlisted[0]["age_hours"] if unlisted else 0.0
    st = _read(UPLOAD_STATE, {}) or {}
    return {"unlisted": len(unlisted), "oldest_hours": oldest, "items": unlisted,
            "passes_today": int(st.get("auto_public_passes") or 0)}


def auto_publish_due() -> list[dict]:
    """Unlisted uploads that passed the clearance hold and can go Public now."""
    cfg = load_auto_cfg()
    if not cfg.get("enabled"):
        return []
    cs = clearance_status()
    out = [u for u in cs["items"] if u["age_hours"] >= float(cfg.get("min_age_hours") or 2.0)]
    out.sort(key=lambda x: x.get("age_hours") or 0, reverse=True)
    return out[: int(cfg.get("per_tick") or 1)]


def note_public(video_id: str, at: str | None = None) -> None:
    """Record an auto-published video (called after make_public succeeds)."""
    st = _read(UPLOAD_STATE, {}) or {}
    today = time.strftime("%Y-%m-%d")
    if st.get("pub_day") != today:
        st["pub_day"] = today
        st["pub_count"] = 0
    st["pub_count"] = int(st.get("pub_count") or 0) + 1
    st["last_public"] = {"video_id": video_id, "at": at or time.strftime("%Y-%m-%d %H:%M:%S")}
    _write(UPLOAD_STATE, st)


def summary() -> dict:
    """One object for the Studio/board to show what automation is doing."""
    fh = fetch_health()
    cs = clearance_status()
    qd = queue_depth()
    cfg = load_auto_cfg()
    due = auto_publish_due()
    return {"fetch": fh, "clearance": {"unlisted": cs["unlisted"], "oldest_hours": cs["oldest_hours"]},
            "queue": qd, "auto_publish": {"enabled": bool(cfg.get("enabled")), "min_age_hours": cfg.get("min_age_hours"),
                                          "ready": len(due), "videos": [u["video_id"] for u in due]}}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Crit & Quip automation signals")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--auto-publish", action="store_true", help="publish unlisted uploads past the clearance hold")
    ap.add_argument("--on", action="store_true")
    ap.add_argument("--off", action="store_true")
    ap.add_argument("--hold-hours", type=float)
    args = ap.parse_args()
    if args.on or args.off or args.hold_hours is not None:
        p = {}
        if args.on: p["enabled"] = True
        if args.off: p["enabled"] = False
        if args.hold_hours is not None: p["min_age_hours"] = args.hold_hours
        print(json.dumps(save_auto_cfg(p)))
    s = summary()
    print(json.dumps(s, indent=2))
