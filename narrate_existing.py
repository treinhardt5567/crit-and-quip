#!/usr/bin/env python3
"""Add a narrator track to already-rendered clips (pending / approved).

Replaces the clip's audio with a natural-voice commentary track written from the
clip's own captions (SRT), so every queued/upload-ready clip is an original work
rather than a straight repost. Video stream is copied untouched; the outro stinger
is re-mixed on top.

Usage:
  python narrate_existing.py --dry-run
  python narrate_existing.py            # pending + approved clips without narration
  python narrate_existing.py --limit 5
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "daily_clips"))
import clipper  # noqa: E402
import narrate  # noqa: E402

PENDING = HERE / "daily_clips" / "appdata" / "Pending approval"


def srt_text(srt_path: Path) -> str:
    if not srt_path.exists():
        return ""
    out = []
    for line in srt_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or "-->" in s or s.isdigit():
            continue
        out.append(s)
    return " ".join(out)


def mux_narration(clip: Path, wav: Path, stinger: Path | None, duration: float, out: Path) -> bool:
    """Replace the clip's audio with `wav` (padded/trimmed), plus outro stinger."""
    cmd = [clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(clip), "-i", str(wav)]
    parts = [
        "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
        f"apad=whole_dur={duration:.3f},atrim=0:{duration:.3f}[vo]"
    ]
    if stinger and stinger.exists() and duration > 6.0:
        cmd += ["-i", str(stinger)]
        delay_ms = int(max(0.0, duration - 1.3) * 1000)
        parts.append(f"[2:a]adelay={delay_ms}|{delay_ms},volume=0.85[sfx];"
                     f"[vo][sfx]amix=inputs=2:duration=first:normalize=0,"
                     "alimiter=limit=0.97:attack=5:release=60[a]")
    else:
        parts.append("[vo]alimiter=limit=0.97:attack=5:release=60[a]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-shortest", "-movflags", "+faststart", str(out)]
    p = clipper.run(cmd, timeout=300)
    return p.returncode == 0 and out.exists() and out.stat().st_size > 10_000


def source_script(c: dict, dur: float) -> str:
    """Prefer the source transcript (proper sentences) over the rendered SRT text."""
    jd = Path(c.get("job_dir") or "")
    manifest: dict = {}
    try:
        manifest = json.loads((jd / "manifest.json").read_text(encoding="utf-8"))
    except Exception:
        pass
    src = Path(str(manifest.get("source") or ""))
    tr = (manifest.get("settings") or {}).get("transcript")
    cands: list[Path] = []
    if tr:
        cands.append(Path(tr))
    if src.name:
        cands.append(HERE.parent / "videos" / f"{src.stem}.captions.json")
    segs = None
    for cand in cands:
        try:
            if cand.exists():
                segs = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(segs, list) and segs:
                    break
                segs = None
        except Exception:
            segs = None
    if segs:
        t = clipper.narration_script(segs, float(c.get("start") or 0), float(c.get("end") or dur),
                                     source_title=str(c.get("source_title") or ""), creator="")
        if t:
            return t
    clip = Path(c.get("file") or "")
    return clipper.narration_script_from_text(srt_text(clip.with_suffix(".srt")), dur)


