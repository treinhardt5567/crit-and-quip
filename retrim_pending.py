#!/usr/bin/env python3
"""Re-cut pending clips so they open and close on clean speech boundaries.

Uses the same transcript-driven `refine_clip_bounds` as new renders: the clip ends
at the end of the sentence that completes its idea (never mid-sentence), with a
short pad that stays inside the pause before the next sentence.

Usage:
  python retrim_pending.py            # pending clips only, skips clips already clean
  python retrim_pending.py --dry-run  # just print old -> new bounds
  python retrim_pending.py --all      # also clips whose bounds barely change
  python retrim_pending.py --job NAME # only one pending file (stem or prefix)
"""
from __future__ import annotations

import argparse
import glob
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import clipper  # noqa: E402

PENDING = HERE / "daily_clips" / "appdata" / "Pending approval"
VIDEOS = HERE.parent / "videos"
DEFAULT_OPTIONS = {"layout": "blur", "fps": 60, "quality": "high", "hook_seconds": 2.4, "font": "Impact"}


def _yt_id(text: str) -> str:
    import re
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", str(text or ""))
    return m.group(1) if m else ""


def caption_for(job: str, override: dict | None) -> Path | None:
    t = (override or {}).get("transcript")
    if t and Path(t).exists():
        return Path(t)
    for pat in (f"{job}.captions.json", f"{job}.captions-*.json", f"{job}*.captions*.json",
                f"{job.replace('-', '_')}*.captions*.json"):
        hits = sorted(glob.glob(str(VIDEOS / pat)))
        if hits:
            return Path(hits[0])
    return None


def video_for(job: str) -> Path | None:
    for cand in (VIDEOS / f"{job}.mp4", VIDEOS / f"{job.replace('-', '_')}.mp4"):
        if cand.exists():
            return cand
    hits = sorted(VIDEOS.glob(f"{job}*.mp4")) + sorted(VIDEOS.glob(f"{job.replace('-', '_')}*.mp4"))
    return hits[0] if hits else None


def resolve_sources(job: str, override: dict | None, data: dict) -> tuple[Path | None, Path | None]:
    """Find the transcript + source video for a pending job (job name or YouTube id)."""
    cands = [job]
    for c in data.get("clips", []):
        for key in ("source", "source_url", "job"):
            v = str(c.get(key) or "")
            vid = _yt_id(v) or v.strip()
            if vid and vid not in cands:
                cands.append(vid)
    for cand in cands:
        cap = caption_for(cand, override)
        vid_path = video_for(cand)
        if cap and vid_path:
            return cap, vid_path
    return None, None


def target_bounds(c: dict, segments: list[dict], style: dict | None = None) -> tuple[float, float]:
    start, end = float(c["start"]), float(c["end"])
    kws = [str(k).lower() for k in (c.get("keywords") or []) if str(k).strip()]
    hits = [s for s in segments if float(s["end"]) > start - 0.5 and float(s["start"]) < end + 0.5
            and any(k in str(s.get("text", "")).lower() for k in kws)]
    if hits:
        moment = (float(hits[0]["start"]) + float(hits[-1]["end"])) / 2.0
    else:
        moment = start + 0.55 * (end - start)
    clip_len = 26.0   # Shorts ceiling; don't let an already-short clip shrink its own context
    ns, ne = clipper.refine_clip_bounds(max(0.0, start - 6.0), end + 5.0, moment, segments, 6.0, clip_len, style=style)
    return round(ns, 2), round(ne, 2)


def silence_levels(video: Path):
    """Per-0.1 s RMS envelope of the source, for speech-aware cut snapping."""
    try:
        mono = clipper.extract_mono_audio(video)
        return clipper.audio_levels(mono, sr=16000, hop=0.1), 0.1
    except Exception as exc:
        print(f"  (no audio envelope: {exc})")
        return None, 0.1


