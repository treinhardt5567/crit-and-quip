#!/usr/bin/env python3
"""Timing-matched AI dub: replace the clip's spoken lines with a synthetic voice
placed exactly on the original speech timeline (so the voice follows the speaker's
lip movement and rhythm instead of narrating over it).

How it stays in sync:
  * Take the source transcript cues inside the clip window (de-overlapped rolling cues).
  * For each cue synthesize the same spoken words with the chosen natural voice.
  * Time-stretch the synthesized cue (ffmpeg atempo) to fit the original cue's
    start/end duration, place it at the original cue start in a sample-accurate
    48 kHz timeline, trim before the next cue, and leave silence in the gaps.
  * Mux the dubbed timeline over the video (video stream untouched); the original
    audio is muted and the outro stinger is mixed back at the end.

Caveat: this matches phrase-level timing / talking windows (same words, same cue
starts, similar durations). True phoneme-level lip sync would need a lip-sync or
voice-conversion model; this gets the voice landing on the mouth movements and
matching the speaker's cadence.

Usage:
  python dub_sync.py --clip clip.mp4 --transcript caps.json --start 24.0 --duration 21.7
  python dub_sync.py --clip clip.mp4 --manifest path/to/manifest.json --index 0
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import wave
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import clipper  # noqa: E402
import narrate  # noqa: E402

SR = 48000
MAX_SPEED = 1.6
MIN_SPEED = 0.82
PAD_BEFORE = 0.06
PAD_AFTER = 0.05


def clean_text(text: str) -> str:
    t = str(text or "").replace("\u200b", "").replace("\xa0", " ").replace("\ufeff", "")
    t = re.sub(r"[>»]+", " ", t)
    t = re.sub(r"\b(?:um+|uh+|erm+|hmm+)\b[,.]?\s*", "", t, flags=re.I)
    t = re.sub(r"\b(\w+)(?:\s+\1\b)+", r"\1", t, flags=re.I)
    return re.sub(r"\s+", " ", t).strip()


def clip_cues(segments: list[dict], win_start: float, win_end: float) -> list[dict]:
    """Source cues overlapping [win_start, win_end], trimmed, rolling dupes removed."""
    raw = []
    for s in segments or []:
        try:
            a, b = float(s.get("start", 0)), float(s.get("end", 0))
        except Exception:
            continue
        t = clean_text(s.get("text", ""))
        if not t or b <= a:
            continue
        if b <= win_start or a >= win_end:
            continue
        raw.append({"start": max(a, win_start), "end": min(b, win_end), "text": t})
    raw.sort(key=lambda c: (c["start"], c["end"]))
    out: list[dict] = []
    for c in raw:
        if out:
            p = out[-1]
            # rolling auto-caption duplicate: mostly covered by the previous cue
            if c["end"] <= p["end"] - 0.05:
                continue
            if c["start"] < p["end"]:
                if c["text"].lower().startswith(p["text"].lower()) or p["text"].lower().endswith(c["text"].lower()):
                    # same rolling line; keep the longer/later one, don't double-speak
                    if c["end"] > p["end"] and len(c["text"]) > len(p["text"]):
                        p["end"] = c["end"]
                        p["text"] = c["text"]
                    continue
                # partial overlap cross-talk: keep first cue, trim second to start after it
                c["start"] = p["end"] + 0.02
                if c["end"] - c["start"] < 0.35:
                    continue
        if len(c["text"].split()) < 1:
            continue
        out.append(c)
    # Add small breathing room between cues so consecutive lines don't touch.
    for i, c in enumerate(out):
        nxt = out[i + 1]["start"] if i + 1 < len(out) else win_end
        c["end"] = min(c["end"], nxt - 0.03)
        if c["end"] <= c["start"]:
            c["end"] = c["start"] + 0.2
    # Merge cues from the same continuous talking window (small gaps) so the
    # synthetic voice reads whole phrases with natural prosody; the merged cue
    # still starts/ends exactly on the speaker's talking window.
    merged: list[dict] = []
    for c in out:
        if merged:
            p = merged[-1]
            if (c["start"] - p["end"]) <= 0.42 and (c["end"] - p["start"]) <= 6.5:
                p["end"] = c["end"]
                p["text"] = (p["text"] + " " + c["text"]).strip()
                continue
        merged.append(dict(c))
    return merged


def read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        assert w.getframerate() == SR and w.getnchannels() == 1 and w.getsampwidth() == 2
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


def write_wav(path: Path, samples: np.ndarray) -> None:
    x = np.clip(samples, -1.0, 1.0)
    pcm = (x * 32767.0).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())


def speed_adjust(wav_in: Path, wav_out: Path, factor: float) -> Path:
    if abs(factor - 1.0) < 0.015:
        return wav_in
    f = max(0.5, min(2.0, factor))
    p = clipper.run([clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(wav_in),
                     "-filter:a", f"atempo={f:.4f}", "-ar", str(SR), "-ac", "1", str(wav_out)])
    return wav_out if p.returncode == 0 and wav_out.exists() else wav_in


def synth_cue(cue: dict, voice: str, rate: str, td: Path, idx: int) -> dict:
    wav = td / f"cue_{idx:03d}.wav"
    narrate.synthesize(cue["text"], wav, voice=voice, rate=rate, pitch=narrate.DEFAULT_PITCH)
    return {"cue": cue, "wav": wav}


def dub_clip(clip_path: Path, segments: list[dict], clip_start: float, clip_end: float,
             voice: str = narrate.VOICE, rate: str = "+8%", out_path: Path | None = None,
             max_cues: int = 40) -> dict:
    """Dub `clip_path` with timing-matched synthetic lines; returns sync stats."""
    clip_path = Path(clip_path)
    out_path = Path(out_path) if out_path else clip_path.with_name(clip_path.stem + "_dub.mp4")
    clip_dur = narrate.duration(clip_path)
    if clip_dur <= 0:
        raise RuntimeError("could not read clip duration")
    cues = clip_cues(segments, clip_start, clip_end)[:max_cues]
    if not cues:
        raise RuntimeError("no transcript cues inside the clip window")
    timeline = np.zeros(int(np.ceil((clip_dur + 0.5) * SR)), dtype=np.float32)
    stats = []
    with tempfile.TemporaryDirectory() as td_s:
        td = Path(td_s)
        # synthesize in parallel (network bound)
        with ThreadPoolExecutor(max_workers=min(6, max(1, len(cues)))) as ex:
            futs = [ex.submit(synth_cue, c, voice, rate, td, i) for i, c in enumerate(cues)]
            items = [f.result() for f in as_completed(futs)]
        items.sort(key=lambda it: it["cue"]["start"])
        for it in items:
            c = it["cue"]
            try:
                y = read_wav(it["wav"])
            except Exception as exc:
                stats.append({"start": c["start"], "error": str(exc)})
                continue
            syn_dur = len(y) / SR
            target = max(0.35, (c["end"] - c["start"]) - PAD_BEFORE)
            ratio = syn_dur / target
            factor = min(MAX_SPEED, max(MIN_SPEED, ratio))
            y_path = speed_adjust(it["wav"], td / f"cue_{int(c['start']*1000)}_fit.wav", factor)
            if y_path != it["wav"]:
                y = read_wav(y_path)
            # trim to the cue window (small overhang) so we never bleed into the next mouth movement
            max_len = int((c["end"] - c["start"]) * SR)
            if len(y) > max_len:
                y = y[:max_len]
            fade = min(int(0.015 * SR), max(1, len(y) // 6))
            if fade > 1:
                y[:fade] *= np.linspace(0, 1, fade, dtype=np.float32)
                y[-fade:] *= np.linspace(1, 0, fade, dtype=np.float32)
            at = int(round((c["start"] - clip_start) * SR))
            if at < 0:
                y = y[-at:]; at = 0
            end_i = min(len(timeline), at + len(y))
            if end_i > at:
                timeline[at:end_i] += y[:end_i - at]
                stats.append({"start": round(c["start"] - clip_start, 2), "dur": round(c["end"] - c["start"], 2),
                              "synth": round(syn_dur, 2), "tempo": round(factor, 2),
                              "text": c["text"][:50], "aligned": True})
    # master: remove DC, normalise, short fade edges, leave tail room for stinger
    voiced = timeline[:int(clip_dur * SR)].copy()
    peak = float(np.max(np.abs(voiced))) if len(voiced) else 0.0
    if peak > 1e-6:
        voiced *= min(1.0, 0.92 / peak)
    # loudness-ish RMS boost to around -16 dBFS where speech exists
    rms = float(np.sqrt(np.mean(voiced[voiced != 0] ** 2))) if np.any(voiced != 0) else 0.0
    if rms > 1e-6:
        voiced *= min(3.0, 0.16 / rms)
    voiced = np.clip(voiced, -0.95, 0.95)
    fin = int(0.01 * SR)
    if fin > 1 and len(voiced) > fin:
        voiced[:fin] *= np.linspace(0, 1, fin, dtype=np.float32)
    fout = int(0.15 * SR)
    if fout > 1 and len(voiced) > fout:
        voiced[-fout:] *= np.linspace(1, 0, fout, dtype=np.float32)
    td = Path(tempfile.mkdtemp(prefix="dub_"))
    wav = td / "dub.wav"
    write_wav(wav, voiced)
    # stinger at the outro freeze-frame
    stinger = clipper.make_stinger(td / "stinger.wav")
    tmp_out = clip_path.with_name(clip_path.stem + ".dub_tmp.mp4") if out_path.parent == clip_path.parent else out_path
    parts = [f"[1:a]aresample={SR},aformat=channel_layouts=stereo[vo]"]
    cmd = [clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
           "-i", str(clip_path), "-i", str(wav), "-i", str(stinger)]
    delay_ms = int(max(0.0, clip_dur - 1.3) * 1000)
    parts.append(f"[2:a]adelay={delay_ms}|{delay_ms},volume=0.8,aresample={SR},aformat=channel_layouts=stereo[sfx];"
                 "[vo][sfx]amix=inputs=2:duration=first:normalize=0,"
                 "alimiter=limit=0.97:attack=5:release=60[a]")
    cmd += ["-filter_complex", ";".join(parts), "-map", "0:v", "-map", "[a]",
            "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-ar", str(SR),
            "-shortest", "-movflags", "+faststart", str(tmp_out)]
    p = clipper.run(cmd, timeout=300)
    if p.returncode != 0:
        raise RuntimeError("dub mux failed: " + (p.stderr or "")[-300:])
    os.replace(tmp_out, out_path)
    shutil.rmtree(td, ignore_errors=True)
    placed = [s for s in stats if s.get("aligned")]
    return {"ok": True, "out": str(out_path), "voice": voice, "clip_seconds": round(clip_dur, 2),
            "cues": len(cues), "dub_cues": len(placed), "avg_tempo": round(
                sum(s.get("tempo", 1.0) for s in placed) / max(1, len(placed)), 2),
            "cues_detail": stats}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Timing-matched AI dub for a clip")
    ap.add_argument("--clip", required=True)
    ap.add_argument("--transcript", default="")
    ap.add_argument("--manifest", default="")
    ap.add_argument("--index", type=int, default=0)
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--duration", type=float, default=None)
    ap.add_argument("--voice", default=narrate.VOICE)
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    clip = Path(args.clip)
    segments = None
    start = args.start
    dur = args.duration
    if args.manifest:
        mf = json.loads(Path(args.manifest).read_text(encoding="utf-8"))
        segs_path = (mf.get("settings") or {}).get("transcript")
        if segs_path and Path(segs_path).exists():
            segments = json.loads(Path(segs_path).read_text(encoding="utf-8"))
        cl = mf.get("clips", [])[args.index]
        start = float(cl["start"]); dur = float(cl["duration"])
    if args.transcript:
        segments = json.loads(Path(args.transcript).read_text(encoding="utf-8"))
    if segments is None:
        ap.error("need --transcript or --manifest with a transcript")
    if start is None:
        start = 0.0
    if dur is None:
        dur = narrate.duration(clip)
    res = dub_clip(clip, segments, start, start + dur, voice=args.voice,
                   out_path=Path(args.out) if args.out else None)
    print(json.dumps(res, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
