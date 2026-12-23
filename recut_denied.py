#!/usr/bin/env python3
"""Send denied clips back through the clip pipeline with ~1 minute more source.

For every denied clip that still has its source video + transcript:

1. Cut an **extended source** from the original video: the old clip window padded
   by `--pad` seconds on each side (default 30 s → about one extra minute of
   material, shifted toward the open end when the clip sits near the start/end of
   the video). The extended file lands in `appdata/recut_sources/` together with
   a shifted `<name>.captions.json`.
2. Drop a local queue job (`queue/<name>.path` + `queue/<name>.json` override)
   pointing at the extended source. The normal Crit & Quip clip daemon then runs
   the regular pipeline on it: detect_clips picks the best single-idea moment in
   that extended window, `refine_clip_bounds` trims it to one concept, and the
   clip is rendered with the current captions/hook/outro and lands in the
   approval board as a fresh pending clip.
3. Mark the denied original `status="recut"` so it is not sent again.

Usage:
  python recut_denied.py --dry-run     # show each rejected clip's extended window
  python recut_denied.py               # build extended sources + queue them
  python recut_denied.py --limit 3
  python recut_denied.py --job NAME    # only denied clips from one pending file
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "daily_clips"))
import clipper  # noqa: E402

APP = HERE / "daily_clips" / "appdata"
PENDING = APP / "Pending approval"
QUEUE = APP / "queue"
SOURCES = APP / "recut_sources"
VIDEOS = HERE.parent / "videos"
DEFAULT_OPTIONS = {"layout": "blur", "fps": 60, "quality": "high"}


def _yt_id(text: str) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", str(text or ""))
    return m.group(1) if m else ""


def resolve_sources(c: dict, data: dict) -> tuple[list[dict] | None, Path | None]:
    """Transcript segments + source video for a clip (pending-file override first)."""
    override = data.get("override") or {}
    cands: list[str] = []
    t = override.get("transcript")
    if t and Path(t).exists():
        cands.append(str(Path(t)))
    v = override.get("video")
    if v and Path(v).exists():
        cands.append(str(Path(v)))
    for key in ("source", "source_url", "job"):
        s = _yt_id(c.get(key)) or str(c.get(key) or "")
        if s:
            cands.append(s)
    for cand in cands:
        p = Path(cand)
        if p.exists() and p.is_file():
            if p.suffix.lower() == ".mp4":
                cap = p.with_suffix(".captions.json")
                segs = clipper.parse_transcript(cap) if cap.exists() else None
                return segs, p
            if p.suffix.lower() in (".json", ".srt", ".vtt"):
                segs = clipper.parse_transcript(p)
                vid = p.name.split(".")[0]
                for vv in (p.with_suffix(".mp4"), VIDEOS / f"{vid}.mp4"):
                    if vv.exists():
                        return segs, vv
                continue
        for vv in (VIDEOS / f"{cand}.mp4",):
            if vv.exists():
                vc = VIDEOS / f"{cand}.captions.json"
                return (clipper.parse_transcript(vc) if vc.exists() else None), vv
    return None, None


def media_duration(video: Path) -> float:
    p = clipper.run([clipper.FFMPEG, "-hide_banner", "-i", str(video)])
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    return 0.0


def plan_window(old_start: float, old_end: float, duration: float, pad: float = 30.0) -> tuple[float, float]:
    """Old window + ~2*pad seconds of source, shifting to the open side at edges."""
    want = (old_end - old_start) + 2.0 * pad
    lo = max(0.0, old_start - pad)
    hi = min(duration, old_end + pad) if duration > 0 else old_end + pad
    if hi - lo < want - 0.5:
        if lo <= 0.01:
            hi = min(duration, lo + want) if duration > 0 else lo + want
        elif duration > 0 and hi >= duration - 0.01:
            lo = max(0.0, hi - want)
    return round(lo, 2), round(hi, 2)


def make_extended_source(video: Path, segments: list[dict], lo: float, hi: float, stem: str) -> tuple[Path, Path]:
    SOURCES.mkdir(parents=True, exist_ok=True)
    mp4 = SOURCES / f"{stem}.mp4"
    caps = SOURCES / f"{stem}.captions.json"
    dur = round(hi - lo, 2)
    cmd = [
        clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{lo:.3f}", "-t", f"{dur:.3f}", "-i", str(video),
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20",
        "-c:a", "aac", "-b:a", "160k", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", str(mp4),
    ]
    p = clipper.run(cmd, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError("extended source cut failed: " + (p.stderr or "")[-400:])
    out_segs = []
    for s in segments or []:
        st, en = float(s.get("start", 0)), float(s.get("end", 0))
        if en <= lo + 0.05 or st >= hi - 0.05:
            continue
        out_segs.append({"start": round(max(0.0, st - lo), 3), "end": round(min(dur, en - lo), 3),
                         "text": str(s.get("text", ""))})
    caps.write_text(json.dumps(out_segs, ensure_ascii=False), encoding="utf-8")
    return mp4, caps


def queue_extended(mp4: Path, stem: str, override: dict) -> Path:
    QUEUE.mkdir(parents=True, exist_ok=True)
    job = QUEUE / f"{stem}.path"
    job.write_text(str(mp4.resolve()) + "\n", encoding="utf-8")
    (QUEUE / f"{stem}.json").write_text(json.dumps(override, indent=1, ensure_ascii=False), encoding="utf-8")
    return job


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-queue denied clips with ~1 minute more source material")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--pad", type=float, default=30.0, help="seconds of extra source on each side (default 30 → +60 s)")
    ap.add_argument("--clips", type=int, default=1, help="clips the pipeline should pick from each extended source")
    ap.add_argument("--clip-length", type=float, default=0.0, help="clip length for the recut (0 = learned from history)")
    ap.add_argument("--job", help="only denied clips from pending files matching this stem/prefix")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args(argv)
    files = sorted(PENDING.glob("*.json"), key=lambda p: p.stat().st_mtime)
    if args.job:
        files = [f for f in files if f.stem == args.job or f.stem.startswith(args.job)]
    done = 0
    touched = 0
    # Duplicate guard: a source video that already has a recut (queued, working, or
    # freshly built) or 2 recuts is family — don't rebuild its extended source for
    # every denied clip of that video (the 16:08 batch made 41 jobs for 22 videos).
    existing_ids: dict[str, int] = {}
    for d0 in (QUEUE, APP / "working"):
        if d0.exists():
            for f0 in d0.glob("recut-*.path"):
                m0 = re.match(r"recut-([A-Za-z0-9_-]{11})-", f0.stem)
                if m0:
                    existing_ids[m0.group(1)] = existing_ids.get(m0.group(1), 0) + 1
    built_ids = set(existing_ids)
    max_per_source = 2
    # Recuts were "no payoff / cuts off" clips: open wider and let the learned
    # target length (from approved durations + reasons) set the clip length.
    try:
        _profile = clipper.learn_history(PENDING)
        _style = clipper.learned_style(_profile)
    except Exception:
        _style = {}
    clip_length = float(args.clip_length or 0.0) or float(_style.get("target_len") or 24.0)
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"skip {f.name}: {exc}")
            continue
        if not isinstance(data, dict) or "clips" not in data:
            continue
        if f.name.startswith("recut-"):
            continue
        options = {**DEFAULT_OPTIONS, **{k: v for k, v in (data.get("override") or {}).items() if v is not None}}
        denied = [c for c in data["clips"] if c.get("status") == "denied"]
        if not denied:
            continue
        dirty = False
        for c in denied:
            if args.limit and done >= args.limit:
                break
            if c.get("recut_at"):
                continue
            old_start, old_end = float(c["start"]), float(c["end"])
            segments, video = resolve_sources(c, data)
            if not segments or not video:
                print(f"  ! no transcript/video for {c.get('source')} ({Path(c.get('file', '')).name}) — skipped")
                continue
            vid_key = video.stem
            m_rc = re.search(r"recut-([A-Za-z0-9_-]{11})-", video.stem)
            if m_rc:
                vid_key = m_rc.group(1)
            if vid_key in built_ids or existing_ids.get(vid_key, 0) >= max_per_source:
                print(f"  = {Path(c['file']).name}: {vid_key} already recut ({existing_ids.get(vid_key, 0)}x) — skipped")
                continue
            duration = media_duration(video)
            lo, hi = plan_window(old_start, old_end, duration, args.pad)
            print(f"  {Path(c['file']).name}: old {old_start:.1f}-{old_end:.1f}s ({old_end - old_start:.1f}s) "
                  f"-> extended source {lo:.1f}-{hi:.1f}s ({hi - lo:.1f}s, +{hi - lo - (old_end - old_start):.1f}s)")
            if args.dry_run:
                done += 1
                continue
            stem = f"recut-{video.stem}-{time.strftime('%Y%m%d-%H%M%S')}"
            try:
                mp4, _caps = make_extended_source(video, segments, lo, hi, stem)
            except Exception as exc:
                print(f"    ERROR cutting extended source: {exc}")
                continue
            side = {
                "game": options.get("game", "gaming"),
                "clips": args.clips,
                "clip_length": clip_length,
                "layout": options.get("layout", "blur"),
                "fps": options.get("fps", 60),
                "quality": options.get("quality", "high"),
                "source_title": c.get("source_title") or "",
            }
            if c.get("source_url"):
                side["source_url"] = c["source_url"]
            q = queue_extended(mp4, stem, side)
            existing_ids[vid_key] = existing_ids.get(vid_key, 0) + 1
            built_ids.add(vid_key)
            print(f"    extended source {mp4.name} -> queued {q.name}")
            c["status"] = "recut"
            c["recut_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            c["recut_source"] = str(mp4)
            c["recut_bounds"] = [lo, hi]
            dirty = True
            done += 1
        if dirty:
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, f)
            touched += 1
    if args.dry_run:
        print(f"dry run: {done} denied clip(s) would be re-queued with extended source")
        return 0
    print(f"done: {done} denied clip(s) re-queued from {touched} pending file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
