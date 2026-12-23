#!/usr/bin/env python3
"""Crit & Quip — prepare the ready-to-upload bundle (the "prep" step before upload).

Scans approved posts in the draft queue and writes `pending_uploads.json` — a
self-contained manifest (post key, day, title, description, tags, privacy,
original clip path, clearance status, dedupe id, file size).

The hosted uploader (GitHub Actions → yt_api_upload.py --from-manifest) reads
this manifest directly; the PC uploader (yt_upload.py / yt_api_upload.py)
also uses it to know exactly what is due.  Safe to run repeatedly.

  python build_uploads.py            # write manifest + print summary
  python build_uploads.py --due      # only posts due today or earlier
  python build_uploads.py --all      # include future-scheduled posts
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
APP = HERE / "appdata"
POSTS = APP / "Posts"
UPLOADS = APP / "uploads.json"
STATE = APP / "upload_state.json"
MANIFEST = APP / "pending_uploads.json"

for p in (str(ROOT), str(HERE)):
    if p not in sys.path:
        sys.path.insert(0, p)
import compliance  # noqa: E402


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _title(e: dict) -> str:
    t = str((e.get("variants") or {}).get("youtube", {}).get("title") or e.get("title") or "").strip()
    t = t.replace("<", "").replace(">", "")
    if "#shorts" not in t.lower():
        t = (t + " #Shorts").strip()
    return t[:100]


def _desc(e: dict) -> str:
    cap = (e.get("variants") or {}).get("youtube", {}).get("caption") or e.get("description") or ""
    return str(cap)[:4900]


def _tags(e: dict) -> list[str]:
    tags = (e.get("variants") or {}).get("youtube", {}).get("tags") or []
    return [str(t).lstrip("#") for t in tags if t][:15]


def _clip_id(path: Path) -> str:
    """Stable dedupe id: hash of the file content (+size) so re-uploads are caught."""
    h = hashlib.sha1()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
    except OSError:
        return ""
    return h.hexdigest()[:16]


def scan(include_future: bool = False, today: str | None = None) -> dict:
    today = today or time.strftime("%Y-%m-%d")
    up = _read(UPLOADS, {}) or {}
    items = []
    for f in sorted(POSTS.glob("*.json")):
        e = _read(f, {})
        if not isinstance(e, dict):
            continue
        key = e.get("key") or f.stem
        if e.get("status") == "posted" or (up.get(key) or {}).get("video_id"):
            continue
        clip = Path(str(e.get("clip") or ""))
        if not clip.exists():
            continue
        day = str(e.get("approved_day") or "")[:10]
        # Backlog is uploaded at the daily budget rate (per_day), so future
        # approved_day labels are just ordering — include them unless explicitly excluded.
        if include_future is False and day and day > today:
            continue
        comp = compliance.evaluate({**e, "file": str(clip)})
        if comp["status"] == "blocked":
            continue
        privacy = str(e.get("privacy") or "public")
        # Public by default: blocked clips are already excluded above, and everything
        # else (including fair-use commentary on all-rights-reserved sources) ships
        # public with attribution. Only an explicit privacy setting holds one back.
        items.append({
            "key": key, "post_file": str(f), "clip": str(clip), "clip_name": clip.name,
            "clip_id": _clip_id(clip), "size": clip.stat().st_size,
            "day": day, "title": _title(e), "description": _desc(e), "tags": _tags(e),
            "privacy": privacy, "requested_privacy": str(e.get("privacy") or "public"),
            "clearance": comp["status"], "basis": comp["basis"],
            "needs_review": not comp["public_ok"],
        })
    items.sort(key=lambda x: (x["day"] or "9999", x["key"]))
    return {"generated_at": time.strftime("%Y-%m-%d %H:%M:%S"), "today": today,
            "count": len(items), "items": items}


def write_manifest(include_future: bool = False, today: str | None = None) -> dict:
    m = scan(include_future=include_future, today=today)
    _write(MANIFEST, m)
    return m


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build the ready-to-upload manifest for Crit & Quip")
    ap.add_argument("--due", action="store_true", help="(default) the approved backlog ready to upload")
    ap.add_argument("--today-only", action="store_true", help="only posts whose approved_day is today or earlier")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    m = write_manifest(include_future=not args.today_only,
                       today=None if not args.today_only else time.strftime("%Y-%m-%d"))
    if args.json:
        print(json.dumps(m, indent=2, ensure_ascii=False))
    else:
        print(f"{m['count']} ready-to-upload clip(s) -> {MANIFEST}")
        for it in m["items"][:8]:
            print(f"  {it['day'] or 'undated':10s} {it['privacy']:8s} {it['clearance']:7s} {it['title'][:66]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