def process_clip(c: dict, voice: str, dry: bool, stinger: Path) -> tuple[bool, str]:
    clip = Path(c.get("file") or "")
    if not clip.exists():
        return False, "clip file missing"
    dur = float(c.get("duration") or 0) or narrate.duration(clip)
    text = c.get("narration") or source_script(c, dur)
    if not text:
        return False, "no caption text to narrate"
    if dry:
        return True, f"[dry] {dur:.1f}s: {text[:100]}"
    with tempfile.TemporaryDirectory() as td:
        wav = narrate.synthesize(text, Path(td) / "vo.wav", voice=voice)
        wav = narrate.fit_to_length(wav, max(1.0, dur - 0.25))
        tmp = clip.with_name(clip.stem + ".narr_tmp.mp4")
        ok = mux_narration(clip, wav, stinger, dur, tmp)
        if not ok:
            try:
                tmp.unlink()
            except Exception:
                pass
            return False, "mux failed"
        os.replace(tmp, clip)
    # Sidecar first: durable record that this clip's audio is narrated, independent
    # of whatever else is editing the pending JSON (board approvals, recut marking).
    try:
        side = clip.with_suffix(".narration.json")
        tmp_side = side.with_suffix(".tmp")
        tmp_side.write_text(json.dumps({"narrated": True, "narration": text, "voice": voice,
                                        "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                       indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp_side, side)
    except OSError:
        pass
    c["narrated"] = True
    c["narration"] = text
    c["audio"] = "narrated"
    return True, text[:100]


def merge_into_pending(path: Path, updates: dict[str, tuple[str, bool]]) -> None:
    """Re-read the pending file and merge narration fields by clip file path."""
    if not updates:
        return
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return
    changed = False
    for c in data.get("clips", []):
        u = updates.get(str(c.get("file") or ""))
        if u and u[1]:
            c["narrated"] = True
            c["narration"] = u[0]
            c["audio"] = "narrated"
            changed = True
    if changed:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Add narration audio to existing pending/approved clips")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--voice", default=narrate.VOICE)
    ap.add_argument("--job", default="", help="only pending file whose name contains this")
    ap.add_argument("--include-denied", action="store_true")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args(argv)
    from concurrent.futures import ThreadPoolExecutor, as_completed
    targets: list[dict] = []
    for f in sorted(PENDING.glob("*.json")):
        if args.job and args.job not in f.name:
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for c in data.get("clips", []):
            st = c.get("status", "pending")
            if st not in ("pending", "approved") and not (args.include_denied and st == "denied"):
                continue
            clip = Path(c.get("file") or "")
            if not clip.exists() or (c.get("narrated") and c.get("narration")) or clip.with_suffix(".narration.json").exists():
                continue
            targets.append(c)
    if args.limit:
        targets = targets[:args.limit]
    done = failed = 0
    # Pre-compute narration scripts in the main thread (cheap, deterministic),
    # then synthesize + mux in parallel (network/ffmpeg bound).
    with tempfile.TemporaryDirectory() as td:
        stinger = clipper.make_stinger(Path(td) / "stinger.wav")
        if args.dry_run:
            for c in targets:
                clip = Path(c.get("file") or "")
                dur = float(c.get("duration") or 0) or narrate.duration(clip)
                text = c.get("narration") or source_script(c, dur)
                if text:
                    done += 1
                    print("OK ", clip.name, "-> [dry]", text[:100], flush=True)
                else:
                    failed += 1
                    print("ERR", clip.name, "-> no caption text to narrate", flush=True)
        else:
            def work(c):
                clip = Path(c.get("file") or "")
                dur = float(c.get("duration") or 0) or narrate.duration(clip)
                text = c.get("narration") or source_script(c, dur)
                if not text:
                    return False, "no caption text to narrate", clip
                if clip.with_suffix(".narration.json").exists():
                    return True, "already done", clip
                with tempfile.TemporaryDirectory() as td2:
                    wav = narrate.synthesize(text, Path(td2) / "vo.wav", voice=args.voice)
                    wav = narrate.fit_to_length(wav, max(1.0, dur - 0.25))
                    tmp = clip.with_name(clip.stem + ".narr_tmp.mp4")
                    if not mux_narration(clip, wav, stinger, dur, tmp):
                        try:
                            tmp.unlink()
                        except Exception:
                            pass
                        return False, "mux failed", clip
                    os.replace(tmp, clip)
                side = clip.with_suffix(".narration.json")
                tmp_side = side.with_suffix(".tmp")
                tmp_side.write_text(json.dumps({"narrated": True, "narration": text, "voice": args.voice,
                                                "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                               indent=1, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp_side, side)
                return True, text, clip

            with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
                futs = {ex.submit(work, c): c for c in targets}
                for fut in as_completed(futs):
                    try:
                        ok, msg, clip = fut.result()
                    except Exception as exc:
                        ok, msg, clip = False, f"{type(exc).__name__}: {exc}", Path((futs[fut].get("file") or ""))
                    if ok:
                        done += 1
                        print("OK ", clip.name, "->", str(msg)[:100], flush=True)
                    else:
                        failed += 1
                        print("ERR", clip.name, "->", msg, flush=True)
            # One merge pass: fold sidecar narration back into pending records
            # (re-reading each file fresh so approvals/recut edits are preserved).
            for f in sorted(PENDING.glob("*.json")):
                try:
                    data = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                changed = False
                for c in data.get("clips", []):
                    if c.get("narrated"):
                        continue
                    try:
                        s = json.loads(Path(str(c.get("file") or "")).with_suffix(".narration.json").read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if s.get("narration"):
                        c["narrated"] = True
                        c["narration"] = s["narration"]
                        c["audio"] = "narrated"
                        changed = True
                if changed:
                    tmp = f.with_suffix(".tmp")
                    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
                    os.replace(tmp, f)
    print(json.dumps({"ok": True, "narrated": done, "failed": failed, "dry_run": args.dry_run,
                      "voice": args.voice}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
