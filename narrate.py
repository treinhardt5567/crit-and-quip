#!/usr/bin/env python3
"""Narrated clips: turn a raw cut into an original narrated Short.

The clip's *original audio is muted*. A written commentary track (meanwhile voice:
what happened, why it's funny, the payoff) is rendered with edge-tts (Microsoft
Neural voices — the natural-sounding ones, never robotic SAPI voices) and
becomes the clip's only audio. The clip is therefore an original work: commentary
+ edited footage, not a re-upload.

Usage:
  python narrate.py --list                        # available narration voices
  python narrate.py clip.mp4 --script-file out.mp4   # write a commentary track
  python narrate.py clip.mp4 --text "..." --out out.mp4
  python narrate.py clip.mp4                       # auto-commentary from transcript
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import clipper  # noqa: E402

# Curated natural voices only — the newest multilingual neural voices, not the old
# stock/default reading voices (Guy, Aria, Jenny, Ana, Christopher, Eric, Roger, Steffan...).
VOICE = "en-US-AndrewMultilingualNeural"   # natural male, sports-commentator energy
NATURAL_VOICES = (
    "en-US-AndrewMultilingualNeural",
    "en-US-BrianMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "en-US-AvaMultilingualNeural",
    "en-GB-OliverNeural",
    "en-AU-WilliamMultilingualNeural",
)
_BLOCKED_VOICES = {
    "en-US-GuyNeural", "en-US-AriaNeural", "en-US-JennyNeural", "en-US-AnaNeural",
    "en-US-ChristopherNeural", "en-US-EricNeural", "en-US-RogerNeural", "en-US-SteffanNeural",
    "en-US-MichelleNeural",
}
DEFAULT_RATE = "+8%"
DEFAULT_PITCH = "+2Hz"


def _voice_chain(voice: str | None) -> list[str]:
    """Requested voice first (unless it's a stock/default voice), then natural fallbacks."""
    chain: list[str] = []
    if voice and voice not in _BLOCKED_VOICES:
        chain.append(voice)
    for v in NATURAL_VOICES:
        if v not in chain:
            chain.append(v)
    return chain


async def _synth(text: str, path: Path, voice: str, rate: str, pitch: str) -> None:
    import edge_tts
    last = None
    for v in _voice_chain(voice):
        try:
            c = edge_tts.Communicate(text, v, rate=rate, pitch=pitch)
            await c.save(str(path))
            if path.exists() and path.stat().st_size > 500:
                return
        except Exception as exc:  # try the next natural voice
            last = exc
    raise RuntimeError(f"edge-tts failed for all voices: {last}")


def synthesize(text: str, out_wav: Path, voice: str = VOICE, rate: str = DEFAULT_RATE,
               pitch: str = DEFAULT_PITCH) -> Path:
    """Render `text` to a 48 kHz mono wav via the natural Neural voice."""
    text = " ".join(str(text or "").split()).strip()
    if not text:
        raise ValueError("empty narration text")
    mp3 = out_wav.with_suffix(".mp3")
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    asyncio.run(_synth(text, mp3, voice, rate, pitch))
    p = clipper.run([clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp3),
                     "-ar", "48000", "-ac", "1", str(out_wav)])
    if p.returncode != 0:
        raise RuntimeError("ffmpeg decode of narration failed: " + (p.stderr or "")[-300:])
    return out_wav


def duration(path: Path) -> float:
    p = clipper.run([clipper.FFMPEG, "-hide_banner", "-i", str(path)])
    import re
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)) if m else 0.0


def fit_to_length(wav: Path, target: float, rate: str | None = None) -> Path:
    """If narration runs long, speed it up (atempo, pitch preserved) to fit `target` seconds."""
    d = duration(wav)
    if d <= 0 or d <= target + 0.25:
        return wav
    factor = min(2.0, d / max(0.5, target - 0.2))
    out = wav.with_name(wav.stem + "_fit.wav")
    chain = f"atempo={factor:.4f}"
    if factor > 2.0:
        chain = "atempo=2.0,atempo=%.4f" % (factor / 2.0)
    p = clipper.run([clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-i", str(wav),
                     "-filter:a", chain, str(out)])
    if p.returncode != 0:
        return wav
    return out


