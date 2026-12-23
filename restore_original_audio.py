#!/usr/bin/env python3
"""Remove the AI narration/dub track from existing clips and restore original source audio.

User: no AI dubs. For every pending/approved clip that has a narration sidecar
(`<clip>.narration.json`), the source audio is re-extracted from the source video
at the clip's bounds (with the outro stinger re-mixed), the video stream is copied
untouched, the sidecar is removed and the pending record's narration fields cleared.

Usage:
  python restore_original_audio.py --dry-run
  python restore_original_audio.py [--workers 4]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import clipper  # noqa: E402
import narrate  # noqa: E402

PENDING = HERE / "daily_clips" / "appdata" / "Pending approval"


def _job_dir(c: dict) -> Path:
    jd = Path(str(c.get("job_dir") or ""))
    if jd.is_dir():
        return jd
    # fallback: parent of clips/ dir
    p = Path(str(c.get("file") or "")).parent.parent
    return p


def source_for(c: dict) -> Path | None:
    jd = _job_dir(c)
    try:
        mf = json.loads((jd / "manifest.json").read_text(encoding="utf-8"))
        src = Path(str(mf.get("source") or ""))
        if src.exists():
            return src
    except Exception:
        pass
    return None


def restore_clip(clip: Path, source: Path, start: float, dur: float, stinger: Path) -> tuple[bool, str]:
    tmp = clip.with_name(clip.stem + ".restore_tmp.mp4")
    parts = [
        f"[1:a]atrim=0:{dur:.3f},asetpts=PTS-STARTPTS,"
        "afade=t=in:st=0:d=0.018,"
        f"afade=t=out:st={max(0.0, dur - 0.12):.3f}:d=0.12,"
        "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[base]"
    ]
    cmd = [clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(clip), "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", str(source)]
    if dur > 6.0 and stinger.exists():
        cmd += ["-i", str(stinger)]
        delay_ms = int(max(0.0, dur - 1.3) * 1000)
        parts.append(f"[2:a]adelay={delay_ms}|{delay_ms},volume=0.85[sfx];"
                     "[base][sfx]amix=inputs=2:duration=first:normalize=0,"
                     "alimiter=limit=0.97:attack=5:release=60[a]")
    else:
        parts.append("[base]alimiter=limit=0.97:attack=5:release=60[a]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", "48000",
            "-shortest", "-movflags", "+faststart", str(tmp)]
    p = clipper.run(cmd, timeout=300)
    if p.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 10_000:
        try:
            tmp.unlink()
        except OSError:
            pass
        return False, (p.stderr or "")[-200:]
    os.replace(tmp, clip)
    return True, "ok"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Restore original audio on narrated clips")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args(argv)
    jobs: list[dict] = []
    seen: set[str] = set()
    for f in sorted(PENDING.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for c in d.get("clips", []):
            if c.get("status") not in ("pending", "approved"):
                continue
            clip = Path(str(c.get("file") or ""))
            if not clip.exists() or str(clip) in seen:
                continue
            side = clip.with_suffix(".narration.json")
            if not side.exists() and not c.get("narrated"):
                continue
            src = source_for(c)
            if not src:
                print("SKIP", clip.name, "-> source video missing", flush=True)
                continue
            seen.add(str(clip))
            jobs.append({"clip": clip, "source": src, "start": float(c.get("start") or 0.0),
                         "side": side})
    print(f"clips to restore: {len(jobs)}", flush=True)
    if args.dry_run:
        for j in jobs[:10]:
            print("  ", j["clip"].name, "<-", j["source"].name, "@", j["start"])
        return 0
    ok = fail = 0
    with tempfile.TemporaryDirectory() as td:
        stinger = clipper.make_stinger(Path(td) / "stinger.wav")

        def work(j):
            clip = j["clip"]
            dur = narrate.duration(clip)
            if dur <= 0:
                return False, "bad duration", clip, j
            good, msg = restore_clip(clip, j["source"], j["start"], dur, stinger)
            if good:
                try:
                    j["side"].unlink()
                except OSError:
                    pass
            return good, msg, clip, j

        with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futs = {ex.submit(work, j): j for j in jobs}
            for fut in as_completed(futs):
                try:
                    good, msg, clip, j = fut.result()
                except Exception as exc:
                    good, msg, clip, j = False, f"{type(exc).__name__}: {exc}", futs[fut]["clip"], futs[fut]
                if good:
                    ok += 1
                    print("OK ", clip.name, flush=True)
                else:
                    fail += 1
                    print("ERR", clip.name, "->", msg, flush=True)
    # Clear narration fields from pending records (re-read fresh; atomic replace).
    restored = {str(j["clip"]): True for j in jobs}
    for f in sorted(PENDING.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        changed = False
        for c in d.get("clips", []):
            clip = str(c.get("file") or "")
            if not Path(clip).with_suffix(".narration.json").exists() and (clip in restored or c.get("narrated")):
                if c.get("narrated") or c.get("narration") or c.get("audio") == "narrated":
                    for k in ("narrated", "narration"):
                        c.pop(k, None)
                    if c.get("audio") == "narrated":
                        c["audio"] = "source"
                    changed = True
        if changed:
            tmp = f.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, f)
    print(json.dumps({"ok": True, "restored": ok, "failed": fail}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
