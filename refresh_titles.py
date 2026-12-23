#!/usr/bin/env python3
"""Refresh clip titles with the current title_ideas() generator.

Reads every pending JSON under appdata/Pending approval, rebuilds the title
ideas from the clip's own transcript sentences + the source video's meta, and
updates clips that are still pending (or approved with --include-approved).
Titles the user typed themselves (title_source == "user") are left alone.

    python refresh_titles.py            # dry run: show old -> new
    python refresh_titles.py --apply    # write the new titles
"""
from __future__ import annotations

import argparse
import glob
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import clipper  # noqa: E402

PENDING = HERE / "daily_clips" / "appdata" / "Pending approval"
VIDEOS = HERE.parent / "videos"


def _video_id(clip: dict, data: dict) -> str:
    for v in (clip.get("source"), clip.get("source_url"), clip.get("job"), data.get("job")):
        s = str(v or "")
        m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", s)
        if m:
            return m.group(1)
        if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
            return s
    return ""


def _captions_for(vid: str) -> list[dict] | None:
    if not vid:
        return None
    for pat in (f"{vid}.captions.json", f"{vid}.captions-*.json", f"{vid}*.captions*.json"):
        hits = sorted(glob.glob(str(VIDEOS / pat)))
        if hits:
            try:
                return json.load(open(hits[0], encoding="utf-8"))
            except Exception:
                return None
    return None


def _meta_for(vid: str) -> dict:
    if not vid:
        return {}
    p = VIDEOS / f"{vid}.meta.json"
    if p.exists():
        try:
            return json.load(open(p, encoding="utf-8"))
        except Exception:
            return {}
    return {}


def new_ideas_for(clip: dict, data: dict, cache: dict) -> list[str]:
    vid = _video_id(clip, data)
    if vid not in cache:
        cache[vid] = (_captions_for(vid), _meta_for(vid))
    segs, meta = cache[vid]
    lines = clipper.clip_transcript_lines(segs, float(clip.get("start", 0)), float(clip.get("end", 0)))
    src_title = clip.get("source_title") or meta.get("title") or ""
    desc = (clip.get("description") if not clip.get("description_auto") else "") or ""
    # clip "description" on pending entries is the platform caption, not the
    # source video description — use the video meta description instead.
    desc = meta.get("description") or ""
    hook = clip.get("hook")
    return clipper.title_ideas(clip.get("keywords") or [], [hook] if hook else None,
                               data.get("override", {}).get("game") or "gaming",
                               source_title=src_title, lines=lines, description=desc)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--include-approved", action="store_true")
    ap.add_argument("--status", default="", help="comma list: pending,approved,denied (default pending)")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    wanted = {s.strip() for s in args.status.split(",") if s.strip()} or {"pending"}
    if args.include_approved:
        wanted.add("approved")

    files = sorted(PENDING.glob("*.json"), key=lambda p: p.stat().st_mtime)
    cache: dict = {}
    changed = total = skipped_user = unchanged = no_caps = 0
    for f in files:
        try:
            data = json.load(open(f, encoding="utf-8"))
        except Exception as e:
            print(f"  ! unreadable {f.name}: {e}")
            continue
        dirty = False
        for c in data.get("clips", []):
            st = c.get("status", "pending")
            if st not in wanted or c.get("title_source") == "user":
                if c.get("title_source") == "user":
                    skipped_user += 1
                continue
            total += 1
            ideas = new_ideas_for(c, data, cache)
            if not ideas:
                no_caps += 1
                continue
            old = c.get("title") or ""
            new = ideas[0]
            if new == old and c.get("title_ideas") == ideas:
                unchanged += 1
                continue
            changed += 1
            if not args.quiet:
                print(f"{f.name[:38]} | {st:8s} | {old[:62]}")
                print(f"{'':40s} -> {new[:70]}")
            if args.apply:
                c["title_ideas"] = ideas
                c["title"] = new
                c["prev_title"] = old
                c["re_titled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                c["title_source"] = "auto"
                dirty = True
            if args.limit and changed >= args.limit:
                break
        if dirty:
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
            tmp.replace(f)
        if args.limit and changed >= args.limit:
            break
    print(f"checked {total} clips: {changed} {'updated' if args.apply else 'would change'}, "
          f"{unchanged} unchanged, {no_caps} no transcript, {skipped_user} user titles kept")
    if not args.apply and changed:
        print("(dry run — re-run with --apply to write)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