def retrim_clip(c: dict, segments: list[dict], video: Path, options: dict, enc: str, dry: bool,
                levels=None, hop: float = 0.1, style: dict | None = None) -> tuple[float, float, float] | None:
    old_start, old_end = float(c["start"]), float(c["end"])
    start, end = target_bounds(c, segments, style)
    if levels is not None and len(levels):
        end = clipper.snap_to_silence(end, levels, hop, search=1.8, lo=start + 4.0)
        start = clipper.snap_to_silence(start, levels, hop, search=0.8, lo=0.0, hi=max(0.0, end - 4.0))
        start, end = round(start, 2), round(end, 2)
    if abs(start - old_start) < 0.35 and abs(end - old_end) < 0.35:
        return None
    dur = round(end - start, 2)
    if dur < 4.0:
        return None
    print(f"  {Path(c['file']).name}: {old_start:.2f}-{old_end:.2f}s ({old_end - old_start:.1f}s) -> {start:.2f}-{end:.2f}s ({dur:.1f}s)")
    if dry:
        return start, end, dur
    clip_path = Path(c["file"])
    job_dir = Path(c.get("job_dir") or clip_path.parent.parent)
    workdir = job_dir / f".retrim_{clip_path.stem}"
    workdir.mkdir(parents=True, exist_ok=True)
    outro = clipper.BRAND_NAME.upper()
    outro_s = min(1.3, max(0.0, dur - 3.0))
    capture = dur - outro_s
    hook_lines = clipper.wrap_hook_text(c["hook"]) if c.get("hook") else clipper.auto_hook(
        segments, start, end, layout=options.get("layout", "blur"))
    cues = clipper.caption_cues(segments, start, start + capture, keep_profanity=False)
    has_ass = False
    if cues or hook_lines or outro:
        has_ass = clipper.write_ass(cues, dur, workdir / "captions.ass", hook_lines=hook_lines, outro=outro,
                                    hook_duration=float(options.get("hook_seconds", 2.4)),
                                    font=str(options.get("font", "Arial Black")))
    clipper.render_clip(
        source=video, start=start, duration=capture, output_file=clip_path, workdir=workdir,
        layout=options.get("layout", "blur"), fps=int(options.get("fps", 60)), has_captions=has_ass,
        hook_text=" ".join(hook_lines) if hook_lines else None, outro=outro, voiceover=None,
        encoder_choice="auto", encoder_auto=enc, quality=options.get("quality", "high"),
        audio_punch=True, caption_bar=True, outro_sfx=True,
    )
    clipper.write_clip_srt(segments, start, start + capture, clip_path.with_suffix(".srt"))
    try:
        thumb = clip_path.with_suffix(".jpg")
        if thumb.exists():
            thumb.unlink()
        clipper.make_thumbnail(clip_path)
    except Exception:
        pass
    c.setdefault("prev_bounds", []).append([old_start, old_end])
    c["start"], c["end"], c["duration"] = start, end, dur
    kw_total, hits, _ = clipper.keyword_hits(segments, start + 0.5, end)
    if hits:
        c["keywords"] = hits
    c["retrimmed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    return start, end, dur


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Re-cut pending clips on clean sentence boundaries")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="re-render even if bounds barely change")
    ap.add_argument("--job", help="only pending files matching this stem/prefix")
    ap.add_argument("--include-approved", action="store_true")
    args = ap.parse_args(argv)
    enc = clipper.detect_encoder()
    style = clipper.learned_style(clipper.learn_history(PENDING))
    print(f"encoder: {enc} | learned style: {style}")
    todo = sorted(PENDING.glob("*.json"))
    if args.job:
        todo = [f for f in todo if f.stem == args.job or f.stem.startswith(args.job)]
    changed_files = 0
    total = 0
    for f in todo:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"skip {f.name}: {exc}")
            continue
        job = str(data.get("job") or f.stem)
        override = data.get("override") or {}
        cap, video = resolve_sources(job, override, data)
        if not cap or not video:
            print(f"skip {job}: missing transcript ({cap}) or video ({video})")
            continue
        segments = clipper.parse_transcript(cap)
        options = {**DEFAULT_OPTIONS, **{k: v for k, v in override.items() if v is not None}}
        levels, hop = silence_levels(video)
        dirty = False
        for c in data.get("clips", []):
            st = c.get("status", "pending")
            if st != "pending" and not (args.include_approved and st == "approved"):
                continue
            if not Path(c.get("file", "")).exists():
                continue
            if not args.all and c.get("retrimmed_at"):
                continue
            try:
                res = retrim_clip(c, segments, video, options, enc, args.dry_run, levels=levels, hop=hop, style=style)
            except Exception as exc:
                print(f"  ERROR {Path(c.get('file', '')).name}: {type(exc).__name__}: {exc}")
                continue
            if res:
                dirty = True
                total += 1
        if dirty and not args.dry_run:
            f.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
            changed_files += 1
    print(f"done: {total} clip(s) {'would be ' if args.dry_run else ''}re-cut in {changed_files} pending file(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