def auto_script(lines: list[str], title: str = "", creator: str = "") -> str:
    """Draft a commentary line from the clip's spoken sentences (fallback when no script given)."""
    lines = [l.strip() for l in (lines or []) if l and l.strip()]
    if not lines:
        return ""
    who = f"{creator} " if creator else ""
    core = " ".join(lines[:3])
    if len(core) > 300:
        core = core[:297].rsplit(" ", 1)[0] + "..."
    return f"Okay so {who}just said — {core}"


def narrate_clip(clip_path: Path, out_path: Path, text: str, voice: str = VOICE,
                 rate: str = DEFAULT_RATE, target_len: float | None = None) -> dict:
    """Mute the clip's audio and replace it with the narration track.

    Returns {'ok', 'out', 'voice', 'narration_seconds', 'clip_seconds'}.
    """
    clip_path = Path(clip_path); out_path = Path(out_path)
    with tempfile.TemporaryDirectory() as td:
        wav = synthesize(text, Path(td) / "narration.wav", voice=voice, rate=rate)
        clip_dur = duration(clip_path)
        target = target_len if target_len else max(1.0, clip_dur - 0.6)
        wav = fit_to_length(wav, target)
        nar_dur = duration(wav)
        # mixed: film (muted) + narration at front, tiny room tone none; loudness normalised
        cmd = [clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
               "-i", str(clip_path), "-i", str(wav),
               "-filter_complex",
               "[0:a]volume=0.0[orig];[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,apad=whole_dur="
               f"{clip_dur:.3f}[vo];[orig][vo]amix=inputs=2:duration=first:normalize=0[a]",
               "-map", "0:v", "-map", "[a]",
               "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest", "-movflags", "+faststart",
               str(out_path)]
        p = clipper.run(cmd)
        if p.returncode != 0:
            # fallback: simply swap the audio stream
            cmd2 = [clipper.FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(clip_path), "-i", str(wav), "-map", "0:v", "-map", "1:a",
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest",
                    "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", str(out_path)]
            p2 = clipper.run(cmd2)
            if p2.returncode != 0:
                raise RuntimeError("narration mux failed: " + (p2.stderr or p.stderr or "")[-400:])
    return {"ok": True, "out": str(out_path), "voice": voice, "narration_seconds": round(nar_dur, 2),
            "clip_seconds": round(clip_dur, 2)}


def list_voices(limit: int = 0) -> list[dict]:
    import edge_tts
    vs = asyncio.run(edge_tts.list_voices())
    out = [{"short": v.get("ShortName"), "gender": v.get("Gender"), "locale": v.get("Locale")}
           for v in vs if str(v.get("Locale", "")).startswith("en-") and v.get("ShortName", "").startswith(("en-US", "en-GB", "en-AU"))]
    out.sort(key=lambda v: (v["locale"], v["short"]))
    return out[:limit] if limit else out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Narrate a clip with a natural voice (original commentary track)")
    ap.add_argument("clip", nargs="?")
    ap.add_argument("--text", default="")
    ap.add_argument("--script-file", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--voice", default=VOICE)
    ap.add_argument("--rate", default=DEFAULT_RATE)
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args(argv)
    if args.list:
        for v in list_voices():
            print(f"{v['short']:34s} {v['gender']:6s} {v['locale']}")
        return 0
    if not args.clip:
        ap.error("clip path required")
    text = args.text or (Path(args.script_file).read_text(encoding="utf-8") if args.script_file else "")
    if not text:
        ap.error("provide --text or --script-file")
    out = Path(args.out) if args.out else Path(args.clip).with_name(Path(args.clip).stem + "_narrated.mp4")
    res = narrate_clip(Path(args.clip), out, text, voice=args.voice, rate=args.rate)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
