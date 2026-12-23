#!/usr/bin/env python3
"""Crit & Quip clipper.

Turns a local gameplay recording (OBS capture recommended) into vertical
1080x1920 Shorts/Reels with original audio only — no synthetic/TTS voices
are ever generated. Audio is always the source recording, optionally mixed
with a real human voiceover file.

What it does per recording:
  1. Finds the actual high-energy *moments* (loudness peaks are centered in
     their clip instead of sitting wherever the clip window happens to start).
  2. Scores moments with transcript keywords when a .srt/.vtt/.json transcript
     is available (auto-discovered next to the video, or --transcript).
  3. Renders 9:16 clips (blurred background fill or center crop) with
     karaoke-style captions, an auto-picked suggested hook, a @critandquip
     watermark, a short outro card, light fades and a loudness-normalized
     game mix.
  4. Writes manifest.json (title ideas, description, hashtags), review.md,
     and uploads.csv for the YouTube "add videos" bulk uploader.

Examples:
  python clipper.py recording.mp4 --game overwatch --clips 3
  python clipper.py VODs\\ --transcript captions.srt --clips 4 --hook "You won't believe this"
  python clipper.py recording.mp4 --layout crop --clip-length 22 --clips 5 --no-caption-bar
  python clipper.py recording.mp4 --voiceover my_mic.wav
"""
from __future__ import annotations

import sys as _sys
try:
    _sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

import argparse
import csv
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

try:
    import imageio_ffmpeg

    FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
except Exception:  # pragma: no cover
    FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}

BRAND_HANDLE = "@critandquip"
BRAND_NAME = "Crit & Quip"

# ---------------------------------------------------------------------------
# Brand / copy
# ---------------------------------------------------------------------------
# Words that tend to accompany big moments in gameplay/commentary VODs.
# Regex based so "hahaha", "nooo way" etc. still count. Weights 2 (mild) .. 6 (hype).
KEYWORDS: dict[str, tuple[re.Pattern, int]] = {
    kw: (re.compile(r"\b" + pat + r"\b"), weight)
    for kw, pat, weight in [
        ("oh my god", r"oh\s*my\s*god|omg", 6),
        ("no way", r"(no+|nope?)\s+way", 6),
        ("are you kidding", r"are you (kidding|serious)", 6),
        ("no shot", r"no shot", 6),
        ("one hp", r"(one|1)\s*hp|one (more )?hit", 6),
        ("clutch", r"clutch(est)?", 5),
        ("pentakill", r"penta ?kill", 6),
        ("team kill", r"team ?kill", 6),
        ("ace", r"\bace\b", 4),
        ("triple", r"triple|tripple", 5),
        ("quad", r"quad(ra)?", 5),
        ("what was that", r"what was that", 5),
        ("look at this", r"look at (this|him|her|that)", 5),
        ("unbelievable", r"unbelievable", 5),
        ("insane", r"insane|insanely", 5),
        ("holy", r"holy|holly", 4),
        ("what", r"what+", 2),
        ("bro", r"bro+", 2),
        ("that's crazy", r"(that'?s|that is|this is) (so )?(crazy|nuts|wild)", 5),
        ("let's go", r"(let'?s|lets|let us)\s*go+", 5),
        ("yooo", r"yo+", 4),
        ("pog", r"pog(champ)?", 3),
        ("game over", r"game over", 4),
        ("low health", r"low (health|hp)", 4),
        ("diff", r"\bdiff\b", 3),
        ("throw", r"throw(ing|n|ed)?", 4),
        ("whiff", r"whiff(ed|s)?", 4),
        ("clipped", r"clipped|clipping", 4),
        ("gg", r"\bggs?\b", 2),
        ("oh no", r"oh no+", 3),
        ("he's dead", r"(he'?s|hes|she'?s|shes|he is|she is) dead", 4),
        ("behind", r"behind", 2),
        ("ultimate", r"ult(imate)?", 3),
        ("hahaha", r"(ha){3,}|lol+|lmao+", 3),
        ("laugh", r"laugh(ing|s)?", 2),
        ("destroyed", r"destroy(ed|ing)|destroy", 4),
        ("cooked", r"cooked", 4),
        ("boss", r"boss", 2),
        ("drop", r"drop(ped)?", 3),
        ("loot", r"loot", 2),
        ("wait", r"wait+", 2),
        ("cooked", r"(?<!re)cooked", 4),
        ("vision", r"seeing the vision|the vision", 3),
        ("that is a game changer", r"game ?changer", 5),
        ("prompting its own", r"(prompting|wrote|writing) (its|his|her) own", 5),
        ("is he still", r"(he|she|it) (is|'s) still (cooking|doing|going)", 5),
        ("it died", r"(it|he|she) died", 5),
        ("is that good", r"is that (good|bad)|does that mean", 3),
        ("impossible", r"impossible", 3),
    ]
}
# Words like "what", "wait", "boss", "drop" are spoken constantly in commentary;
# they only count as exclamations ("what?!", "wait?!", "boss?!").
_CASUAL_KW = {"what", "wait", "boss", "drop", "loot", "behind", "gg"}
_EXCLAIM_RE = re.compile(r"\b(what+|wait+|boss|drop|loot|behind|gg+)(?=\s*[?!])", re.I)


def _keyword_key(word: str) -> str:
    word = word.lower()
    if word.startswith("wait"):
        return "wait"
    if word.startswith("gg"):
        return "gg"
    return word


def text_weight(text: str) -> float:
    """Keyword weight of a piece of spoken text."""
    low = text.lower()
    total = 0.0
    for kw, (pat, weight) in KEYWORDS.items():
        if kw in _CASUAL_KW:
            continue
        count = len(pat.findall(low))
        if count:
            total += weight * min(count, 2)
    for m in _EXCLAIM_RE.finditer(text):
        # "wait," (the reveal kind) counts once too.
        word = m.group(1).lower()
        if word.startswith("wait") or text[m.end():m.end() + 1] in "?!":
            total += KEYWORDS[_keyword_key(word)][1]
    return total

GAME_HASHTAGS = {
    "overwatch": ["#overwatch", "#overwatch2", "#shorts", "#gaming", "#critandquip"],
    "runescape": ["#runescape", "#osrs", "#shorts", "#gaming", "#critandquip"],
    "gtav": ["#gtav", "#gta5", "#gtaonline", "#shorts", "#gaming", "#critandquip"],
    "minecraft": ["#minecraft", "#shorts", "#gaming", "#critandquip"],
    "gaming": ["#gaming", "#shorts", "#critandquip"],
    "memes": ["#memes", "#funny", "#shorts", "#critandquip"],
}

GAME_LABEL = {
    "overwatch": "Overwatch",
    "runescape": "RuneScape",
    "gtav": "GTA V",
    "minecraft": "Minecraft",
    "gaming": "gaming",
    "memes": "Memes",
}

# Clean ideas for clips with no usable transcript keyword.
TITLE_BANK = [
    "Wait for it...",
    "No way that just happened",
    "Turn your volume up for this one",
    "Clip of the day",
]

# Words that make a bad/tacky hook when pulled out of a caption as-is.
WEAK_HOOK_WORDS = {
    "what", "wait", "bro", "oh", "no", "look", "at", "this", "that", "is", "he", "she",
    "was", "my", "the", "a", "an", "behind", "loot", "boss", "drop", "laugh", "gg", "ult",
}


# ---------------------------------------------------------------------------
# ffmpeg helpers
# ---------------------------------------------------------------------------
def run(cmd: list[str], cwd: Path | None = None, timeout: int | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def probe_duration(path: Path) -> float:
    p = run([FFMPEG, "-hide_banner", "-i", str(path)])
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", p.stderr)
    if not m:
        raise RuntimeError(f"Could not determine duration of {path}:\n{p.stderr[-800:]}")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def extract_mono_audio(path: Path, sr: int = 16000) -> np.ndarray:
    p = subprocess.run(
        [
            FFMPEG, "-hide_banner", "-loglevel", "error",
            "-i", str(path),
            "-vn", "-ac", "1", "-ar", str(sr),
            "-f", "f32le", "-",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if p.returncode != 0:
        raise RuntimeError(f"Audio extraction failed for {path}:\n{p.stderr.decode('utf-8', 'replace')[-800:]}")
    if not p.stdout:
        return np.zeros(0, dtype=np.float32)
    return np.frombuffer(p.stdout, dtype=np.float32)


def audio_levels(mono: np.ndarray, sr: int, hop: float = 0.5) -> np.ndarray:
    """Return a 0..1 loudness curve (robust to a static noise floor) sampled every `hop` seconds."""
    if mono.size == 0:
        return np.zeros(0, dtype=np.float64)
    n = max(1, int(sr * hop))
    frames = mono.size // n
    if frames == 0:
        return np.zeros(0, dtype=np.float64)
    x = mono[: frames * n].reshape(frames, n).astype(np.float64)
    rms = np.sqrt(np.mean(x * x, axis=1) + 1e-12)
    db = 20.0 * np.log10(np.maximum(rms, 1e-6))
    floor = float(np.percentile(db, 20))
    # Frames sitting at the noise floor (silence, a constant hum) are worth nothing.
    db = np.maximum(db, floor)
    top = float(np.percentile(db, 97))
    norm = np.clip((db - floor) / max(top - floor, 1e-6), 0.0, 1.0)
    # Light smoothing so a single transient doesn't dominate, without flattening peaks.
    if norm.size >= 3:
        norm = np.convolve(norm, [0.25, 0.5, 0.25], mode="same")
    return norm


_ENCODER_CACHE = Path(__file__).resolve().parent / ".encoder_cache.json"


def _probe_hw_encoder(name: str) -> bool:
    """Cheap 0.4 s test encode: does this GPU encoder actually work on this machine?"""
    cmd = [FFMPEG, "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
           "-i", "testsrc2=size=256x256:rate=30:duration=0.4", "-c:v", name]
    if name == "h264_amf":
        cmd += ["-quality", "speed"]
    cmd += ["-f", "null", "-"]
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return p.returncode == 0
    except Exception:
        return False


def detect_encoder() -> str:
    """Pick the fastest working hardware H.264 encoder (NVENC / AMF / QSV), else libx264.

    Results are cached so the probe cost is paid once per machine.
    """
    p = run([FFMPEG, "-hide_banner", "-encoders"])
    listed = p.stdout + (p.stderr or "")
    candidates = [e for e in ("h264_nvenc", "h264_amf", "h264_qsv") if e in listed]
    cache: dict = {}
    try:
        cache = json.loads(_ENCODER_CACHE.read_text(encoding="utf-8"))
    except Exception:
        cache = {}
    changed = False
    chosen = "libx264"
    for enc in candidates:
        ok = cache.get(enc)
        if ok is None:
            ok = _probe_hw_encoder(enc)
            cache[enc] = ok
            changed = True
        if ok:
            chosen = enc
            break
    if changed:
        try:
            _ENCODER_CACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
        except OSError:
            pass
    return chosen


# ---------------------------------------------------------------------------
# Signature outro sting
# ---------------------------------------------------------------------------
def make_stinger(path: Path, sr: int = 48000, dur: float = 0.55) -> Path:
    """Crit & Quip's one signature sting: a bright two-note 'ding-pop' — synthesized
    here (no samples, no licensing), so it's the same sound on every clip."""
    import wave

    n = int(sr * dur)
    t = np.arange(n, dtype=np.float64) / sr
    out = np.zeros(n, dtype=np.float64)

    def tone(freq: float, start: float, length: float, gain: float, decay: float, harmonics: bool = True) -> None:
        i0 = int(start * sr)
        m = int(length * sr)
        if i0 >= n:
            return
        m = min(m, n - i0)
        tt = np.arange(m, dtype=np.float64) / sr
        env = np.exp(-tt / decay) * np.minimum(1.0, tt / 0.004)
        w = np.sin(2 * np.pi * freq * tt)
        if harmonics:
            w += 0.35 * np.sin(2 * np.pi * freq * 2 * tt) * np.exp(-tt / (decay * 0.6))
            w += 0.18 * np.sin(2 * np.pi * freq * 3 * tt) * np.exp(-tt / (decay * 0.4))
        out[i0:i0 + m] += gain * env * w

    # G#5 -> D#6: a rising "da-DING" with a tiny sparkle on top like a badge stamp.
    tone(830.61, 0.00, 0.18, 0.55, 0.055)
    tone(1244.51, 0.085, 0.46, 0.62, 0.16)
    tone(2489.02, 0.085, 0.30, 0.10, 0.09, harmonics=False)  # octave sparkle
    # short high-passed noise tick at the transient so it reads as a "stamp"
    rng = np.random.default_rng(7)
    m = int(0.02 * sr)
    tick = rng.standard_normal(m) * np.linspace(1, 0, m) ** 3
    tick -= np.convolve(tick, np.ones(8) / 8, mode="same")
    i0 = int(0.085 * sr)
    out[i0:i0 + m] += 0.10 * tick
    # tiny room tail
    d = int(0.09 * sr)
    out[d:] += 0.22 * out[:-d]
    peak = float(np.max(np.abs(out))) or 1.0
    out = out / peak * 0.82
    pcm = (out * 32767.0).astype(np.int16)
    stereo = np.repeat(pcm[:, None], 2, axis=1)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(stereo.tobytes())
    return path


# ---------------------------------------------------------------------------
# Transcript parsing
# ---------------------------------------------------------------------------
def parse_timestamp(value: str) -> float:
    value = value.strip().replace(",", ".")
    parts = value.split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return 0.0


_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]*\}")


def parse_srt(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n")
    segments: list[dict] = []
    for block in re.split(r"\n\s*\n", text.strip()):
        lines = [ln.rstrip() for ln in block.split("\n") if ln.strip()]
        for i, line in enumerate(lines):
            if "-->" in line:
                left, right = line.split("-->", 1)
                end_token = right.strip().split()[0] if right.strip() else "0"
                body = " ".join(lines[i + 1 :]).strip()
                body = re.sub(r"\s+", " ", _TAG_RE.sub("", body)).strip()
                start, end = parse_timestamp(left), parse_timestamp(end_token)
                if body and end > start:
                    segments.append({"start": start, "end": end, "text": body})
                break
    return split_run_on_segments(segments)


_PHRASE_BREAK = re.compile(r"(?<=[.!?])\s+|\s*[,;:]\s+|\s+\u2014\s+|\s+-\s+")


def split_run_on_segments(segments: list[dict], max_words: int = 7, max_chars: int = 44) -> list[dict]:
    """Break long transcript lines (run-on captions, YouTube auto tracks) into short
    spoken-length phrases, timed proportionally by character count. Short lines pass through."""
    out: list[dict] = []
    for seg in segments:
        text = re.sub(r"\s+", " ", str(seg.get("text", ""))).strip()
        st, en = float(seg.get("start", 0)), float(seg.get("end", 0))
        dur = en - st
        words = text.split(" ")
        if not text or dur <= 0 or (len(words) <= max_words and len(text) <= max_chars):
            if text and dur > 0:
                out.append({"start": st, "end": en, "text": text})
            continue
        # 1) split on natural punctuation, 2) wrap the pieces into <= max_words chunks.
        pieces: list[str] = []
        for part in _PHRASE_BREAK.split(text):
            part = part.strip(" ,;:")
            if part:
                pieces.append(part)
        chunks: list[str] = []
        cur = ""
        for part in pieces:
            pwords = part.split(" ")
            if len(pwords) > max_words:
                if cur:
                    chunks.append(cur)
                    cur = ""
                # greedy word wrap for a long unpunctuated piece
                for w in pwords:
                    trial = (cur + " " + w).strip()
                    if cur and len(trial) > max_chars:
                        chunks.append(cur)
                        cur = w
                    else:
                        cur = trial
                continue
            trial = (cur + " " + part).strip()
            if cur and (len(trial.split(" ")) > max_words or len(trial) > max_chars):
                chunks.append(cur)
                cur = part
            else:
                cur = trial
        if cur:
            chunks.append(cur)
        if len(chunks) <= 1:
            out.append({"start": st, "end": en, "text": text})
            continue
        weights = [max(len(c), 1) + 2 for c in chunks]  # +2 ≈ the pause a split implies
        total = float(sum(weights))
        t = st
        for c, w in zip(chunks, weights):
            d = dur * w / total
            out.append({"start": round(t, 3), "end": round(t + d, 3), "text": c})
            t += d
    return out


def parse_transcript(path: Path) -> list[dict]:
    suffix = path.suffix.lower()
    if suffix in {".srt", ".vtt"}:
        segs = parse_srt(path)
    elif suffix == ".json":
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Unreadable JSON transcript {path}: {exc}") from exc
        if isinstance(data, dict) and "segments" in data:
            raw = data.get("segments", [])
        elif isinstance(data, list):
            raw = data
        else:
            raise ValueError(f"Not a transcript JSON (expected a list or {{'segments': [...]}}): {path}")
        segs = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            if "start" in item and "end" in item:
                start, end = float(item["start"]), float(item["end"])
            elif "start" in item and "duration" in item:
                start, end = float(item["start"]), float(item["start"]) + float(item["duration"])
            else:
                continue
            text = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff\u200e\u200f\u202a-\u202e\u00ad]", "", str(item.get("text", ""))).strip()
            if text and end > start:
                segs.append({"start": start, "end": end, "text": re.sub(r"\s+", " ", text).strip()})
    else:
        raise ValueError(f"Unsupported transcript format: {path}")
    segs.sort(key=lambda s: s["start"])
    if suffix == ".json":
        segs = split_run_on_segments(segs)
    return segs


def maybe_auto_transcribe(video: Path, workdir: Path) -> list[dict] | None:
    """Optional local Whisper transcription if faster-whisper is installed."""
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except Exception:
        print("  (no local Whisper backend installed; continuing with audio-energy detection only)")
        return None
    try:
        model = WhisperModel("small.en", device="auto", compute_type="int8")
        segments, _info = model.transcribe(str(video), vad_filter=True)
        out = []
        for seg in segments:
            text = re.sub(r"\s+", " ", str(seg.text)).strip()
            if text and float(seg.end) > float(seg.start):
                out.append({"start": float(seg.start), "end": float(seg.end), "text": text})
        return out
    except Exception as exc:  # pragma: no cover
        print(f"  (auto-transcription unavailable: {exc})")
        return None


# ---------------------------------------------------------------------------
# Approval history → what the user actually keeps (high-view, clippable moments)
# ---------------------------------------------------------------------------
_HIST_STOP = set(
    "the a an and or but to of in on at for is it he she they we you i my your his her that this "
    "with by from as be was were are been being have has had do does did not no yes so just like "
    "what wait oh well okay ok then than there here out up down off over into about".split()
)


def learn_history(pending_dir: Path) -> dict | None:
    """Learn which spoken words / sources the user approves vs denies.

    Returns {'approved': {token: weight}, 'denied': {...}, 'approved_src': {...}, 'denied_src': {...}}
    or None when there is no history yet.
    """
    if not pending_dir or not pending_dir.exists():
        return None
    approved: dict[str, float] = {}
    denied: dict[str, float] = {}
    app_src: dict[str, float] = {}
    den_src: dict[str, float] = {}
    app_dur: list[float] = []
    den_dur: list[float] = []
    hints: dict[str, int] = {}
    n_app = n_den = 0

    def toks(text: str) -> list[str]:
        return [w for w in re.findall(r"[a-z']{3,}", str(text or "").lower()) if w not in _HIST_STOP]

    ch_app: dict[str, int] = {}
    ch_den: dict[str, int] = {}
    app_c: dict[str, int] = {}
    den_c: dict[str, int] = {}
    seen_ids: set[str] = set()
    for f in pending_dir.glob("*.json"):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        for c in d.get("clips", []):
            st = c.get("status")
            if st not in ("approved", "denied"):
                continue
            # one decision per clip even if a pending record was rewritten in place
            cid = f"{f.stem}::{Path(str(c.get('file') or c.get('clip') or '')).name}"
            sig = f"{cid}|{st}|{c.get('approved_at') or c.get('denied_at') or ''}"
            if sig in seen_ids:
                continue
            seen_ids.add(sig)
            words = toks(c.get("hook")) + toks(c.get("title"))
            for k in c.get("keywords") or []:
                words += toks(k)
            src = str(c.get("source_title") or c.get("source") or "").strip().lower()
            cch = _clip_channel(c)
            if st == "approved":
                n_app += 1
                bucket, sb = approved, app_src
                if float(c.get("duration") or 0) > 0:
                    app_dur.append(float(c["duration"]))
                if cch:
                    ch_app[cch] = ch_app.get(cch, 0) + 1
                for w in set(words):
                    app_c[w] = app_c.get(w, 0) + 1
            else:
                n_den += 1
                bucket, sb = denied, den_src
                if float(c.get("duration") or 0) > 0:
                    den_dur.append(float(c["duration"]))
                if cch:
                    ch_den[cch] = ch_den.get(cch, 0) + 1
                for w in set(words):
                    den_c[w] = den_c.get(w, 0) + 1
                for raw_w in toks(c.get("deny_reason")):
                    w = {"ideas": "idea", "babbling": "babble", "babbled": "babble", "babbles": "babble",
                         "rambling": "ramble", "rambles": "ramble", "rambled": "ramble",
                         "dragging": "dragged", "cuts": "cuts", "cutting": "cuts", "topics": "topic",
                         "short": "short"}.get(raw_w, raw_w)
                    if w in ("babble", "ramble", "dragged", "long", "slow", "boring", "repetitive", "filler",
                             "intro", "context", "understand", "confusing", "payoff", "reaction", "cut", "cuts",
                             "short", "idea", "topic"):
                        hints[w] = hints.get(w, 0) + 1
                # "Why denied?" answers train the picker: the words the user typed
                # (plus the words of the clip they rejected) become negative signal.
                reason_words = toks(c.get("deny_reason"))
                words += reason_words
                if reason_words:
                    ctx = toks(c.get("hook")) + toks(c.get("title"))
                    for k in c.get("keywords") or []:
                        ctx += toks(k)
                    words += ctx * (1 if len(reason_words) else 0)
            for w in words:
                bucket[w] = bucket.get(w, 0.0) + 1.0
            if src:
                sb[src] = sb.get(src, 0.0) + 1.0
    if n_app + n_den == 0:
        return None
    # Normalise so a few approvals don't drown the keyword signal.
    def norm(b: dict[str, float], n: int) -> dict[str, float]:
        return {k: min(v / max(n, 1), 1.5) for k, v in b.items()}

    return {"approved": norm(approved, n_app), "denied": norm(denied, n_den),
            "approved_src": norm(app_src, n_app), "denied_src": norm(den_src, n_den),
            "ch_app": ch_app, "ch_den": ch_den, "app_c": app_c, "den_c": den_c,
            "n_approved": n_app, "n_denied": n_den,
            "approved_durations": app_dur, "denied_durations": den_dur, "hints": hints}


def _clip_channel(c: dict) -> str:
    """Uploader channel of a clip's source (meta file first, then the record field)."""
    try:
        from compliance import source_meta
        meta = source_meta(c) or {}
        ch = str(meta.get("channel") or meta.get("uploader") or "").strip().lower()
        if ch:
            return ch
    except Exception:
        pass
    return str(c.get("channel") or "").strip().lower()


def learned_style(profile: dict | None) -> dict:
    """Turn the picked history + deny reasons into cut-style targets.

    Retuned against the picked history (n=229 decided clips):
      * duration: 0-33% approval below 18 s, ~48-57% at 21-30 s, ~12-14% past 30 s
        -> aim for the approved median but never below 18 s (22 s when history is thin);
      * "no payoff" (46 of 84 reasons) -> land the clip on a finished sentence;
      * "cuts off" (7) + "too short" (21) -> open a touch earlier and keep a pause after
        the last word;
      * "babbles at the end" (9) -> a hard tail: no trailing filler past the landing cue.
    """
    style = {"target_len": 18.0, "tail": 0.45, "start_lag": 0.0, "land_sentence": True,
             "hard_tail": False}
    if not profile:
        return style
    app_d = sorted(float(d) for d in (profile.get("approved_durations") or []) if d)
    if len(app_d) >= 3:
        med_app = app_d[len(app_d) // 2]
        style["target_len"] = max(18.0, min(27.0, med_app))
    hints = profile.get("hints") or {}
    n_tighten = sum(hints.get(w, 0) for w in ("babble", "ramble", "dragged", "long", "filler"))
    if n_tighten:
        # "babbles at the end": end at the landing cue, no trailing filler material.
        style["hard_tail"] = True
        style["tail"] = 0.25
    if hints.get("slow") or hints.get("intro"):
        style["start_lag"] = 1.5
    if hints.get("context") or hints.get("understand"):
        style["start_lag"] = -2.0
        style["target_len"] = min(27.0, style["target_len"] + 2.0)
    if hints.get("cuts"):
        # "cuts off": give the sentence its full landing and open a touch earlier.
        style["target_len"] = min(27.0, style["target_len"] + 3.0)
        style["start_lag"] = min(style["start_lag"], -1.0)
        style["tail"] = max(style["tail"], 0.55)
    n_short = hints.get("short", 0)
    if n_short:
        # "too short": the clip is under the 18 s approval floor -> widen.
        style["target_len"] = min(28.0, style["target_len"] + 3.0 * min(2, n_short))
        style["tail"] = max(style["tail"], 0.4)
    if hints.get("idea"):
        style["one_idea"] = True
        style["kw_gain"] = 1.0 + 0.2 * min(3, hints["idea"])
    return style


def _history_tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z']{3,}", str(text or "").lower()) if w not in _HIST_STOP]


def history_bias(profile: dict | None, text: str, source_title: str = "", channel: str = "") -> float:
    """Bias for a window: positive if it echoes approved clips, negative if denied ones.

    Uses the same Laplace-smoothed log-odds as the approval board's refined ranker
    (validated LOO AUC 0.66 vs 0.60 for the old per-approval counts): word terms
    +-0.45 per informative token, channel approval rate shrunk toward 40% with a
    1.5-approval prior, source title shrunk the same way.
    """
    import math
    if not profile or not text:
        return 0.0
    n_app = int(profile.get("n_approved") or 0)
    n_den = int(profile.get("n_denied") or 0)
    if n_app + n_den < 4:
        return 0.0
    app_c = profile.get("app_c") or {}
    den_c = profile.get("den_c") or {}
    toks = set(_history_tokens(text))
    score = 0.0
    for w in toks:
        a, d = app_c.get(w, 0), den_c.get(w, 0)
        if not a and not d:
            continue
        ra = (a + 0.5) / (n_app + 5.0)
        rd = (d + 0.5) / (n_den + 5.0)
        score += max(-1.5, min(1.5, math.log(ra / rd))) * 0.45
    ch = str(channel or "").strip().lower()
    if ch:
        ch_app = profile.get("ch_app") or {}
        ch_den = profile.get("ch_den") or {}
        a, d = ch_app.get(ch, 0), ch_den.get(ch, 0)
        if a or d:
            score += ((a + 1.5) / (a + d + 3.0) - 0.40) * 1.5
    if source_title:
        src = source_title.strip().lower()[:120]
        a = (profile.get("app_c") or {}).get("src:" + src, 0)
        d = (profile.get("den_c") or {}).get("src:" + src, 0)
        a_s = (profile.get("approved_src") or {}).get(src, 0.0)
        d_s = (profile.get("denied_src") or {}).get(src, 0.0)
        score += 1.5 * a_s - 1.2 * d_s
    return max(-1.5, min(2.5, score))


def keyword_hits(segments: list[dict] | None, start: float, end: float) -> tuple[float, list[str], str]:
    if not segments:
        return 0.0, [], ""
    in_range = [s for s in segments if float(s.get("end", 0)) > start and float(s.get("start", 0)) < end]
    text = " ".join(clean_caption(censor(str(s.get("text", "")))) for s in in_range)
    if not text.strip():
        return 0.0, [], ""
    low = text.lower()
    total = 0.0
    hits: list[tuple[int, str]] = []
    for kw, (pat, weight) in KEYWORDS.items():
        if kw in _CASUAL_KW:
            continue
        count = len(pat.findall(low))
        if count:
            total += weight * min(count, 2)
            hits.append((weight, kw))
    for m in _EXCLAIM_RE.finditer(text):
        word = m.group(1).lower()
        if word.startswith("wait") or text[m.end():m.end() + 1] in "?!":
            kw = _keyword_key(word)
            total += KEYWORDS[kw][1]
            hits.append((KEYWORDS[kw][1], kw))
    hits.sort(key=lambda x: -x[0])
    return total, [k for _, k in hits[:6]], text


# ---------------------------------------------------------------------------
# Highlight detection
# ---------------------------------------------------------------------------
def _weighted_center(levels: np.ndarray, a: int, b: int) -> float:
    """Center of the loud part of levels[a:b) relative to `a`, in hops (0.0 if flat)."""
    window = levels[a:b]
    if window.size == 0:
        return 0.0
    w = window ** 2
    total = float(w.sum())
    if total <= 1e-6:
        return 0.0
    pos = np.arange(window.size) + 0.5  # in hops
    return float((w * pos).sum() / total)


_TERM_RE = re.compile(r"[.!?…][\"')\]]*\s*$")


def _is_sentence_end(seg: dict, nxt: dict | None) -> bool:
    if _TERM_RE.search(str(seg.get("text", "")).strip()):
        return True
    if nxt is not None and float(nxt.get("start", 0)) - float(seg.get("end", 0)) >= 0.9:
        return True
    return False


def _seg_terminal(seg: dict) -> bool:
    return bool(_TERM_RE.search(str(seg.get("text", "")).strip()))


def snap_to_silence(t: float, levels, hop: float, search: float = 2.0, lo: float = 0.0, hi: float | None = None) -> float:
    """Move a cut point to the quietest spot nearby so speech isn't sliced mid-word.

    `levels` is the per-hop RMS envelope (0..1-ish). Prefers the closest silence,
    with a slight bias to cutting a touch late (letting the last word finish).
    """
    import numpy as _np
    if levels is None or len(levels) == 0 or hop <= 0:
        return t
    a = max(lo, t - search)
    b = min(hi if hi is not None else t + search, (len(levels) - 1) * hop)
    ia, ib = int(a / hop), int(b / hop)
    if ib <= ia:
        return t
    chunk = _np.asarray(levels[ia:ib + 1], dtype=float)
    quiet = float(_np.percentile(chunk, 18))
    thr = max(quiet * 1.6, 0.02)
    best = None
    for k, v in enumerate(chunk):
        if v > thr:
            continue
        tt = (ia + k) * hop
        # prefer late: a small penalty for cutting before the requested point
        dist = abs(tt - t) + (0.25 if tt < t else 0.0)
        if best is None or dist < best[0]:
            best = (dist, tt)
    return best[1] if best else t


def _idea_broken(prev: dict, cur: dict, gap: float = 0.7) -> bool:
    """True when a sentence/idea clearly ends between `prev` and `cur`.

    YouTube auto-captions roll: segments overlap, and a segment may end with a
    period while the next one starts before it ends. Overlap usually means the
    next cue repeats/extends the same line ("same breath") — but two different
    lines that overlap because of cross-talk do end an idea at the first
    terminal cue. So overlapping cues only count as one breath when they
    actually share most of their words (a rolled caption).
    """
    if float(cur.get("start", 0)) < float(prev.get("end", 0)) - 0.1:
        if not _seg_terminal(prev):
            return False
        a = {w.lower().strip(".,!?;:\"'") for w in str(prev.get("text", "")).split() if len(w) > 1}
        b = {w.lower().strip(".,!?;:\"'") for w in str(cur.get("text", "")).split() if len(w) > 1}
        a.discard(">>"); b.discard(">>")
        if not a or not b:
            return True
        shared = len(a & b) / max(1, min(len(a), len(b)))
        return shared < 0.5                    # different line -> new idea
    if _seg_terminal(prev):
        return True
    return float(cur.get("start", 0)) - float(prev.get("end", 0)) >= gap


_CONTEXT_START = re.compile(
    r"(?i)^(?:>>\s*)?(?:and|but|so|then|well|it|he|she|they|this|that|there|because|which|also|"
    r"or|to|of|with|for|in|on|at|as|that's|it's|he's|she's|they're|i mean|which is|like)\b")
# Explicit topic-turn openers: a new idea starts even when the caption rolls on.
_TURN_START = re.compile(
    r"(?i)^(?:>>\s*)?(?:another thing|what else|what about|on top of that|oh and|and another|"
    r"that reminds me|moving on|anyway|so anyway|next up|next thing|now what|what's next|"
    r"besides that|at the same time|meanwhile|later on|but anyway|regardless|either way|"
    r"but the point|here's the thing|in fact)\b")


# A caption that opens on a word that only makes sense with what was said before
# ("and", "because", "he", "that's", "in 1998"...) -> the clip starts mid-story.
_MID_STORY_START = re.compile(
    r"(?i)^(?:>>\s*)?(?:(?:and|but|so|then|because|which|also|plus|or|cause|'cause|that's|it's|he's|she's|they're|"
    r"there's|we're|i'm|i've|i'd|i'll|it|he|she|they|them|this|that|these|those|his|her|their|its|him|us|too|"
    r"either|neither|nor|yet|still|even|again|still|uh|um)\b|(?:the|a|an)\s+\w+\s+(?:was|were|is|are|had|has)\b)")
# A caption that opens a fresh thought: a question, an exclamation, "what", "wait", "look at", "oh my god", ...
_FRESH_START = re.compile(
    r"(?i)^(?:>>\s*)?(?:what|wait|who|why|how|where|when|oh|wow|look|listen|hey|yo|no|yes|yeah|okay|ok|so|well|"
    r"guys|chat|dude|bro|man|wait|stop|hold|check|imagine|here's|there's\s+(?:no|a|one)|this\s+is|that\s+is|"
    r"i\s+(?:can't|can|could|will|won't|don't|didn't|never|always|just|swear|think|know|love|hate|want|need)|"
    r"you\s+(?:can't|can|could|won't|don't|never|always|just|know|think|should|gotta|have)|"
    r"we\s+(?:can't|can|could|won't|don't|never|always|just|gotta|have)|"
    r"they\s+(?:can't|can|could|won't|don't|never|always|just))\b")


def _self_contained(seg: dict) -> bool:
    """True when a caption can open a clip: it starts a fresh thought, not mid-story."""
    t = clean_caption(censor(str(seg.get("text", "")))).strip()
    if not t:
        return False
    if _MID_STORY_START.match(t) and not _FRESH_START.match(t):
        return False
    # a lower-case opening word with no fresh-start marker is a mid-sentence fragment
    if t[:1].islower() and not _FRESH_START.match(t):
        return False
    return True


def _dedupe_rolling(segs: list[dict]) -> list[dict]:
    """Drop YouTube auto-caption roll duplicates (a cue whose leading words repeat the
    previous cue) so the sentence logic lands on real sentence ends, not roll steps."""
    out: list[dict] = []
    for seg in segs:
        if out:
            a = [w.lower() for w in re.sub(r"^>>\s*", "", str(out[-1].get("text", ""))).split()]
            b = [w.lower() for w in re.sub(r"^>>\s*", "", str(seg.get("text", ""))).split()]
            if a and b:
                # how much of the new cue is already the tail of the previous cue
                overlap = 0
                for k in range(1, min(len(a), len(b)) + 1):
                    if a[-k:] == b[:k]:
                        overlap = k
                # rolled caption: mostly repeats the previous line and adds nothing
                if overlap >= max(2, len(b) - 1) and float(seg.get("end", 0)) > float(out[-1].get("end", 0)):
                    continue
        out.append(seg)
    return out


def _sentence_end_at(win: list[dict], j: int) -> bool:
    """True when cue j finishes a sentence (terminal punctuation on the last word)."""
    t = str(win[j].get("text", "")).strip()
    if not t:
        return False
    if re.search(r"[.!?…][\"'”’)\]]*\s*$", t):
        return True
    return False


def _is_question(seg: dict) -> bool:
    t = str(seg.get("text", "")).strip()
    return t.endswith("?") or t.endswith('?"') or t.endswith("?\"")


def refine_clip_bounds(start: float, end: float, moment: float, segments: list[dict], min_clip_len: float, clip_len: float, style: dict | None = None) -> tuple[float, float]:
    """Trim [start, end) to ONE complete idea on clean speech boundaries.

    One clip = one idea until the user's own history says otherwise:
      * open on the beginning of the sentence the payoff sits in (and one sentence
        earlier only when it opens mid-story on a pronoun/connective and follows
        immediately);
      * close at the END of THAT sentence — the first real sentence break after the
        payoff — never mid-cue, never running on into the next idea;
      * the learned `target_len` (from approved durations and "too long /
        babbles" denials, bumped by "too short" denials) is the target budget;
        a sentence that has started still gets to finish, and if it runs on the
        clip closes at the last whole cue inside the budget.
    """
    segs = sorted(segments, key=lambda s: float(s.get("start", 0)))
    if not segs:
        return start, end
    style = style or {}
    tail_pad = float(style.get("tail", 0.45))
    try:
        target = float(style.get("target_len") or clip_len)
    except (TypeError, ValueError):
        target = clip_len
    budget = max(min_clip_len, min(clip_len, target))
    max_len = budget * 1.15 + max(3.0, 0.35 * budget)
    # Look past the detector's window: the sentence may start before `start` or
    # finish after `end`.
    pad_win = max(8.0, budget * 0.7)
    win = [s for s in segs if float(s["end"]) > start - pad_win and float(s["start"]) < end + pad_win]
    if not win:
        win = [s for s in segs if float(s["end"]) > start - 0.5 and float(s["start"]) < end + 4.0]
    if not win:
        return start, end
    win = _dedupe_rolling(win)
    idx_m = next((i for i, s in enumerate(win) if float(s["end"]) > moment), None)
    if idx_m is None:
        idx_m = len(win) - 1

    # --- start: walk back to the beginning of the sentence the payoff sits in.
    earliest = max(0.0, moment - min(budget * 0.75, 14.0))
    i = idx_m
    while i > 0:
        prev, cur = win[i - 1], win[i]
        if _idea_broken(prev, cur):
            break
        if float(prev["start"]) < earliest:
            break
        i -= 1
    new_start = max(0.0, float(win[i]["start"]) - 0.25) if float(win[i]["start"]) >= earliest - 1.0 else start
    # rolling captions overlap backwards too: don't open under a cue still on screen
    while i > 0 and float(win[i - 1]["end"]) > new_start and float(win[i - 1]["start"]) >= earliest - 2.0:
        i -= 1
        new_start = max(0.0, float(win[i]["start"]) - 0.2)
    # Self-contained opening: a clip that opens on "and then he..." / "because it..."
    # is a mid-story fragment (the #1 thing the user denies: "no payoff", "no ideas").
    # Walk back to the nearest caption that starts a fresh thought -- the previous
    # question (setup), a sentence opener, or the first cue after a real pause --
    # as long as it still fits the budget.
    while i > 0 and not _self_contained(win[i]):
        prev = win[i - 1]
        gap = float(win[i]["start"]) - float(prev["end"])
        if gap >= 1.6:                       # a long pause: this is where the thought begins
            break
        if moment - float(prev["start"]) > max_len * 0.92:
            break
        if float(prev["start"]) < earliest - 2.0:
            break
        if not _self_contained(prev) and gap >= 0.9:
            break                            # nothing better than a pause before us
        i -= 1
        # rolling captions overlap backwards too: don't open under a cue still on screen
        while i > 0 and float(win[i - 1]["end"]) > float(win[i]["start"]) - 0.2 and float(win[i - 1]["start"]) >= earliest - 2.0:
            i -= 1
    new_start = max(0.0, float(win[i]["start"]) - 0.25) if float(win[i]["start"]) >= earliest - 1.0 else start
    # Context lead-in: if that sentence opens mid-story on a pronoun / connective
    # ("And ...", "He ...", "So ..."), include the sentence right before it when
    # there is no pause and the whole thing still fits the budget.
    t0 = clean_caption(censor(str(win[i].get("text", "")))).strip()
    if i > 0 and _CONTEXT_START.search(t0):
        prev = win[i - 1]
        gap = float(win[i]["start"]) - float(prev["end"])
        if -0.5 <= gap < 0.8 and moment - float(prev["start"]) <= max_len * 0.75:
            new_start = max(0.0, float(prev["start"]) - 0.25)
            i -= 1
            while i > 0 and float(win[i - 1]["end"]) > new_start and float(win[i - 1]["start"]) >= earliest - 4.0:
                i -= 1
                new_start = max(0.0, float(win[i]["start"]) - 0.2)

    # --- end: the end of the sentence that carries the payoff. Stop at the first
    # real idea break (terminal cue not rolled into the next, a pause, a topic
    # shift) or the budget ceiling.
    hard_max = new_start + max_len
    j = idx_m
    while j + 1 < len(win):
        cur, nxt = win[j], win[j + 1]
        if float(nxt["end"]) > hard_max:
            break
        gap = float(nxt["start"]) - float(cur["end"])
        if gap >= 1.1:
            break
        if _idea_broken(cur, nxt):
            break                                # one idea = this sentence, stop
        if _TURN_START.search(clean_caption(str(nxt.get("text", "")))):
            break                                # topic shift starts a new idea
        j += 1
    # Short clips are the "too short" denial (12-18 s approves only ~30% vs ~50% at
    # 21-27 s): absorb the following sentence(s) until the minimum length, allowing a
    # modest overrun of the budget ceiling (but never the hard ceiling).
    extra = 0
    soft_ceiling = new_start + max(max_len + 4.0, budget * 1.6)
    while float(win[j]["end"]) < new_start + min_clip_len and j + 1 < len(win) \
            and float(win[j + 1]["end"]) <= soft_ceiling and extra < 3:
        j += 1
        extra += 1
    # Sentence-end landing: if the last sentence is still open (no . ! ? yet) and the
    # next cue continues it, extend to the cue that closes the sentence, so the clip
    # ends on a finished thought instead of a dangling clause ("...and admin").
    open_guard = 0
    while j + 1 < len(win) and not _sentence_end_at(win, j) and open_guard < 4:
        nxt = win[j + 1]
        gap = float(nxt["start"]) - float(win[j]["end"])
        if gap >= 1.3:
            break
        if _TURN_START.search(clean_caption(str(nxt.get("text", "")))):
            break
        ceiling = new_start + max(max_len + 4.0, budget * 1.6)
        if float(nxt["end"]) > ceiling:
            break
        j += 1
        open_guard += 1
    # rolling captions: a later cue may still be speaking over this end time, so
    # absorb every cue that STARTS before the end + a couple of seconds. This keeps
    # the ending on a complete caption line instead of slicing one in half.
    k = j
    limit = float(win[j]["end"]) + 2.2
    while k + 1 < len(win) and float(win[k + 1]["start"]) <= limit and float(win[k + 1]["end"]) <= hard_max + 1.0:
        k += 1
    seg_end = max(float(win[j]["end"]), float(win[k]["end"]))
    nxt_start = float(win[k + 1]["start"]) if k + 1 < len(win) else seg_end + 10.0
    pad = max(0.0, min(tail_pad, nxt_start - seg_end - 0.06))
    new_end = seg_end + pad
    # Payoff rule: the clip must LAND on a finished thought. If the sentence that
    # carries the payoff runs past the budget, let it finish (up to a hard ceiling)
    # instead of slicing it mid-sentence -- a cut sentence is the "cuts off / babbles
    # at the end" denial. Only if it runs really long do we fall back to a whole cue.
    hard_ceiling = new_start + max(max_len + 4.0, budget * 1.6)
    if new_end > new_start + max_len + 1.5:
        m = j
        while m + 1 < len(win) and float(win[m + 1]["end"]) <= hard_ceiling and not _idea_broken(win[m], win[m + 1]) \
                and not _TURN_START.search(clean_caption(str(win[m + 1].get("text", "")))):
            m += 1
        if m > j and float(win[m]["end"]) <= hard_ceiling:
            j = m
            seg_end = float(win[j]["end"])
            nxt_start = float(win[j + 1]["start"]) if j + 1 < len(win) else seg_end + 10.0
            pad = max(0.0, min(tail_pad, nxt_start - seg_end - 0.06))
            new_end = seg_end + pad
        else:
            m = j
            while m > idx_m and float(win[m]["end"]) > new_start + max_len:
                m -= 1
            seg_end = float(win[m]["end"])
            nxt_start = float(win[m + 1]["start"]) if m + 1 < len(win) else seg_end + 10.0
            pad = max(0.0, min(tail_pad, nxt_start - seg_end - 0.06))
            new_end = seg_end + pad
    # Question -> answer pairing: if the clip opens on a question and the answer
    # lands right after the budget, include it so the idea is complete.
    if i < len(win) and _is_question(win[i]) and j + 1 < len(win):
        ans = win[j + 1]
        if float(ans["start"]) - float(win[j]["end"]) < 1.2 and float(ans["end"]) <= hard_ceiling:
            j += 1
            seg_end = float(win[j]["end"])
            nxt_start = float(win[j + 1]["start"]) if j + 1 < len(win) else seg_end + 10.0
            pad = max(0.0, min(tail_pad, nxt_start - seg_end - 0.06))
            new_end = seg_end + pad
    if new_end <= new_start + 0.5:
        return start, end
    return new_start, new_end


def detect_clips(
    duration: float,
    levels: np.ndarray,
    hop: float,
    segments: list[dict] | None,
    clip_len: float,
    min_clip_len: float,
    max_clips: int,
    min_gap: float,
    history: dict | None = None,
    source_title: str = "",
    channel: str = "",
) -> list[dict]:
    """Pick up to `max_clips` moments, each centered on its loud/spoken peak."""
    if duration <= 0.5:
        return []
    clip_len = min(clip_len, duration)
    min_clip_len = min(min_clip_len, clip_len)
    n = levels.size

    KW_FULL = 15.0      # keyword weight that saturates the keyword score
    KW_MIN = 5.0        # less keyword weight than this is "chatter", not a moment
    TEXT_BONUS = 0.65   # a window whose payoff is spoken beats one that is just loud
    ENERGY_ONLY_MIN = 0.55  # min energy for a window with no keywords to count as a moment
    # "no ideas" denials say loud-but-empty windows aren't what the user wants:
    # weight spoken-story windows more heavily as that reason accumulates.
    _hints = (history or {}).get("hints") or {}
    KW_GAIN = 1.0 + 0.2 * min(3, int(_hints.get("idea", 0) or 0))

    def window_score(t: float) -> tuple[float, float, float, list[str], float]:
        if t < 0 or t + clip_len > duration + 1e-6:
            return 0.0, 0.0, 0.0, [], 0.0
        if n:
            a = int(t / hop)
            b = max(a + 1, int(min(n, round((t + clip_len) / hop))))
            window = levels[a:b]
            if window.size:
                energy = float(0.45 * np.mean(window) + 0.35 * np.max(window) + 0.20 * np.percentile(window, 75))
            else:
                energy = 0.0
        else:
            energy = 0.0
        kw_total, hits, text = keyword_hits(segments, t, t + clip_len)
        kw_score = min(kw_total / KW_FULL, 1.0)
        bonus = TEXT_BONUS * kw_score * KW_GAIN if kw_total >= KW_MIN else 0.0
        bias = history_bias(history, text, source_title, channel) if kw_total > 0 else 0.0
        return energy + bonus + max(-0.5, bias), energy, kw_score, hits, bias

    def energy_in(t: float, t2: float) -> float:
        if not n or t2 <= t:
            return 0.0
        a = max(0, int(t / hop))
        b = min(n, max(a + 1, int(round(t2 / hop))))
        window = levels[a:b]
        return float(0.45 * window.mean() + 0.35 * window.max() + 0.20 * np.percentile(window, 75)) if window.size else 0.0

    # Step 1: candidate windows on a 0.5 s grid.
    candidates: list[dict] = []
    t = 0.0
    while t + clip_len <= duration + 0.25:
        score, energy, kw_score, hits, bias = window_score(t)
        candidates.append({"start": t, "score": score, "energy": energy, "kw_score": kw_score,
                           "keywords": hits, "history_bias": bias})
        t += 0.5
    starts = np.array([c["start"] for c in candidates]) if candidates else np.array([0.0])
    taken = np.zeros(len(candidates), dtype=bool)

    # Step 2: center each selected window on its "moment" — the keywords if the
    # payoff is spoken, else the loudest stretch — and put the moment ~38% in
    # (context before, payoff after).
    chosen: list[dict] = []
    lead_ratio = 0.38
    for idx in sorted(range(len(candidates)), key=lambda i: candidates[i]["score"], reverse=True):
        if taken[idx]:
            continue
        c = candidates[idx]
        s0, e0 = c["start"], min(duration, c["start"] + clip_len)
        moment: float | None = None
        if segments:
            spans = [
                (float(s["start"]), float(s["end"]), text_weight(clean_caption(censor(str(s.get("text", ""))))))
                for s in segments
                if float(s["end"]) > s0 and float(s["start"]) < e0
            ]
            spans = [x for x in spans if x[2] >= 3]
            if sum(x[2] for x in spans) >= KW_MIN:
                moment = sum((x[0] + x[1]) / 2 * x[2] for x in spans) / sum(x[2] for x in spans)
        if moment is None and n:
            a = max(0, min(n - 1, int(s0 / hop)))
            b = min(n, max(a + 1, int(round(e0 / hop))))
            if levels[a:b].max() > 0.05:
                spread = s0 + _weighted_center(levels, a, b) * hop  # energy centroid
                peak = s0 + float(np.argmax(levels[a:b])) * hop + 0.5 * hop  # loudest frame
                moment = 0.5 * spread + 0.5 * peak
        if moment is None:
            continue
        start = max(0.0, moment - lead_ratio * clip_len)
        end = min(duration, start + clip_len)
        if end - start < clip_len:  # hit the end of the video: slide back
            start = max(0.0, end - clip_len)
        if end - start < min_clip_len:  # video shorter than the minimum clip
            start, end = 0.0, duration
        if segments:
            # One idea per short: open on the sentence leading into the payoff and
            # close when that sentence lands instead of running the full window.
            start, end = refine_clip_bounds(start, end, moment, segments, min_clip_len, clip_len,
                                           style=learned_style(history))
        if segments:
            # Stop shortly after the last spoken line before dead air.
            spoken = [s for s in segments if start <= float(s["start"]) < end]
            tail = end
            for i, s in enumerate(spoken):
                nxt = float(spoken[i + 1]["start"]) if i + 1 < len(spoken) else end
                if nxt - float(s["end"]) > 2.2:
                    tail = float(s["end"]) + 1.2
                    break
            if tail < end and tail >= start + min_clip_len:
                end = tail
        if len(levels):
            # Speech-aware final cut: land the end in a pause instead of mid-word.
            end = snap_to_silence(end, levels, hop, search=1.6, lo=start + min_clip_len)
            start = snap_to_silence(start, levels, hop, search=0.7, lo=0.0, hi=max(0.0, end - min_clip_len))
        start = max(0.0, math_floor_half(start))
        end = min(duration, round(end, 2))
        if end - start < min_clip_len:
            continue
        if any(not (end + min_gap <= ch["start"] or start >= ch["end"] + min_gap) for ch in chosen):
            continue
        # Quality of the final placement: keywords after the opening context, plus energy.
        kw_total, hits, window_text = keyword_hits(segments, start + 0.5, end)
        kw_score = min(kw_total / KW_FULL, 1.0)
        energy = energy_in(start, end)
        bias = history_bias(history, window_text, source_title, channel) if kw_total > 0 else 0.0
        if segments:
            # In a transcript we trust: a window needs a spoken payoff (keywords);
            # loud-but-empty windows are filler when we have the words.
            if kw_total < KW_MIN:
                continue
            score = energy + TEXT_BONUS * kw_score * KW_GAIN + bias
        else:
            score = energy
        overlapping = (starts < end + min_gap) & (starts + clip_len > start - min_gap)
        taken |= overlapping
        chosen.append(
            {
                "start": start,
                "end": end,
                "duration": round(end - start, 2),
                "score": round(score, 4),
                "energy": round(energy, 4),
                "keyword_score": round(kw_total, 2),
                "keywords": hits,
                "history_bias": round(bias, 3),
                "peak": round(min(max(moment, start), end), 2),
            }
        )
        if len(chosen) >= max_clips:
            break
    if not chosen and candidates:
        # Fallback: the single highest-scoring window even if tiny/at the edge.
        c = max(candidates, key=lambda x: x["score"])
        start = max(0.0, min(c["start"], duration - min_clip_len))
        end = min(duration, start + clip_len)
        chosen.append(
            {
                "start": round(start, 2),
                "end": round(end, 2),
                "duration": round(end - start, 2),
                "score": round(c["score"], 4),
                "energy": round(c["energy"], 4),
                "keyword_score": round(c["kw_score"] * 18.0, 2),
                "keywords": c["keywords"],
                "history_bias": round(c.get("history_bias", 0.0), 3),
                "peak": round((start + end) / 2, 2),
            }
        )
    chosen.sort(key=lambda c: c["start"])
    return chosen


def math_floor_half(x: float) -> float:
    return float(int(x * 2) / 2.0)


# ---------------------------------------------------------------------------
# Caption text helpers
# ---------------------------------------------------------------------------
def clean_caption(text: str) -> str:
    # Zero-width / invisible characters (YouTube auto captions sprinkle U+200B
    # between characters) show up as gaps in Impact text — drop them first.
    text = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff\u200e\u200f\u202a-\u202e\u00ad]", "", str(text))
    text = re.sub(r"\[[^\]]*\]", " ", text)  # [Music], [Laughter]
    text = re.sub(r"\((?:music|laughter|applause|cheering|sighs?|laughs?)[^)]*\)", " ", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip()
    return text


# Mild profanity -> clean on-screen text (keeps caption burn-in brand-safe; -keep-profanity disables).
_PROFANITY = [
    (r"(?i)\bfuck(?:ing|ed|s|er|ers)?\b|\bfu(?:ck)?\u2014|\bf+u+c+k+", "freaking"),
    (r"(?i)\bshit\b|\bsh\W+t\b", "crap"),
    (r"(?i)\bgod+?d?amn(?:ed)?\b|\bgoddamn\b", "gosh darn"),
    (r"(?i)\basshole\b", "jerk"),
    (r"(?i)\bbitch(?:es)?\b", "punk"),
    (r"(?i)\bdamn\b", "dang"),
]
# A caption with only these left after cleaning is not worth showing.
FILLER_CAPTIONS = {"o", "oh", "uh", "um", "huh", "hm", "mm", "ah", "eh", "no", "yes", "yeah", "okay", "ok", "wait"}


def censor(text: str) -> str:
    for pat, repl in _PROFANITY:
        text = re.sub(pat, repl, text)
    return re.sub(r"\s+", " ", text).strip()


def chunk_caption(text: str, max_words: int = 4, max_chars: int = 24) -> list[str]:
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    words = text.split(" ")
    if len(words) == 1 and len(words[0]) > max_chars + 6:
        # A long unbroken caption: split in halves on a sensible boundary.
        mid = len(words[0]) // 2
        return [words[0][:mid], words[0][mid:]]
    chunks: list[str] = []
    cur: list[str] = []
    for word in words:
        trial = " ".join(cur + [word])
        if cur and (len(cur) >= max_words or len(trial) > max_chars):
            chunks.append(" ".join(cur))
            cur = [word]
        else:
            cur.append(word)
    if cur:
        chunks.append(" ".join(cur))
    if len(chunks) > 1:
        chunks = _rebalance_chunks(chunks, chunks[0].split(" ") + sum((c.split(" ") for c in chunks[1:]), []), max_words)
    return chunks


def _rebalance_chunks(chunks: list[str], words: list[str], max_words: int) -> list[str]:
    """Even out chunk widths so lines like 'ITS OWN MECHANICS!' + 'OOF!' don't happen."""
    k = len(chunks)
    n = len(words)
    if k <= 1 or n <= 1:
        return chunks
    # DP over cut points (at word boundaries): k chunks, minimise sum of squared
    # deviations from the average width, keeping each chunk under the char limit.
    limit = max_chars_for(max_words)
    avg = sum(len(w) for w in words) / k
    best: dict[tuple[int, int], tuple[float, list[str]]] = {(0, 0): (0.0, [])}
    for i in range(1, n + 1):
        for j in range(1, k + 1):
            cand = None
            for p in range(j - 1, i):
                if (p, j - 1) not in best:
                    continue
                c = " ".join(words[p:i])
                if len(c) > limit:
                    continue
                prev_cost, prev_chunks = best[(p, j - 1)]
                cost = prev_cost + (len(c) - avg) ** 2
                if cand is None or cost < cand[0]:
                    cand = (cost, prev_chunks + [c])
            if cand is not None:
                best[(i, j)] = cand
    return best[(n, k)][1] if (n, k) in best else chunks


def max_chars_for(max_words: int) -> int:
    return 28 if max_words >= 6 else 24


_CAP_FILLERS = {"uh", "uhh", "uhhh", "um", "umm", "ummm", "hm", "hmm", "hmmm", "mm", "mmm",
                "mhm", "er", "erm", "ah", "eh", "ahh", "ehh", "mmh", "ugh"}
_CAP_END = re.compile(r"[.!?…][\"'”»)\]]*$")
_CAP_KEEP_REPEAT = {"no", "yeah", "oh", "whoa", "wait", "go", "come", "why", "yo", "hey", "what"}
_CAP_MAX_WORDS = 5
_CAP_MAX_CHARS = 26


def _cap_key(tok: str) -> str:
    return re.sub(r"[^a-z0-9']", "", tok.lower())


def _caption_words(segments: list[dict] | None, clip_start: float, clip_end: float,
                   keep_profanity: bool = False) -> list[dict]:
    """Word-level caption timeline for the clip, de-rolled and de-fillered.

    Auto-captions roll (a cue repeats the tail of the previous one) and arrive as
    long run-on lines, so words inherit proportional times inside their cue and
    repeated lead-ins are dropped. Cross-talk cues overlap in time, so the final
    timeline is forced monotonic: every word starts after the previous one ended.
    Returns [{tok, key, start, end, seg, end_sentence}] in source time.
    """
    out: list[dict] = []
    if not segments:
        return out
    # 1) lay out cues on one non-overlapping timeline: cross-talk / lingering cues
    #    that start before the previous one finished are dropped if fully covered,
    #    or trimmed to their new tail.
    kept: list[tuple[int, float, float, str]] = []
    # Rolling auto-captions overlap: cue N+1 repeats part of cue N (often the whole
    # phrase with new words appended, or a second speaker's line on top).  Walk cues
    # in time order and keep only the words not already emitted; a cue that adds
    # nothing new is dropped.
    seen_tail: list[str] = []   # keys of the words already emitted (recent tail)
    for seg in sorted(segments, key=lambda s: float(s.get("start", 0))):
        st, en = float(seg.get("start", 0)), float(seg.get("end", 0))
        if en <= clip_start or st >= clip_end or en - st <= 0.02:
            continue
        text = clean_caption(str(seg.get("text", "")))
        text = re.sub(r"\[\s*_+\s*\]|\[[^\]]*\]", " ", text)
        text = re.sub(r"(?:^|\s)[>»]+(?=\s|$)", " ", text)
        if not keep_profanity:
            text = censor(text)
        toks = [t for t in text.split() if _cap_key(t)]
        keys = [_cap_key(t) for t in toks]
        if not toks:
            continue
        # how many leading words of this cue were already emitted. Rolling captions
        # restate the phrase mid-stream (cue A "i think we got it", cue B "i think we
        # got a chat", cue C "i think we got it holy"), so match the longest prefix of
        # this cue against any recent window of the emitted words, not only its tail.
        lead = 0
        if seen_tail:
            for j in range(min(len(keys), len(seen_tail)), 0, -1):
                pre = keys[:j]
                m = len(seen_tail)
                if any(seen_tail[k:k + j] == pre for k in range(max(0, m - 12), m - j + 1)):
                    lead = j
                    break
        if lead >= len(toks):
            continue  # nothing new: a pure repeat of the previous cue
        new_toks, new_keys = toks[lead:], keys[lead:]
        # drop a cue that is only filler words ("oh", "uh", ...)
        if all(k in _CAP_FILLERS for k in new_keys):
            continue
        kept.append((len(kept), st, en, " ".join(new_toks)))
        seen_tail = (seen_tail + new_keys)[-24:]
    # 2) word-level times (proportional), de-rolled against what's already shown
    for seg_id, st, en, text in kept:
        toks = text.split()
        keys = [_cap_key(t) for t in toks]
        weights = [max(2.0, len(t)) for t in toks]
        total = sum(weights) or 1.0
        t = st
        cue_dur = max(en - st, 0.05)
        # a re-stated cue (rolling overlap) is drawn out over the whole previous cue's
        # span; the new tail should start when it is actually spoken: interpolate its
        # start from the fraction of words that were already shown.
        if lead > 0 and len(toks) + lead > 0:
            t = st + cue_dur * (lead / float(lead + len(toks)))
            cue_dur = max(0.05, en - t)
        for tok, key, wt in zip(toks, keys, weights):
            d = cue_dur * wt / total
            ws, we = t, t + d
            t = we
            if not key or key in _CAP_FILLERS:
                continue
            # drop stutter repeats ("I I", "we'll we'll") but keep emphatic ones
            if out and key == out[-1]["key"] and key not in _CAP_KEEP_REPEAT:
                continue
            mid = (ws + we) / 2.0
            if mid < clip_start or mid >= clip_end:
                continue
            ws2, we2 = max(ws, clip_start), min(we, clip_end)
            if we2 - ws2 <= 0.02:
                continue
            out.append({"tok": tok, "key": key, "start": ws2, "end": we2, "seg": seg_id,
                        "end_sentence": bool(_CAP_END.search(tok))})
    return out


def _cap_split(words: list[str], max_chars: int = 17) -> int:
    """Balanced 2-line split index for a caption page (len(words) = one line)."""
    if len(words) < 2 or len(" ".join(words)) <= max_chars:
        return len(words)
    best_i, best_diff = len(words), 10 ** 9
    for i in range(1, len(words)):
        a = len(" ".join(words[:i]))
        b = len(" ".join(words[i:]))
        if a <= max_chars and b <= max_chars:
            d = abs(a - b)
            if d < best_diff:
                best_diff, best_i = d, i
    return best_i


_CAP_BREAK_BEFORE = {
    "to", "and", "or", "but", "so", "because", "that", "when", "if", "then", "while",
    "with", "for", "of", "in", "on", "at", "from", "by", "about", "into", "like",
    "the", "a", "an", "is", "are", "was", "were", "i", "we", "you", "he", "she",
    "they", "it", "this", "that", "my", "your", "his", "her", "our", "there",
}


def _cap_phrase_break(prev: str, nxt: str) -> bool:
    """True when a caption page can break cleanly between two words."""
    if re.search(r"[,;:!?…]$", prev):
        return True
    return _cap_key(nxt) in _CAP_BREAK_BEFORE


def caption_cues(segments: list[dict] | None, clip_start: float, clip_end: float, keep_profanity: bool = False) -> list[dict]:
    """Readable caption pages in clip-relative seconds: [{'start','end','text','plain','words'}].

    The source is YouTube auto-captions: overlapping, re-stated, long run-on lines.
    First `_caption_words` de-rolls and de-fillers them into one word timeline.
    Pages are then built from those de-rolled phrases (a segment = one phrase),
    split only when a phrase is too long, so captions stay short and are never
    cut mid-phrase. Per-word timings drive the karaoke highlight.
    """
    words = _caption_words(segments, clip_start, clip_end, keep_profanity)
    if not words:
        return []
    # group into phrases: one de-rolled source segment is one phrase
    groups: list[list[dict]] = []
    for w in words:
        if groups and w.get("seg") == groups[-1][-1].get("seg"):
            groups[-1].append(w)
        else:
            groups.append([w])
    # split over-long phrases at a natural break, balanced
    pages: list[list[dict]] = []
    for g in groups:
        while len(g) > _CAP_MAX_WORDS or len(" ".join(x["tok"] for x in g)) > _CAP_MAX_CHARS:
            total = len(" ".join(x["tok"] for x in g))
            n_parts = 2 if (len(g) <= _CAP_MAX_WORDS * 2 and total <= _CAP_MAX_CHARS * 2) else 3
            want = (len(g) + n_parts - 1) // n_parts
            cut = None
            for i in range(len(g) - 2, 0, -1):
                left_len = len(" ".join(x["tok"] for x in g[:i]))
                right_len = len(" ".join(x["tok"] for x in g[i:]))
                if left_len <= _CAP_MAX_CHARS and right_len <= _CAP_MAX_CHARS and \
                        abs(i - want) <= 2 and _cap_phrase_break(g[i - 1]["tok"], g[i]["tok"]):
                    cut = i
                    break
            if cut is None:
                for i in range(len(g) - 1, 0, -1):
                    if len(" ".join(x["tok"] for x in g[i:])) <= _CAP_MAX_CHARS:
                        cut = i
                        break
            if not cut:
                cut = min(len(g) - 1, want)
            pages.append(g[:cut])
            g = g[cut:]
        if g:
            pages.append(g)
    # merge tiny lone-word pages into a neighbour when the result still fits
    merged: list[list[dict]] = []
    for pg in pages:
        if merged and len(pg) == 1 and len(merged[-1]) + 1 <= _CAP_MAX_WORDS and \
                len(" ".join(x["tok"] for x in merged[-1] + pg)) <= _CAP_MAX_CHARS and \
                pg[0]["start"] - merged[-1][-1]["end"] < 0.8:
            merged[-1].extend(pg)
        elif merged and len(merged[-1]) == 1 and len(pg) + 1 <= _CAP_MAX_WORDS and \
                len(" ".join(x["tok"] for x in merged[-1] + pg)) <= _CAP_MAX_CHARS and \
                pg[0]["start"] - merged[-1][-1]["end"] < 0.8:
            merged[-1].extend(pg)
        else:
            merged.append(pg)
    pages = merged
    cues: list[dict] = []
    for idx, p in enumerate(pages):
        ps, pe = p[0]["start"], p[-1]["end"]
        hold = 0.28 if p[-1]["end_sentence"] else 0.14
        nxt_gap = (pages[idx + 1][0]["start"] - pe) if idx + 1 < len(pages) else 99.0
        if nxt_gap > 1.0:
            hold = 0.12
        dur = min(max(pe - ps + hold, 0.85), max(pe - ps + 0.2, 0.85))
        end = ps + dur
        if idx + 1 < len(pages):
            nxt_start = pages[idx + 1][0]["start"]
            if end > nxt_start - 0.02:
                end = max(ps + 0.45, nxt_start - 0.02)
        if cues and ps < cues[-1]["end"]:
            ps = cues[-1]["end"]
            if end <= ps:
                continue
        cue_words = [{"tok": w["tok"], "t": round(w["start"] - clip_start, 3),
                      "e": round(w["end"] - clip_start, 3)} for w in p]
        split = _cap_split([w["tok"] for w in p])
        cue = {"start": round(ps - clip_start, 3), "end": round(min(end, clip_end) - clip_start, 3),
               "words": cue_words, "split": split}
        lines_up, lines_plain = [], []
        for i, chunk in enumerate((p[:split], p[split:])):
            if not chunk:
                continue
            t = " ".join(w["tok"] for w in chunk)
            p_txt = t[:1].upper() + t[1:] if i == 0 else t
            lines_plain.append(p_txt)
            lines_up.append(t.upper())
        cue["text"] = re.sub(r"\.$", "", "\\N".join(lines_up))
        cue["plain"] = re.sub(r"\.$", "", "\n".join(lines_plain))
        cues.append(cue)
    return [c for c in cues if c["end"] - c["start"] >= 0.15]


def ass_time(seconds: float, sep: str = ".") -> str:
    seconds = max(0.0, float(seconds))
    total_cs = int(round(seconds * 100))
    cs = total_cs % 100
    total_s = total_cs // 100
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h}:{m:02d}:{s:02d}{sep}{cs:02d}"


def esc_ass(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def _esc_plain(text: str) -> str:
    """Escape caption words that sit next to raw ASS override tags (no brace doubling)."""
    return text.replace("{", "(").replace("}", ")").replace("\n", " ")


def srt_time(seconds: float) -> str:
    return ass_time(seconds, sep=",")


def write_clip_srt(segments: list[dict] | None, clip_start: float, clip_end: float, srt_path: Path, keep_profanity: bool = False) -> bool:
    cues = caption_cues(segments, clip_start, clip_end, keep_profanity)
    if not cues:
        return False
    lines = []
    for i, c in enumerate(cues, 1):
        text = c.get("plain") or c["text"]
        lines.append(f"{i}\n{srt_time(c['start'])} --> {srt_time(c['end'])}\n{text}\n")
    srt_path.write_text("\n".join(lines), encoding="utf-8")
    return True


def write_ass(
    cues: list[dict],
    clip_duration: float,
    ass_path: Path,
    hook_lines: list[str] | None = None,
    outro: str | None = None,
    hook_duration: float = 2.4,
    font: str = "Arial Black",
) -> bool:
    """Karaoke caption pages + hook burst + outro card (PlayRes 1080x1920)."""
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{font},84,&H0000D7FF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,0.5,0,1,7,2,2,44,44,400,1
Style: CapHi,{font},84,&H0000D7FF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,0.5,0,1,7,2,2,44,44,400,1
Style: Hook,{font},88,&H0000E5FF,&H0000E5FF,&H00000000,&HB0000000,-1,0,0,0,100,100,0,0,1,8,3,8,44,44,560,1
Style: Outro,{font},96,&H0014E0FF,&H0014E0FF,&H00000000,&H00000000,-1,0,0,0,100,100,0,0,1,8,5,5,44,44,0,1
Style: OutroHi,{font},46,&H00FFFFFF,&H00FFFFFF,&H00000000,&HB0000000,-1,0,0,0,100,100,2,0,1,4,2,5,44,44,0,1
Style: Bar,{font},40,&H00C05FFF,&H00C05FFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,5,44,44,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines = [header]
    count = 0

    # Karaoke captions: one readable phrase page at a time, white text with the
    # spoken words turning brand yellow using the word timings from caption_cues.
    for cue in cues:
        text = cue["text"]
        if not text.strip():
            continue
        cwords = cue.get("words") or []
        dur_cs = max(1, int(round((cue["end"] - cue["start"]) * 100)))
        if cwords:
            split = int(cue.get("split") or len(cwords))
            durs = [max(1.0, (w["e"] - w["t"]) * 100.0) for w in cwords]
            scale = dur_cs / sum(durs) if sum(durs) > dur_cs else 1.0
            durs = [d * scale for d in durs]
            ks = [max(1, int(round(d))) for d in durs]
            # leave the remainder as hold time on the last word
            used = sum(ks[:-1])
            ks[-1] = max(1, dur_cs - used) if len(ks) > 1 else max(1, dur_cs)
            chunks: list[str] = []
            cur_line: list[str] = []
            for idx, (w, k) in enumerate(zip(cwords, ks)):
                if idx == split and cur_line:
                    chunks.append(" ".join(cur_line))
                    cur_line = []
                cur_line.append(f"{{\\k{k}}}{_esc_plain(w['tok'].upper())}")
            if cur_line:
                chunks.append(" ".join(cur_line))
            body = "\\N".join(chunks)
        else:
            words = [w for w in text.split(" ") if w]
            total = max(1, sum(len(w) for w in words))
            ks = [max(1, int(round(dur_cs * len(w) / total))) for w in words]
            ks[-1] = max(1, dur_cs - sum(ks[:-1]))
            body = " ".join(f"{{\\k{k}}}{_esc_plain(w)}" for w, k in zip(words, ks))
        pop = "{\\fscx108\\fscy108\\t(0,110,\\fscx100\\fscy100)\\fad(35,0)}"
        lines.append(
            f"Dialogue: 0,{ass_time(cue['start'])},{ass_time(cue['end'])},Cap,,0,0,0,,{pop}{body}"
        )
        count += 1

    # Hook burst: big, animated, top of frame.
    if hook_lines:
        hook_end = min(hook_duration, max(0.8, clip_duration - (3.0 if outro else 0.6)))
        body = "\\N".join(esc_ass(line) for line in hook_lines)
        anim = (
            "{\\fad(90,220)\\fscx55\\fscy55\\t(0,160,\\fscx108\\fscy108)\\t(160,260,\\fscx100\\fscy100)}"
        )
        lines.append(f"Dialogue: 1,{ass_time(0)},{ass_time(hook_end)},Hook,,0,0,0,,{anim}{body}")
        count += 1

    # Outro card over the last ~1.3 s (the video freezes on the final frame):
    # a snazzy "stamp": logo slams in, tilts a touch, handle slides up under it.
    if outro and clip_duration >= 6.0:
        o_start = max(0.0, clip_duration - 1.3)
        t0 = ass_time(o_start)
        t1 = ass_time(clip_duration)
        # accent bar behind the wordmark: grows out from the centre
        lines.append(
            f"Dialogue: 3,{t0},{t1},Bar,,10,10,0,,"
            "{\\an5\\pos(540,960)\\fad(60,0)\\fscx0\\fscy100\\t(0,220,\\fscx118)\\t(220,420,\\fscx112)\\p1}m -430 -86 l 430 -86 l 430 86 l -430 86{\\p0}"
        )
        # wordmark: slams from big, overshoots, settles tilted
        lines.append(
            f"Dialogue: 4,{t0},{t1},Outro,,10,10,0,,"
            "{\\an5\\pos(540,960)\\fad(40,0)\\fscx170\\fscy170\\frz-6\\t(0,180,\\fscx92\\fscy92)\\t(180,300,\\fscx102\\fscy102)\\t(300,420,\\fscx100\\fscy100)}"
            f"{esc_ass(outro)}"
        )
        # handle: pops in under the wordmark, letterspaced via spacer
        handle = esc_ass(BRAND_HANDLE)
        lines.append(
            f"Dialogue: 4,{ass_time(o_start + 0.22)},{t1},OutroHi,,10,10,0,,"
            "{\\an5\\pos(540,1090)\\fad(120,0)\\fscx70\\fscy70\\t(0,160,\\fscx108\\fscy108)\\t(160,260,\\fscx100\\fscy100)}"
            f"{handle}"
        )
        count += 3

    if count == 0:
        return False
    ass_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# Hooks / titles / descriptions
# ---------------------------------------------------------------------------
def _cap(s: str) -> str:
    s = s.strip()
    return s[:1].upper() + s[1:] if s else s


# Caption lead-ins that add nothing to a hook ("Chat, ...", "Okay, ...", "And ...").
_HOOK_LEAD_RE = re.compile(r"^(?:(?:chat|okay|ok|and|so|like|well|yes|no|oh|man|bro|dude|right|uh|um)\b[,!.\s]+)+", re.I)


def _hook_line(clause: str) -> str:
    clause = re.sub(r"[>»]+", " ", clause)
    clause = re.sub(r"\s+", " ", clause).strip(" ,;:-")
    clause = re.sub(r"\bwhat the (?:fuck|freaking|crap)\b", "what the heck", clause, flags=re.I)
    clause = _HOOK_LEAD_RE.sub("", clause).strip(" ,;:-")
    return clause


def hook_candidates(text: str, max_words: int = 8) -> list[tuple[float, str]]:
    """Pull short punchy hook phrases out of a caption: (weight, phrase)."""
    text = clean_caption(censor(text)).strip()
    out: list[tuple[float, str]] = []
    if not text:
        return out
    low = text.lower()
    # "No way ..." / "Wait ..." reveal: the words after it are the tease.
    m = re.search(r"\b(no{1,2} way|wait+)\b[,!. ]+(.{6,50})", low)
    if m:
        tail = _hook_line(m.group(2)).split()
        if 3 <= len(tail) <= 14:
            out.append((6.5, " ".join(tail)))
    # "What was that X" -> "X?!"
    m = re.search(r"what was that\s+(.{3,40})", low)
    if m:
        out.append((7.5, "what was that " + m.group(1).rstrip(" .!?")))
    # Split hard boundaries (sentences, commas) first; only fall back to looser
    # conjunction splits when the hard parts have no hook.
    for parts in (
        re.split(r"[.!?…]+|,\s+", text),
        re.split(r"[.!?…]+|,\s+|\s+(?:and|but|because|'cause|so|until|which)\s+", text),
    ):
        found = False
        for clause in parts:
            orig = clause.strip(" ,;:-")
            if not orig:
                continue
            ended = bool(re.search(r"[!?]$", orig))
            has_comma = "," in orig
            clause = _hook_line(orig)
            words = clause.split()
            if not (2 <= len(words) <= max_words) or len(clause) < 8 or len(orig) > 70:
                continue
            w = text_weight(clause)
            if w <= 0:
                continue
            if not ended and has_comma:
                w -= 1.5  # a mid-sentence fragment reads awkwardly on screen
            if all(word.lower().strip("!?.,") in WEAK_HOOK_WORDS for word in words):
                out.append((w - 1.0, clause + "!"))  # e.g. "Oh my god" alone
                found = True
                continue
            out.append((w, clause))
            found = True
        if found:
            break
    return out


def auto_hook(segments: list[dict] | None, clip_start: float, clip_end: float, layout: str = "blur") -> list[str] | None:
    """Pick a hook [+ punch line] from the clip's captions; None if nothing punchy."""
    if not segments:
        return None
    scored: list[tuple[float, float, str]] = []
    span = max(clip_end - clip_start, 1e-6)
    for seg in segments:
        st, en = float(seg.get("start", 0)), float(seg.get("end", 0))
        if en <= clip_start or st >= clip_end:
            continue
        rel = (st - clip_start) / span
        for weight, phrase in hook_candidates(str(seg.get("text", ""))):
            # Hook-y phrasings (no way / wait / what was that) not at the very first second.
            has_tease = bool(re.match(r"(?i)^(no+ way|wait)", phrase))
            early_bonus = (0.25 if (has_tease and rel > 0.08) else 0.0) + 0.15 * max(0.0, 1.0 - rel * 2)
            scored.append((weight + early_bonus, st, phrase))
    if not scored:
        return None
    scored.sort(key=lambda x: -x[0])
    top_score = scored[0][0]
    best_time = scored[0][1]
    strong: list[str] = []
    for w, t, phrase in scored:
        p = phrase.strip(" .!?")
        if not p:
            continue
        if any(p.lower() in s.lower() or s.lower() in p.lower() for s in strong):
            continue
        if strong and (w < top_score - 1.5 or t - best_time > 12.0):
            break  # the second line must be about the same moment as the first
        strong.append(phrase)
        if len(strong) == 2:
            break
    lines: list[str] = []
    if len(strong) == 2 and strong[0].lower() != strong[1].lower():
        lines = [strong[0], strong[1]]
    elif strong:
        line = strong[0]
        if layout == "blur" and not re.search(r"[?!]$", line):
            lines = ["WAIT FOR IT...", line]
        else:
            lines = [line]
    if not lines:
        return None
    # Keep each line within the frame.
    return [h[:34].rstrip() for h in lines]


def wrap_hook_text(text: str) -> list[str]:
    text = re.sub(r"\s+", " ", text.strip()).upper()
    if len(text) <= 16:
        one = [text]
    else:
        words = text.split(" ")
        one, cur = [], ""
        for w in words:
            trial = (cur + " " + w).strip()
            if cur and len(trial) > 16:
                one.append(cur)
                cur = w
            else:
                cur = trial
        if cur:
            one.append(cur)
    return [l[:22] for l in one][:3]


def _title_case(s: str) -> str:
    small = {"a", "an", "the", "to", "of", "in", "on", "at", "for", "and", "or", "but", "is", "it", "he", "she", "my", "your", "that", "this", "with", "by", "from", "as"}
    words = s.split()
    out = []
    start_clause = True
    for w in words:
        core = w.strip("\"'“”()[]")
        # Keep names with inner capitals (xQc, McDonald's, iPhone) and short acronyms.
        keep = bool(re.search(r"[a-z][A-Z]", core)) or (core.isupper() and 2 <= len(core) <= 4 and core.isalpha())
        lw = w.lower()
        if keep:
            out.append(w)
        elif start_clause or lw not in small:
            out.append(lw[:1].upper() + lw[1:])
        else:
            out.append(lw)
        start_clause = bool(re.search(r"[.!?…:]\W*$", w))
    return " ".join(out)


# Clip keywords that say nothing in a title on their own ("The Holy Moment").
_WEAK_TITLE_KW = {
    "what", "wait", "oh my god", "oh no", "holy", "bro", "yooo", "hahaha", "laugh",
    "boss", "drop", "loot", "behind", "gg", "look at this", "what was that",
    "is he still", "is that good", "that's crazy", "oh my god",
}


def _clean_punch(text: str) -> str:
    """A spoken punchline stripped of caption noise, fit for a title."""
    t = clean_caption(censor(str(text or "")))
    t = re.sub(r"[\u200b\u200c\u200d\u2060\ufeff\u00ad]", "", t)
    t = re.sub(r"[>»]+", " ", t)                       # auto-caption speaker markers ">>"
    t = re.sub(r"\s+", " ", t).strip(" ,;:-–—")
    t = re.sub(r"(?i)^(?:wait for it|wait)(?:\s*\.{2,}|\s*[,:;-])?\s*", "", t)
    t = re.sub(r"(?i)\bwhat the (?:fuck|freaking|crap)\b", "what the heck", t)
    t = re.sub(r"\.\s+", ", ", t)                      # "My boy. You cooked" -> "My boy, You cooked"
    t = re.sub(r"[.!?…]+\s*$", "", t)
    # Auto-caption stutter artifacts (careful: only immediate repeats).
    t = re.sub(r"(?i)\b(\w+?)\1{2,}\b", r"\1\1", t)        # "NOOOO" handled below
    t = re.sub(r"(?i)\b(we|you|i|it|that|the|he|she|they|so|no|oh|a|an|to|and|is|was|did|do|does|just|like|this|my|your|his|her|all|not)\s+\1\b", r"\1", t)  # "We We Couldn't" -> "We Couldn't"
    t = re.sub(r"(?i)\b((?:they|you|we)'re)\s+\1\b", r"\1", t)   # "They're They're Tearing" -> "They're Tearing"
    t = re.sub(r"(?i)\b([a-z]{3,})\1\b", r"\1", t)        # "beginnn" -> "begin", "gogo" -> "go"
    t = re.sub(r"(?i)^\s*you\s+i['’]?m\b", "I'm", t)
    # Speaker change in the middle of a cue: keep the first speaker's sentence.
    t = re.sub(r"[\"”]\s*(?:And|So|But|Then|Well|Yeah|No|Yes|It's|That's|He's|She's|They're|I'm|We're|You're)\b.*$", "", t).strip(" ,;:-")
    # Trailing single letter / broken word fragment ("... throw Ro").
    if len(t.split()) > 3 and re.search(r"\s[A-Z][a-z]?$", t):
        t = re.sub(r"\s+[A-Z][a-z]?$", "", t)
    t = re.sub(r"(?<!['’])\b([A-Za-z]+)l\b(?=\s|$|[,.!?])", lambda m: m.group(1) + "ll" if m.group(1).lower() in {"we", "you", "they", "i", "he", "she", "it", "that", "there"} else m.group(0), t)
    t = re.sub(r"\b(\w{3,})-\s*$", r"\1", t)
    t = re.sub(r"(?i)\b(\w{3,})-+\s+(\w{3,})\b", r"\1 \2", t)
    # "He doesn't give a I mean" — a trailing filler phrase glued onto a sentence.
    t = re.sub(r"(?i)[,\s]+(?:i mean|you know|i guess|i suppose|or something|or whatever|kind of|sort of|like)\s*$", "", t)
    # Un-caps shouty words unless the line is genuinely shouted.
    toks = t.split()
    shouty = sum(1 for w in toks if len(w) >= 4 and w.isupper())
    if shouty and shouty >= 2:
        t = re.sub(r"\b([A-Z]{4,})([A-Z]*)\b", lambda m: (m.group(1).capitalize() + m.group(2).lower()) if m.group(1) not in {"USA", "CEO", "NPC", "AI", "WHO", "NASA"} else m.group(0), t)
    # One stray all-caps emphasis word: "Give ME your Hand" -> "Give me your Hand".
    t = re.sub(r"\b([A-Z]{2,})\b", lambda m: m.group(1).lower() if m.group(1) not in {"USA", "CEO", "NPC", "AI", "WHO", "NASA", "TV", "OK", "POV", "GTA", "NBA", "NFL", "DLC", "FPS", "RPG", "LOL", "OMG", "WTF", "AM", "PM", "II", "III", "IV"} and not (len(m.group(1)) <= 3 and m.start() == 0) else m.group(1), t)
    # A word said twice in a row with a different continuation = a speech restart;
    # keep the first attempt. "You're going to throw you throw rocks" -> "You're going to throw rocks"
    t = re.sub(r"(?i)\b([a-z']{2,})\s+(?:you|i|we|he|she|it|they|that|the)\s+\1\b", r"\1", t)
    t = re.sub(r"(?i)\b(it's|it|was|is|been)\s+(?:been|was|is)\b", r"\1", t)
    # "By furniture was completely it's been completely fixed": a second verb
    # with no subject (a pronoun contraction) inside one clause = garbled cue.
    m2 = re.search(r"(?i)^(.+?\b(?:was|were|is|are|had|did|does)\b(?:\s+\w+){0,3})\s+(?:it's|they're|he's|she's|we're|you're|i'm|i've|i'll|that's)\b", t)
    if m2 and not re.search(r"(?i)\b(?:because|but|and|so|that|which|when|if)\b", m2.group(1)):
        t = m2.group(1).strip(" ,;:-")
    t = re.sub(r"[,.!?…;:]+$", "", t).strip(" ,;:-\"'")
    # Drop leading lower-case connective debris left behind by caption chunks
    # (repeat: "uh also like they..." leaves "also like...").
    for _ in range(3):
        t2 = re.sub(r"^(?:and|so|but|or|because|cause|'cause|then|also|like|just|well|okay|ok|yeah|yes|no|oh|uh|um|hey|dude|bro|man|chat|alright|all right|i think|i mean|you know)\b(?:[,\s]+|$)", "", t, flags=re.I)
        if t2 == t:
            break
        t = t2
    # Drop a trailing conjunction / preposition left dangling by a clause cut.
    t = re.sub(r"(?i)\s+(?:and|but|or|so|because|if|when|that|the|a|an|to|of|with|for|is|was|are|were|it|i|you|we|they|at|in|on|as|by|from|this|my|your|his|her|its|wherever|too|either|yet|our|their|out|up|off|down|over|again|all|any|some|more)\s*$", "", t).strip(" ,;:-–—")
    # Same thing with punctuation left behind ("... was, but" -> "... was").
    t = re.sub(r"(?i)[,\s]+(?:and|but|or|so|because|if|when|that|the|to|of|with|for|is|was|are|were|it|at|in|on|as|by|from|this|my|your|his|her|its|too|either|yet|our|their|out|up|off|down|over|again|all|any|some|more)\s*$", "", t).strip(" ,;:-–—")
    # Two repeated fragments from a broken cue: "you th you're going to..." /
    # "You're Going to Throw You Throw" -> keep the first clear clause.
    t = re.sub(r"(?i)\b([a-z']{2,})\s+\1\b", r"\1", t)
    # Trailing two-letter stub after a space ("throw Ro", "a Peanut." handled above).
    t = re.sub(r"\s+[A-Z][a-z]$", "", t) if len(t.split()) > 2 else t
    # Drop spoken fillers in the middle: "You Have Any Uh Colonial Weapons" -> "You Have Any Colonial Weapons".
    t = re.sub(r"(?i)(?<=\w)\s+(?:uh|um|uhh|umm|er|erm|ah|eh|hmm)\s+(?=\w)", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" ,;:-–—")
    return t


# Words that carry no story on their own: a "punchline" made only of these
# ("Oh my god", "Wait what") makes a terrible title.
_TITLE_FILLER = set(
    "oh my god gods no wait what hey yo dude man bro chat actually and the is this it a an that like to of "
    "in on at for with you your i he she we they so just yeah yes okay ok nah huh hmm uh um oof wow damn "
    "freaking really very much some something gotta gonna wanna know think got get one two three here there "
    "come on let go tell me see look do does did have has had was were be been am are not dont cant "
    "kidding joking serious seriously lets let's going went way shot literally basically "
    "crazy insane wild nuts holy unbelievable impossible look looking watch watching right off bat "
    "everybody everyone guys guy people something anything nothing everything thing stuff "
    "thats that's whats what's im i'm ive i've id i'd ill i'll youre you're its it's "
    .split()
)

# Pure interjection / reaction noise: a title made only of these says nothing.
_REACTION_WORDS = set(
    "oh my god gods no wait what hey yo dude man bro chat oof wow damn haha hahaha lol lmao "
    "whoa whoaa whoaaa hoyeah yeah ya yea yep nah huh hmm uh um ahhh ohh ohhh ohhhh baby "
    "alright allright right okay ok go goes going gooo goooo gooooo lets let's "
    "yooo yooooo lesgo lesgooo cmon come on".split()
)

# Pronoun / core-function words: a title needs at least one *content* word
# (something/someone concrete), not just "He Ran Out of Steam".
_TITLE_FUNCTION = set(
    "i me my mine myself you your yours yourself he him his himself she her hers herself "
    "it its itself we us our ours ourselves they them their theirs themselves this that these those "
    "am is are was were be been being have has had having do does did doing done "
    "a an the and or but so if then than because as of to in on at for with by from into onto about over under "
    "up down out off again once here there when where why how all any both each few more most other some such "
    "only own same too very can will just should now would could might must shall may "
    "not no nor yes yeah yep nope what which who whom whose whatever whenever wherever however "
    "gonna wanna gotta dont don't cant can't wont won't didnt didn't isnt isn't im i'm ive i've id i'd ill i'll "
    "youre you're thats that's whats what's lets let's alright okay ok well like really actually basically "
    "literally just still even ever ever ever got still much many lot lots little bit kind sort thing things stuff".split()
)


def _substance(text: str) -> int:
    """How many story-carrying words a phrase has (excluding 'oh / my / god' fillers)."""
    toks = [re.sub(r"['’]", "", w) for w in re.findall(r"[a-z'’]+", text.lower())]
    return sum(1 for w in toks if w not in _TITLE_FILLER and w not in _REACTION_WORDS and len(w) > 2)


def _content_words(text: str) -> int:
    """Concrete, story-carrying words (proper nouns, verbs, objects) — not pronouns."""
    toks = re.findall(r"[A-Za-z0-9'’]+", str(text or ""))
    n = 0
    for i, w in enumerate(toks):
        lw = re.sub(r"['’]", "", w.lower())
        if lw in _TITLE_FUNCTION or len(lw) <= 2 or lw in _REACTION_WORDS:
            continue
        if i > 0 and w.isupper() and len(w) >= 2:
            continue
        n += 1
    return n


def clip_transcript_lines(segments: list[dict] | None, clip_start: float, clip_end: float) -> list[str]:
    """Complete spoken sentences from inside the clip window (for accurate titles).

    Rolling YouTube captions repeat the tail of the previous cue, so chunks are
    de-overlapped word-wise; segments are split at clip boundaries so a sentence
    is never cut in the middle.
    """
    if not segments:
        return []
    segs = sorted((s for s in segments
                   if float(s.get("end", 0)) > clip_start and float(s.get("start", 0)) < clip_end),
                  key=lambda s: float(s.get("start", 0)))
    norm = lambda xs: [w.lower().strip(".,!?;:\"'") for w in xs]
    words: list[str] = []
    for s in segs:
        t = clean_caption(censor(str(s.get("text", ""))))
        t = re.sub(r"[>»]+", " ", t)
        t = re.sub(r"\[\s*_+\s*\]|\[[^\]]*\]", " ", t)          # profanity beeps "[ __ ]"
        st, en = float(s.get("start", 0)), float(s.get("end", 0))
        dur = max(en - st, 1e-6)
        toks = t.split()
        if not toks:
            continue
        # Keep the proportional slice of the cue that lies inside the clip.
        # Partial cues at the clip's edges are unreliable fragments ("My Mom the
        # House"): only keep inner cues fully (or nearly fully) inside the clip.
        a = max(0.0, (clip_start - st) / dur)
        b = min(1.0, (clip_end - st) / dur)
        if a > 0.0 or b < 1.0:
            if a > 0.0 and b < 1.0:
                if b - a >= 0.6 and len(toks) >= 3:      # a short cue fully inside
                    if a > 0.05 and toks:
                        toks[0] = toks[0].capitalize()
                    words.extend(toks)
            continue
        # Rolling captions: the new cue starts with the tail of what we already
        # have (overlap), or partly overlaps it.
        lead = 0
        for j in range(min(len(toks), len(words)), 0, -1):
            if norm(words[-j:]) == norm(toks[:j]):
                lead = j
                break
        if lead == len(toks):
            continue
        if lead == 0:
            for j in range(min(len(words), len(toks) - 1), 0, -1):
                if norm(words[-j:]) == norm(toks[:j]):
                    lead = j
                    break
        new = toks[lead:]
        if new:
            words.extend(new)
    text = " ".join(words)
    if not text:
        return []
    return [sent.strip() for sent in re.split(r"(?<=[.!?])\s+|(?<=[.!?][\"”])\s+", text) if sent.strip()]


_DANGLING_END = {
    "and", "but", "or", "so", "because", "if", "when", "that", "the", "a", "an", "to", "of",
    "with", "for", "is", "was", "are", "were", "it", "i", "you", "we", "they", "at", "in", "on",
    "as", "by", "from", "this", "my", "your", "his", "her", "its", "at", "least", "though",
    "stat", "stats", "thing", "way", "kind", "sort", "lot", "bit", "too", "either", "yet",
    "our", "their", "out", "up", "off", "down", "over", "again", "all", "any", "some", "more",
}


# Words/ideas that make a spoken line useless as a title (no story on their own).
def _title_clause_ok(c: str) -> bool:
    words = c.split()
    if not (2 <= len(words) <= 11) or len(c) > 64:
        return False
    if _substance(c) < 2 or _content_words(c) < 1:
        return False
    # A title starting with "If ..." reads like a fragment unless it resolves.
    if re.match(r"(?i)^(?:if|unless|when|because|while|as|although|though|what|how|why|where|which)\b", c) and not re.search(r"(?i)\b(?:then|will|would|going to|gonna|i'm|i am|it's|he's|she's|they're)\b", c):
        return False
    if words[-1].lower().strip(",.!?;:'\"") in _DANGLING_END:
        return False
    # A dangling fragment that starts with a right-edge connective reads badly.
    if re.match(r"(?i)^(?:and|but|or|so|because|cause|'cause|then|which|that|who|to|of|for|with|i think|i mean|you know)\b", c):
        return False
    # "Stair Behind", "Call for", "Look at this here": sentence debris, not a story.
    if len(words) <= 3 and re.search(r"(?i)\b(?:here|there|behind|front|inside|outside|around|over|under|down|through|toward|towards)\b$", c):
        return False
    # A single content word dressed up as a sentence ("He Ran Out of Steam" is ok:
    # has 2 content words "ran"/"steam"; "Chair Was Everything Was Gone" is not).
    if len(c) > 34 and c.count(" was ") >= 2:
        return False
    if re.search(r"(?i)\b(?:was|were|is|are|it's|that's)\s+like\s+", c):
        return False
    if re.search(r"(?i)\bdoesn't give a\b|\bgive a (?:crap|damn|fuck|shit)\b", c) and re.search(r"(?i)\bi mean\b", c):
        return False
    # Second-person fragmentation inside a declarative line: "Get Through, the
    # Flavor Is, but Yeah", "They Couldn't Any Longer and that it Wasn't".
    if (re.match(r"(?i)^(?:get|go|keep|put|take|let|make|give|come|look|wait|hold|stop|try|see|know|say|tell|throw|push|pull|run|sit|stand|turn|open|close|pick|drop)\b", c)
            and not re.match(r"(?i)^(?:get|go|keep|put|take|let|make|give|come|look|wait|hold|stop|try|see|know|say|tell|throw|push|pull|run|sit|stand|turn|open|close|pick|drop)\s+(?:out|in|on|up|down|off|over|back|through|away|here|there|to|from|with|the|a|an|me|him|her|them|us|it)\b", c)):
        return False
    # "No, it's okay" style backchannels / two-clause filler.
    if re.search(r"(?i)\bno,?\s+no,?\s+it's okay\b|\bi mean,?\s+you know\b", c):
        return False
    # Garbled mid-sentence ASR ("... I Help Oh What Happened Guys Help I'm").
    if re.search(r"(?i)\b(?:oh what happened|guys help|i'm like i|you i'?m guessing|look at this thing)\b", c):
        return False
    # Broken caption joins: repeated pronoun+verb restarts, "cuz I saw", "I touch".
    if re.search(r"(?i)\b(?:i|you|we|he|she|they)\s+(?:i|you|we|he|she|they)\b", c):
        return False
    if re.search(r"(?i)\b(?:cuz|'cause|because)\s+i\b", c) and not re.search(r"(?i)\b(?:said|think|mean|know|guess|feel|was|am)\b", c):
        return False
    if re.search(r"(?i)\b(?:uh|um)\b", c):
        return False
    if re.search(r"(?i)([a-z])\1{2,}", c) and not re.search(r"(?i)\b(?:oh+|no+|yeah+|whoa+|haha+)\b", c):
        return False
    if re.search(r"(?i)\b(?:doesn't|don't|didn't|can't|won't)\s+(?:give|care|know|think|want|like|have|get|say|do|go)\s*$", c):
        return False
    if re.match(r"(?i)^(?:way|thing|stuff|kind|sort|lots?|bit)\b", c):
        return False
    # Double "was" clauses and duplicated words signal a broken caption.
    if len(re.findall(r"(?i)\b(?:was|were|is|are)\b", c)) >= 2 and len(c.split()) <= 12 and c.count(" was ") >= 1 and re.search(r"(?i)\bwas\b.*\bwas\b", c):
        return False
    # A title with a colon is only ok if the part after is substantial.
    if ":" in c:
        a, b = c.split(":", 1)
        if len(b.split()) < 2 or len(a.split()) < 2:
            return False
    return True


def _best_punch(hooks: list[str] | None, lines: list[str] | None) -> tuple[str, bool]:
    """Pick the most title-worthy spoken phrase from the clip's own transcript.

    Returns (phrase, is_question). Falls back to the hook only when it is a
    complete, substantive line rather than a generic reaction ("Wait for it... oh no").
    """
    cands: list[tuple[float, str, bool]] = []

    def score(c: str, is_q: bool, is_clause: bool, is_hook: bool) -> float:
        n = len(c.split())
        if re.match(r"(?i)^(?:did|do|does|is|are|was|were|can|could|would|will|have|has|what|who|where|when|why|how)\b", c):
            w = 0.45 if is_q else -0.6           # real question vs. a garbled one
        elif re.match(r"(?i)^(?:my|i|he|she|we|they|you|this|that|there|it)\b", c):
            w = 0.7 if n >= 4 else 0.3
        elif re.match(r"(?i)^(?:no way|holy|what|wait for it)\b", c):
            w = 0.55 if n >= 4 else 0.25
        else:
            w = 0.3 if n >= 4 else 0.0
        w += 1.5 * min(_content_words(c), 4) + 0.9 * min(_substance(c), 5)
        w += 0.4 * min(text_weight(c), 6)
        w -= 0.55 * max(0, n - 6) + 0.12 * max(0, 3 - n)
        if re.search(r"\b\d+\s+\d+\b", c):        # "45 4500" = caption glitch
            w -= 1.0
        if is_clause:
            w -= 0.45
        if is_hook:
            w -= 0.6
        return w

    hook_texts = {_clean_punch(h).lower() for h in (hooks or []) if h}
    for raw in lines or []:
        raw = str(raw or "").strip()
        parts = [p for p in re.split(r"(?<=[.!?])\s+", raw) if p.strip()]
        for part in parts or [raw]:
            part = part.strip()
            whole = _clean_punch(part)
            whole_q = part.endswith("?")
            if _title_clause_ok(whole):
                cands.append((score(whole, whole_q, False, whole.lower() in hook_texts), whole, whole_q))
                continue
            # Long sentence: add complete clauses that fit a title on their own.
            for clause in re.split(r"[,;:—–]|\s+(?:and|but|so|because|'cause|until|which|that|when|if|while|then)\s+", part, flags=re.I):
                c = _clean_punch(clause)
                if not _title_clause_ok(c):
                    continue
                cands.append((score(c, False, True, c.lower() in hook_texts), c, False))
    for h in hooks or []:
        raw_h = str(h or "").strip()
        c = _clean_punch(raw_h)
        if not _title_clause_ok(c) or len(c.split()) > 10:
            continue
        cands.append((score(c, raw_h.endswith("?"), False, True), c, raw_h.endswith("?")))
    if not cands:
        return "", False
    cands.sort(key=lambda x: (-x[0], len(x[1])))
    best = cands[0]
    return best[1], best[2]


# Creators in the roster we cover: a name only counts as the creator if it is
# actually one of these (not just the first capitalized word of a video title).
_KNOWN_CREATORS = [
    ("xQc", "xQc"),
    ("MoistCr1TiKaL", "MoistCr1TiKaL"),
    ("penguinz0", "penguinz0"),
    ("Asmongold", "Asmongold"),
    ("Jerma985", "Jerma985"),
    ("Jerma", "Jerma985"),
    ("DSPGaming", "DSPGaming"),
]


def _creator_from_title(source_title: str, keywords: list[str] | None = None) -> str:
    """The creator in the source title, if it is one we actually track."""
    src = re.sub(r"\s+", " ", str(source_title or "")).strip()
    low = src.lower()
    for needle, label in _KNOWN_CREATORS:
        if re.search(r"(?<![A-Za-z0-9])" + re.escape(needle.lower()) + r"(?![A-Za-z0-9])", low):
            return label
    tok = re.search(r"(?<![A-Za-z0-9])@([A-Za-z0-9_]{3,20})", src)
    if tok:
        return "@" + tok.group(1)
    return ""


_RECUT_STEM_RE = re.compile(r"recut-[A-Za-z0-9_-]{11}-\d{8}-\d{6}")


def _clean_source_title(source_title: str) -> str:
    """Drop internal recut/job stems that must never show up in a title or hook.

    Extended recut sources are named `recut-<videoId>-<YYYYmmdd-HHMMSS>.mp4`; when
    that filename (or a title built around it) leaked in as the source title it
    became the clip's title ("recut-Mxs30_4E8iA-20261221-012343") or blanked it.
    """
    src = str(source_title or "").strip()
    if not src:
        return ""
    if _RECUT_STEM_RE.search(src):
        return ""
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", src):   # bare video id, not a title
        return ""
    return src


def _src_short(source_title: str, limit: int = 46) -> str:
    src = re.sub(r"\s+", " ", _clean_source_title(source_title)).strip()
    if not src or re.fullmatch(r"[A-Za-z0-9_-]{11}", src):
        return ""
    src = re.sub(r"\s*[|–—-]\s*(?:YouTube|Streamable).*$", "", src)
    src = re.sub(r"[\s.…]+$", "", src)
    if len(src) <= limit:
        return src
    out: list[str] = []
    for w in src.split():
        if len(" ".join(out + [w])) > limit:
            break
        out.append(w)
    return " ".join(out).rstrip(" ,;:-.")


def title_ideas(keywords: list[str], hooks: list[str] | None, game: str,
                source_title: str = "", lines: list[str] | None = None, description: str = "") -> list[str]:
    """Original, ready-to-paste titles grounded in what is actually said in the clip.

    `hooks` is the on-screen hook ("WAIT FOR IT... does that mean it's good?"),
    `lines` the clip's spoken caption lines (complete sentences), `source_title`
    the YouTube video it came from.
    """
    ideas: list[str] = []
    seen: set[str] = set()

    def add(t: str) -> None:
        t = re.sub(r"\s+", " ", str(t or "")).strip()
        if not t or len(t) > 96 or t.lower() in seen:
            return
        # Internal job/source stems (recut-<id>-<stamp>) are never titles.
        if _RECUT_STEM_RE.search(t) or re.search(r"(?i)\brecut[-_ ]", t):
            return
        seen.add(t.lower())
        ideas.append(t)

    source_title = _clean_source_title(source_title)
    hooks = [h for h in (hooks or []) if not _RECUT_STEM_RE.search(str(h or ""))]
    punch, is_question = _best_punch(hooks, lines)
    p = _title_case(punch) if punch else ""
    src = _src_short(source_title)
    creator = _creator_from_title(source_title)
    summary = summarize_source(source_title, description=description, lines=lines) if source_title else ""
    label = GAME_LABEL.get(str(game).lower(), str(game))

    # 1) A real line from the clip; the source video title anchors it so the
    #    title stays accurate about which video it came from.
    if p and src:
        add(f"{p} — {src}")
    if p:
        add(f"{p}?" if is_question else p)
    if p and creator:
        add(f"{creator}: {p}")
    if src:
        add(src)  # the original video title is always a safe, accurate option
    if summary and len(summary) > 24:
        sm = summary[:90].rstrip(" ,;·")
        if " · " in sm:
            sm = sm.split(" · ")[0]
        if _substance(sm) >= 3:
            add(sm)  # what the source video is actually about (one clean line)
    strong_kw = [k for k in keywords if k.lower() not in _WEAK_TITLE_KW]
    if strong_kw and not ideas:
        top = _title_case(strong_kw[0].strip())
        add(f"The {top} Moment")
    if not ideas and p:
        add(f"{p} — {label} clip")
    if not ideas:
        # Nothing usable in the captions or source title: keep it honest and plain.
        add(f"{label} clip")
        for t in TITLE_BANK:
            if len(ideas) >= 3:
                break
            add(t)
    return ideas[:5] if str(game).lower() == "overwatch" else ideas[:4]


_SUMMARY_STOP = {
    "the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "at", "for", "is", "it", "this", "that", "with",
    "from", "by", "as", "be", "was", "were", "are", "have", "has", "had", "do", "does", "did", "not", "no", "yes",
    "so", "just", "like", "what", "wait", "oh", "well", "okay", "ok", "then", "than", "there", "here", "he", "she",
    "they", "we", "you", "i", "my", "your", "his", "her", "our", "their", "will", "would", "can", "could", "about",
    "video", "full", "stream", "part", "clip", "watch", "https", "http", "www", "com",
}


def summarize_source(source_title: str, description: str = "", lines: list[str] | None = None) -> str:
    """One-line 'what this video is about', from its description (else title + captions).

    Used for longform picks when the description is available: the auto clip picks
    the best moment(s), and the summary keeps the title/description on-topic instead
    of quoting the first random sentence.
    """
    desc = re.sub(r"https?://\S+", " ", str(description or ""))
    desc = re.sub(r"[\w.+-]+@[\w.-]+", " ", desc)
    # Drop channel boilerplate / generic promo sentences before anything else.
    promo = [
        r"high[\s-]energy", r"no ai voice", r"real gameplay audio", r"crit\s*&\s*quip",
        r"(?:click|hit) the bell", r"like and subscribe", r"follow (?:me|us) on", r"new videos? (?:every|daily)",
        r"join (?:this|the) channel", r"become a (?:member|patron)", r"copyright|all rights reserved",
        r"copyright (?:disclaimer|notice|strike)", r"if you (?:own|copyright)", r"contact (?:me|us|us at|us via)",
        r"send (?:an? )?email", r"for (?:any )?(?:business|removal|takedown|inquiries)", r"ignore tags",
        r"#shorts?\b", r"^(?:watch|check out|see) (?:the |my |our )?(?:full |more )?(?:video|stream|clip)",
        r"stay connected", r"streaming (?:every|daily)", r"channel editors?", r"edited by", r"download the fastest",
        r"leveling guide", r"off with my link", r"twitch\.tv", r"kick\.com", r"twitter\.com", r"x\.com",
        r"reddit\.com", r"discord\.gg", r"instagram\.com", r"bit\.ly", r"tiktok\.com", r"patreon\.com",
        r"youtube\.com", r"sub[\s-]?reddit", r"business (?:email|inquiries)", r"\bsources?\b",
    ]
    for pat in promo:
        desc = re.sub(pat + r"[^.!?\n]*[.!?]?", " ", desc, flags=re.I)
    desc = re.sub(r"#\w+", " ", desc)
    desc = re.sub(r"\b(timestamps?|chapters?)\s*:.*$", " ", desc, flags=re.I | re.S)
    cands = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+|\s{2,}|\||•|\s+Game:\s+|\s+Stream:\s+", desc, flags=re.I) if s.strip()]
    # drop boilerplate lines (links, socials, timestamps, credits)
    skip = re.compile(r"(subscribe|follow|twitter|instagram|discord|tiktok|patreon|merch|business|contact|timestamp|^\d+:\d+|credits|edited by|thumbnail|#\w+|full playlist|playlist:?$|^\W*$)", re.I)
    boiler = re.compile(r"\b(full playlist|playlist|subscribe|follow(?: me)?|twitter|instagram|discord|tiktok|patreon|merch|business inquiries?|contact)\b.*$", re.I)
    good = []
    for c in cands:
        c = boiler.sub("", c)
        c = re.sub(r"►", " ", c)
        c = re.sub(r"\s+", " ", c).strip(" -–—:,")
        if len(c) < 12 or skip.search(c):
            continue
        # A candidate that is mostly a link / credit line is not a summary.
        if re.search(r"(?:https?://|www\.|\bt\.me/|@\w+\.\w+)", c):
            continue
        if len(c.split()) < 3:            # "GTA 6" alone is a label, not a summary
            if c[:1].isupper() and good:
                good.append(c)
            continue
        good.append(c)
    if good:
        return " · ".join(good[:2])[:180]
    # No usable description: don't invent a summary (a list of random words makes a
    # bad title); the source title + quote-based title ideas already cover it.
    return ""


_NARRATION_INTROS = [
    "Okay so check this out.",
    "All right, watch this clip.",
    "So here's the moment.",
    "Okay so, quick one.",
    "This is a good one, watch.",
]
_NARRATION_FILLERS = {"uh", "um", "uhh", "umm", "hmm", "like", "you know", "i mean", "basically"}


def narration_script(segments: list[dict] | None, clip_start: float, clip_end: float,
                     source_title: str = "", creator: str = "") -> str:
    """Write the commentary track for a clip from its own spoken lines.

    Original commentary — the narrator retells what happens in the beat, so the
    upload is an original work (the source audio is muted and this is the only audio).
    Kept short enough to fit the clip at a natural speaking pace.
    """
    lines = clip_transcript_lines(segments, clip_start, clip_end)
    clean: list[str] = []
    seen: set[str] = set()
    for l in lines:
        l = re.sub(r"\s+", " ", re.sub(r"[>»]+", " ", str(l))).strip(" -:;,")
        l = re.sub(r"^[A-Za-z0-9 _-]{1,20}:\s*", "", l)   # drop "SPEAKER:" prefixes
        if len(l.split()) < 3:
            continue
        low = l.lower()
        if low in seen:
            continue
        seen.add(low)
        clean.append(l)
    if not clean:
        return ""
    joined = re.sub(r"\s+", " ", " ".join(clean)).strip()
    return narration_script_from_text(joined, max(4.0, float(clip_end) - float(clip_start)),
                                      creator=creator)


def narration_script_from_text(text: str, duration: float, creator: str = "") -> str:
    """Turn a clip's spoken words (transcript lines or SRT text) into a short
    narrator track that fits `duration` at a natural speaking pace."""
    raw = str(text or "").replace("\u200b", "").replace("\xa0", " ").replace("\ufeff", "")
    joined = re.sub(r"\s+", " ", re.sub(r"[>»]+", " ", raw)).strip()
    if not joined:
        return ""
    joined = re.sub(r"\b(?:um+|uh+|erm+|hmm+)\b[,.]?\s*", "", joined, flags=re.I)
    joined = re.sub(r"\b(\w+)(?:\s+\1\b)+", r"\1", joined, flags=re.I)
    joined = re.sub(r"\s+", " ", joined).strip()
    sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", joined) if s.strip()]
    dur = max(4.0, float(duration))
    budget = int(max(12, min(64, (dur - 1.6) * 2.55)))   # ~2.5 words/sec natural pace
    tail = " Follow Crit and Quip for more."
    tail_words = len(tail.split()) if dur >= 9.0 else 0
    intro = _NARRATION_INTROS[sum(ord(ch) for ch in joined[:24]) % len(_NARRATION_INTROS)]
    who = f" This is {creator.strip()}." if creator and creator.strip() and len(creator.strip()) <= 24 else ""
    room = budget - len(intro.split()) - len(who.split()) - tail_words
    picked: list[str] = []
    used = 0
    for s in sents:
        w = len(s.split())
        if used + w > room:
            if room - used >= 8 and not picked:
                words = s.split()[:room - used]
                picked.append(" ".join(words).rstrip(",;:-") + "…")
                used += len(words)
            break
        picked.append(s)
        used += w
    if not picked:
        words = joined.split()[:max(8, room)]
        picked = [" ".join(words).rstrip(",;:-") + "…"]
    body = " ".join(picked)
    out = f"{intro}{who} {body}".strip()
    if tail_words:
        out += tail
    return out


def write_narration(workdir: Path, text: str, voice: str | None = None) -> Path:
    """Render the narration script to a wav with the natural Neural voice."""
    import narrate
    wav = workdir / "narration.wav"
    narrate.synthesize(text, wav, voice=voice or narrate.VOICE)
    return wav


def description_for(game: str, keywords: list[str], source_title: str = "", title: str = "") -> str:
    """Clean, human post copy: spoken line, source credit, hashtags (no boilerplate)."""
    game_key = game.lower()
    hashtags = " ".join(GAME_HASHTAGS.get(game_key, GAME_HASHTAGS["gaming"]))
    parts: list[str] = []
    t = str(title or "").strip()
    src = str(source_title or "").strip()
    if t and t.lower() not in src.lower():
        parts.append(t)
    elif not t and src:
        parts.append(src)
    if src:
        parts.append(f"Full video: {src}")
    parts.append(hashtags)
    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def render_clip(
    source: Path,
    start: float,
    duration: float,
    output_file: Path,
    workdir: Path,
    layout: str,
    fps: int,
    has_captions: bool,
    hook_text: str | None,
    outro: str | None,
    voiceover: Path | None,
    encoder_choice: str,
    encoder_auto: str,
    quality: str = "high",
    audio_punch: bool = True,
    caption_bar: bool = True,
    outro_sfx: bool = True,
    watermark: bool = True,
) -> None:
    """Render one vertical clip. `duration` = capture length (outro is part of it)."""
    output_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_output = workdir / "render_tmp.mp4"

    if layout == "crop":
        vf = (
            "[0:v]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,setsar=1"
        )
    else:
        vf = (
            "[0:v]split=2[bg][fg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
            "boxblur=24:2,eq=brightness=-0.09:saturation=1.15[bg];"
            "[fg]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2[fg];"
            "[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1"
        )
    vf += f",fps={fps}"
    if outro:
        # Freeze the final frame under the end card.
        vf += f",tpad=stop_mode=clone:stop_duration=1.3"
    fade_out = min(0.45, max(0.15, duration * 0.25))
    vf += f",fade=t=in:st=0:d=0.15,fade=t=out:st={max(0.0, duration - fade_out):.3f}:d={fade_out:.3f}"
    vf += ",format=yuv420p,setsar=1"
    if caption_bar:
        # Slight darkening behind the caption zone so white text pops on bright gameplay.
        vf += f",drawbox=x=0:y=ih-640:w=iw:h=640:color=black@0.28:t=fill"
    wm_logo = Path(__file__).resolve().parent / "assets" / "watermark_logo.png"
    use_wm_logo = bool(watermark and wm_logo.exists())
    if watermark and not use_wm_logo:
        # Fallback brand bug (text) if the pixel logo asset is missing.
        # Drawn with textfile= so the path works regardless of the working directory.
        wm_file = workdir / "watermark.txt"
        wm_file.write_text(BRAND_HANDLE, encoding="utf-8")
        # fontfile: Windows Arial Bold here, DejaVu/Liberation on Linux runners (cloud CI)
        _wm_fonts = [r"C:\Windows\Fonts\arialbd.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                     "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
        _wm_f = next((f for f in _wm_fonts if Path(f).exists()), "")
        _wm_ff = f"fontfile='{_wm_f.replace(':', chr(92) + ':')}':" if _wm_f else ""
        vf += (",drawtext=" + _wm_ff + "textfile=watermark.txt:fontsize=30:"
               "fontcolor=white@0.78:borderw=2:bordercolor=black@0.55:x=34:y=36")
    if has_captions:
        vf += ",ass=captions.ass"
    if use_wm_logo:
        vf += "[basev]"
    else:
        vf += "[v]"

    filter_parts = [vf]
    cmd = [
        FFMPEG, "-y", "-hide_banner", "-loglevel", "error",
        "-ss", f"{max(0.0, start):.3f}", "-t", f"{max(0.2, duration):.3f}",
        "-i", str(source.resolve()),
    ]
    audio_maps: list[str]
    if voiceover:
        # Explicit human voiceover mixed over the gameplay (source audio stays under it).
        cmd += ["-i", str(voiceover.resolve())]
        filter_parts.append(
            "[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,aformat=channel_layouts=stereo[game];"
            "[1:a]loudnorm=I=-14:TP=-1.5:LRA=11,aformat=channel_layouts=stereo[vo];"
            "[game][vo]amix=inputs=2:duration=first:weights='0.35 0.65'[base]"
        )
        base_label = "[base]"
    else:
        # Original source audio only: gentle game punch (compress + loudness) then true peak guard.
        punch = "acompressor=threshold=0.12:ratio=3:attack=8:release=160:makeup=2.0," if audio_punch else ""
        # Fades: 18 ms in so a cut never starts with a click; a short fade-out over
        # the last 120 ms so the clip doesn't end on a hard waveform edge.
        fade_in = "afade=t=in:st=0:d=0.018,"
        fade_out = f"afade=t=out:st={max(0.0, duration - 0.12):.3f}:d=0.12,"
        filter_parts.append(
            f"[0:a]{punch}{fade_in}loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,"
            f"{fade_out}alimiter=limit=0.97:attack=5:release=60[base]"
        )
        base_label = "[base]"

    # Signature sting on the outro card (delayed to the freeze-frame start).
    if outro and outro_sfx and duration > 6.0:
        stinger = make_stinger(workdir / "stinger.wav")
        cmd += ["-i", str(stinger.resolve())]
        stinger_idx = 2 if voiceover else 1
        delay_ms = int(max(0.0, duration - 1.3) * 1000)
        filter_parts.append(
            f"[{stinger_idx}:a]adelay={delay_ms}|{delay_ms},volume=0.85[sfx];"
            f"{base_label}[sfx]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97:attack=5:release=60[a]"
        )
    else:
        filter_parts.append(f"{base_label}alimiter=limit=0.97:attack=5:release=60[a]")
    audio_maps = ["-map", "[a]"]

    if use_wm_logo:
        # Pixel logo watermark: overlay the transparent PNG top-left (branding + source credit).
        wm_idx = cmd.count("-i")
        cmd += ["-i", str(wm_logo.resolve())]
        filter_parts.append(f"[{wm_idx}:v]scale=-1:56[wmimg]")
        filter_parts.append("[basev][wmimg]overlay=x=28:y=28[v]")

    cmd += ["-filter_complex", ";".join(filter_parts), "-map", "[v]"] + audio_maps
    cmd += ["-c:a", "aac", "-b:a", "160k", "-ar", "48000"]
    cmd += ["-shortest", "-movflags", "+faststart"]

    def venc_args(enc: str) -> list[str]:
        if enc == "h264_amf":
            return ["-c:v", "h264_amf", "-quality", "quality", "-b:v", "12M", "-maxrate", "16M", "-bufsize", "24M"]
        if enc == "h264_nvenc":
            return ["-c:v", "h264_nvenc", "-preset", "p4", "-tune", "hq", "-rc", "vbr", "-cq", "21",
                    "-b:v", "0", "-maxrate", "16M", "-bufsize", "24M"]
        if enc == "h264_qsv":
            return ["-c:v", "h264_qsv", "-preset", "medium", "-b:v", "12M", "-maxrate", "16M", "-bufsize", "24M"]
        preset = {"high": "medium", "draft": "veryfast"}.get(quality, "medium")
        crf = {"high": "19", "draft": "23"}.get(quality, "19")
        return ["-c:v", "libx264", "-preset", preset, "-crf", crf]

    chosen = encoder_auto if encoder_choice == "auto" else ("h264_amf" if encoder_choice == "amf" else "libx264")
    cmd += venc_args(chosen) + ["-pix_fmt", "yuv420p", "-r", str(fps), str(tmp_output.resolve())]

    p = run(cmd, cwd=workdir, timeout=1800)
    if p.returncode != 0 and chosen != "libx264" and encoder_choice == "auto":
        # Hardware encoder can be unavailable depending on driver/GPU; fall back silently.
        cmd2 = cmd[:]
        idx = cmd2.index("-c:v")
        idx_end = cmd2.index("-pix_fmt")
        cmd2[idx:idx_end] = venc_args("libx264")
        p = run(cmd2, cwd=workdir, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg render failed:\n{p.stderr[-1500:]}")
    shutil.move(str(tmp_output), str(output_file))


# ---------------------------------------------------------------------------
# Whole-idea metrics (what the approval board rates clips on)
# ---------------------------------------------------------------------------
_IDEA_STOP = set(
    "the a an and or but to of in on at for is it he she they we you i my your his her that this "
    "with by from as be was were are been being have has had do does did not no yes so just like "
    "what wait oh well okay ok then than there here out up down off over into about you're i'm im "
    "it's that's he's she's they're we're don't doesn't didn't can't won't isn't aren't wasn't "
    "have has had been being will would could should all any some one two get got go going know "
    "think right yeah sure hey man bro dude actually basically literally".split()
)
_IDEA_FILLERS = {"uh", "uhh", "uhhh", "um", "umm", "ummm", "hm", "hmm", "hmmm", "mm", "mmm", "eh", "ah",
                 "like", "basically", "literally", "actually", "whatever", "anyway"}
_IDEA_OPENERS = ("and ", "but ", "so ", "then ", "because ", "which ", "also ", "plus ", "or ", "for ",
                 "to ", "of ", "with ", "that's ", "it's ", "it ", "he ", "she ", "they ", "this ", "that ",
                 "there ", "well ", "like ", "yeah ", "okay ", "ok ", "no ", "yes ")


def idea_metrics(segments: list[dict] | None, start: float, end: float) -> dict:
    """Shape of the spoken idea inside [start, end): complete sentence(s), clean edges, fillers."""
    lines = clip_transcript_lines(segments, start, end)
    full = " ".join(lines).strip()
    words = re.findall(r"[A-Za-z']+", full)
    lw = [w.lower() for w in words]
    content = [w for w in lw if len(w) >= 3 and w not in _IDEA_STOP]
    filler = sum(1 for w in lw if w in _IDEA_FILLERS)
    first = lines[0].lstrip("> ").strip() if lines else ""
    first_l = first.lower()
    starts_clean = bool(first) and not first[:1].islower() and not first_l.startswith(_IDEA_OPENERS)
    last = lines[-1].strip() if lines else ""
    ends_terminal = bool(re.search(r"[.!?…][\"'’”)\]]*\s*$", last))
    return {"cues": len(lines), "words": len(words), "content_words": len(content),
            "sentences": len(re.findall(r"[.!?…]+", full)), "ends_terminal": ends_terminal,
            "starts_clean": starts_clean, "filler_ratio": round(filler / max(1, len(words)), 3),
            "question": "?" in full}


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------
def _has_audio(video: Path) -> bool:
    p = run([FFMPEG, "-hide_banner", "-i", str(video)])
    return "Audio:" in p.stderr


def process_video(args: argparse.Namespace, video: Path) -> Path:
    started = time.time()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    job_dir = Path(args.output).resolve() / f"{video.stem}_{stamp}"
    clips_dir = job_dir / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n=== {video.name} ===")
    duration = probe_duration(video)
    print(f"duration: {duration:.1f}s")

    transcript_path = Path(args.transcript) if args.transcript else None
    if transcript_path is None:
        # Auto-discover a transcript next to the video; skip JSON that isn't transcript-shaped
        # (a sidecar like <video>.json may be job settings, not captions).
        for candidate in (video.with_suffix(".srt"), video.with_suffix(".vtt"), video.with_suffix(".json"),
                          video.with_suffix(".captions.json"), video.with_suffix(".transcript.json")):
            if not candidate.exists():
                continue
            if candidate.suffix == ".json":
                try:
                    probe = json.loads(candidate.read_text(encoding="utf-8-sig"))
                except Exception:
                    continue
                if not (isinstance(probe, list) or (isinstance(probe, dict) and isinstance(probe.get("segments"), list))):
                    continue
            transcript_path = candidate
            break
    segments: list[dict] | None = None
    if transcript_path:
        segments = parse_transcript(transcript_path)
        print(f"transcript: {transcript_path.name} ({len(segments)} segments)")
    elif args.auto_transcribe:
        segments = maybe_auto_transcribe(video, job_dir)
        if segments:
            print(f"auto-transcript: {len(segments)} segments")

    if _has_audio(video):
        mono = extract_mono_audio(video)
        levels = audio_levels(mono, sr=16000, hop=0.5)
    else:
        print("  (no audio stream; detecting from captions only)")
        levels = np.zeros(0, dtype=np.float64)
    # Lean toward the kind of moments that got approved before (and away from denied ones).
    history = None
    if not getattr(args, "no_history", False):
        history = learn_history(Path(__file__).resolve().parent / "daily_clips" / "appdata" / "Pending approval")
        if history:
            print(f"history: {history['n_approved']} approved / {history['n_denied']} denied clips")
    source_title = _clean_source_title(getattr(args, "source_title", None) or "")
    source_channel = ""
    try:
        _meta_p = video.parent / (video.stem + ".meta.json")
        if _meta_p.exists():
            _md = json.loads(_meta_p.read_text(encoding="utf-8"))
            source_channel = str(_md.get("channel") or _md.get("uploader") or "").strip().lower()
        m_rc = re.search(r"recut-([A-Za-z0-9_-]{11})-", video.stem)
        if not source_channel and m_rc:
            for _mf in video.parent.glob("*.meta.json"):
                if _mf.name.lower() == f"{m_rc.group(1)}.meta.json".lower():
                    _md = json.loads(_mf.read_text(encoding="utf-8"))
                    source_channel = str(_md.get("channel") or _md.get("uploader") or "").strip().lower()
                    break
    except Exception:
        source_channel = ""
    highlights = detect_clips(
        duration=duration,
        levels=levels,
        hop=0.5,
        segments=segments,
        clip_len=args.clip_length,
        min_clip_len=args.min_clip_length,
        max_clips=args.clips,
        min_gap=args.min_gap,
        history=history,
        source_title=source_title,
        channel=source_channel,
    )
    source_description = getattr(args, "source_description", "") or ""
    if not highlights:
        raise RuntimeError("No clips found (video may be too short).")

    encoder_auto = detect_encoder()
    manifest_clips: list[dict] = []
    voiceover = Path(args.voiceover) if args.voiceover else None
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", video.stem).strip("-").lower()[:32] or "clip"
    game_key = args.game.lower()

    for idx, hl in enumerate(highlights, 1):
        clip_name = f"{idx:02d}_{slug}.mp4"
        clip_path = clips_dir / clip_name
        workdir = job_dir / f".work_{idx:02d}"
        workdir.mkdir(parents=True, exist_ok=True)

        # Hook + outro
        hook_lines: list[str] | None = None
        if args.no_hook:
            hook_lines = None
        elif args.hook:
            hook_lines = wrap_hook_text(args.hook)
        else:
            hook_lines = auto_hook(segments, hl["start"], hl["end"], layout=args.layout)
        outro = None if args.no_outro else BRAND_NAME.upper()
        # Narrated clips are original work: the source audio is muted and a
        # natural-voice commentary track (from the transcript) is the only audio.
        vo_path: Path | None = voiceover
        narration_text: str | None = None
        if not vo_path and getattr(args, "narrate", False):
            try:
                narration_text = narration_script(segments, hl["start"], hl["end"],
                                                   source_title=source_title)
                if narration_text:
                    vo_path = write_narration(workdir, narration_text, args.narrate_voice)
                    print(f"  narration: {narration_text[:120]}")
            except Exception as exc:
                print(f"  narration failed ({exc}); keeping original audio")
                vo_path = None
                narration_text = None

        # Trim the capture so the outro card sits on the frozen last frame.
        outro_s = 0.0 if not outro else 1.3
        outro_s = min(outro_s, max(0.0, hl["duration"] - 3.0))
        capture = hl["duration"] - outro_s
        # If there are no captions in a clip, the hook still deserves to show.
        cues = caption_cues(segments, hl["start"], hl["start"] + capture, keep_profanity=args.keep_profanity)
        kw_text = ", ".join(hl["keywords"]) or "audio energy only"
        if args.list:
            print(f"  [{idx}] {hl['start']:.1f}-{hl['end']:.1f}s peak {hl['peak']:.1f}s score {hl['score']:.2f} "
                  f"kw: {kw_text}")
            print(f"      hook: {' / '.join(hook_lines) if hook_lines else '-'}")
            print(f"      captions: {' | '.join(c['text'] for c in cues) or '-'}")
            list_ideas = title_ideas(hl["keywords"], hook_lines, args.game,
                                     source_title=source_title,
                                     lines=clip_transcript_lines(segments, hl["start"], hl["end"]),
                                     description=getattr(args, "source_description", "") or "")
            manifest_clips.append({
                "index": idx, "file": f"clips/{clip_name}", "start": hl["start"], "end": hl["end"],
                "duration": hl["duration"], "peak": hl["peak"], "score": hl["score"], "energy": hl["energy"],
                "keywords": hl["keywords"], "hook": " ".join(hook_lines) if hook_lines else None,
                "history_bias": hl.get("history_bias", 0.0),
                "idea": idea_metrics(segments, hl["start"], hl["end"]),
                "captions_burned": False, "captions_text_in_srt": bool(cues),
                "title_ideas": list_ideas,
                "title": list_ideas[0] if list_ideas else "",
                "description": description_for(args.game, hl["keywords"], source_title=source_title),
                "hashtags": " ".join(GAME_HASHTAGS.get(game_key, GAME_HASHTAGS["gaming"])),
            })
            continue
        has_ass = False
        if not args.no_captions and (cues or hook_lines or outro):
            has_ass = write_ass(
                cues,
                hl["duration"],
                workdir / "captions.ass",
                hook_lines=hook_lines,
                outro=outro,
                hook_duration=args.hook_seconds,
                font=args.font,
            )

        kw_text = ", ".join(hl["keywords"]) or "audio energy only"
        print(f"rendering clip {idx}/{len(highlights)}: {hl['start']:.1f}-{hl['end']:.1f}s "
              f"(score {hl['score']:.2f}, peak {hl['peak']:.1f}s, keywords: {kw_text})")
        if hook_lines:
            print(f"  hook: {' / '.join(hook_lines)}")
        try:
            render_clip(
                source=video,
                start=hl["start"],
                duration=capture,
                output_file=clip_path,
                workdir=workdir,
                layout=args.layout,
                fps=args.fps,
                has_captions=has_ass,
                hook_text=" ".join(hook_lines) if hook_lines else None,
                outro=outro,
                voiceover=vo_path,
                encoder_choice=args.encoder,
                encoder_auto=encoder_auto,
                quality=args.quality,
                audio_punch=not args.no_audio_punch,
                caption_bar=not args.no_caption_bar,
                outro_sfx=not getattr(args, "no_outro_sfx", False),
                watermark=not getattr(args, "no_watermark", False),
            )
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        dub_info: dict | None = None
        if getattr(args, "dub_sync", False) and segments:
            try:
                import dub_sync
                dub_info = dub_sync.dub_clip(clip_path, segments, hl["start"], hl["start"] + capture,
                                             voice=getattr(args, "dub_voice", None) or __import__("narrate").VOICE,
                                             out_path=clip_path)
                print(f"  dub-sync: {dub_info.get('dub_cues')} cue(s) placed on lip timing "
                      f"(avg tempo {dub_info.get('avg_tempo')})")
            except Exception as exc:
                dub_info = None
                print(f"  dub-sync failed ({exc}); keeping original audio")

        srt_written = write_clip_srt(segments, hl["start"], hl["start"] + capture, clip_path.with_suffix(".srt"), keep_profanity=args.keep_profanity)
        if not srt_written and clip_path.with_suffix(".srt").exists():
            clip_path.with_suffix(".srt").unlink()

        hooks_text = [" ".join(hook_lines)] if hook_lines else []
        ideas = title_ideas(hl["keywords"], hooks_text, args.game,
                            source_title=source_title,
                            lines=clip_transcript_lines(segments, hl["start"], hl["end"]),
                            description=getattr(args, "source_description", "") or "")
        hashtags = GAME_HASHTAGS.get(game_key, GAME_HASHTAGS["gaming"])
        description = description_for(args.game, hl["keywords"], source_title=source_title,
                                      title=ideas[0] if ideas else "")
        manifest_clips.append(
            {
                "index": idx,
                "file": f"clips/{clip_name}",
                "start": hl["start"],
                "end": hl["end"],
                "duration": hl["duration"],
                "peak": hl["peak"],
                "score": hl["score"],
                "energy": hl["energy"],
                "keywords": hl["keywords"],
                "hook": hooks_text[0] if hooks_text else None,
                "history_bias": hl.get("history_bias", 0.0),
                "idea": idea_metrics(segments, hl["start"], hl["end"]),
                "watermark": not getattr(args, "no_watermark", False),
                "source_title": source_title,
                "captions_burned": has_ass,
                "captions_text_in_srt": srt_written,
                "censor_profanity": not args.keep_profanity,
                "title_ideas": ideas,
                "title": ideas[0] if ideas else "",
                "description": description,
                "hashtags": " ".join(hashtags),
                "narrated": bool(narration_text),
                "narration": narration_text,
                "dub_synced": bool(dub_info),
                "dub": ({"cues": dub_info.get("dub_cues"), "avg_tempo": dub_info.get("avg_tempo"),
                         "voice": dub_info.get("voice")} if dub_info else None),
            }
        )

    manifest = {
        "brand": BRAND_NAME,
        "source": str(video),
        "game": args.game,
        "duration": round(duration, 2),
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "settings": {
            "clips": args.clips,
            "clip_length": args.clip_length,
            "min_clip_length": args.min_clip_length,
            "min_gap": args.min_gap,
            "layout": args.layout,
            "fps": args.fps,
            "quality": args.quality,
            "captions": not args.no_captions,
            "censor_profanity": not args.keep_profanity,
            "dry_run": bool(args.list),
            "watermark": not getattr(args, "no_watermark", False),
            "auto_hook": not (args.no_hook or args.hook),
            "outro": not args.no_outro,
            "transcript": str(transcript_path) if transcript_path else None,
            "voiceover": str(voiceover) if voiceover else None,
            "narrate": bool(getattr(args, "narrate", False)),
            "audio": ("narrated: original source audio muted, natural-voice commentary track is the audio"
                      if getattr(args, "narrate", False) else
                      "original source audio only; no synthetic/TTS voices"),
        },
        "clips": manifest_clips,
    }
    (job_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # uploads.csv: import to YouTube Studio -> Create -> Upload videos (bulk) after adding clips.
    with open(job_dir / "uploads.csv", "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(["Clip", "Title", "Description", "Tags", "Shorts", "Made for kids", "Visibility"])
        for c in manifest_clips:
            tags = " ".join(t.lstrip("#") for t in c["hashtags"].split())
            w.writerow([f"clips/{Path(c['file']).name}", c["title"], c["description"], tags, "Yes", "No", "Unlisted"])

    review = [
        f"# {BRAND_NAME} — clip review: {video.name}",
        "",
        f"- Game: **{args.game}**",
        f"- Source duration: {duration:.1f}s",
        f"- Clips: {len(manifest_clips)}",
        "- Audio: original source audio only (no AI/TTS voices)",
        "",
        "| # | File | In | Out | Peak | Score | Hook | Keywords |",
        "|---|------|----|-----|------|-------|------|----------|",
    ]
    for c in manifest_clips:
        review.append(
            f"| {c['index']} | `{c['file']}` | {c['start']:.1f}s | {c['end']:.1f}s | {c['peak']:.1f}s | "
            f"{c['score']:.2f} | {c['hook'] or '-'} | {', '.join(c['keywords']) or 'energy'} |"
        )
    review += [
        "",
        "## Post checklist",
        "",
        "1. Watch each clip in `clips/` — keep the ones where the play actually lands; delete the rest.",
        "2. Open `uploads.csv` (YouTube Studio → Create → Upload videos → select all clips, then paste rows) "
        "or copy a title/description from `manifest.json` yourself.",
        "3. Swap in your own hook/title if the auto one is off: `--hook \"YOUR HOOK\"` re-renders it.",
        "4. Optional: add your own recorded voiceover (`--voiceover your_mic.wav`) — never AI TTS.",
        "5. Upload as Shorts (vertical, <3 min) + the same file to Facebook Reels; same handle every time.",
        "",
    ]
    (job_dir / "review.md").write_text("\n".join(review), encoding="utf-8")
    print(f"done in {time.time() - started:.1f}s -> {job_dir}")
    return job_dir


def collect_inputs(input_path: Path) -> list[Path]:
    if input_path.is_dir():
        return sorted(p for p in input_path.iterdir() if p.suffix.lower() in VIDEO_EXTS)
    if not input_path.exists():
        raise FileNotFoundError(input_path)
    return [input_path]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Crit & Quip high-energy gameplay clipper (natural audio only).")
    parser.add_argument("input", help="Local video file or folder of recordings (OBS capture recommended)")
    parser.add_argument("--transcript", help="Optional .srt/.vtt/.json transcript for caption burning + keyword scoring")
    parser.add_argument("--source-title", default="", help="Original video title (used for creator-aware title ideas)")
    parser.add_argument("--source-description", default="", help="Source video description (longform: keeps titles on-topic)")
    parser.add_argument("--no-history", action="store_true", help="Ignore approve/deny history when scoring moments")
    parser.add_argument("--auto-transcribe", action="store_true", help="Try local faster-whisper if installed")
    parser.add_argument("--game", default="gaming", choices=sorted(GAME_HASHTAGS.keys()))
    parser.add_argument("--clips", type=int, default=3, help="Max clips per video (default 3)")
    parser.add_argument("--clip-length", type=float, default=28.0, help="Target seconds per clip (default 28)")
    parser.add_argument("--min-clip-length", type=float, default=12.0, help="Clips will not be trimmed below this length (default 12)")
    parser.add_argument("--min-gap", type=float, default=4.0, help="Minimum gap seconds between selected clips")
    parser.add_argument("--layout", choices=["blur", "crop"], default="blur", help="9:16 layout: blurred background or center crop")
    parser.add_argument("--fps", type=int, default=60, help="Output frame rate (default 60)")
    parser.add_argument("--quality", choices=["high", "draft"], default="high", help="high = x264 medium/crf19, draft = fast preview")
    parser.add_argument("--hook", default=None, help="Top-of-screen hook text shown at clip start (default: auto-picked from captions)")
    parser.add_argument("--no-hook", action="store_true", help="Do not add a hook line at the start of clips")
    parser.add_argument("--hook-seconds", type=float, default=2.4, help="How long the hook stays on screen (default 2.4s)")
    parser.add_argument("--no-outro", action="store_true", help="Do not append the frozen-frame end card")
    parser.add_argument("--no-outro-sfx", action="store_true", help="Do not play the signature outro sting")
    parser.add_argument("--no-caption-bar", action="store_true", help="Do not darken the caption zone behind the captions")
    parser.add_argument("--no-watermark", action="store_true", help="Do not draw the @critandquip brand bug in the top-left corner")
    parser.add_argument("--no-audio-punch", action="store_true", help="Skip the game-mix compressor (loudness only)")
    parser.add_argument("--font", default="Arial Black", help="Caption/hook font family (installed with Windows; default Arial Black)")
    parser.add_argument("--voiceover", default=None, help="Optional narration audio file; REPLACES the game audio (mutes the source)")
    parser.add_argument("--narrate", action="store_true",
                        help="Narrated clip (original work): mute the source audio and add a natural-voice commentary track from the transcript")
    parser.add_argument("--narrate-voice", default=None, help="edge-tts Neural voice for --narrate (default en-US-AndrewMultilingualNeural)")
    parser.add_argument("--dub-sync", action="store_true",
                        help="Timing-matched AI dub: replace spoken lines with a synthetic voice placed on the original speech/lip timing")
    parser.add_argument("--dub-voice", default=None, help="Voice for --dub-sync (default curated natural voice)")
    parser.add_argument("--encoder", choices=["auto", "amf", "x264"], default="auto", help="Video encoder (auto uses AMD AMF on RX 7600 if available)")
    parser.add_argument("--no-captions", action="store_true", help="Disable caption/subtitle burning")
    parser.add_argument("--keep-profanity", action="store_true", help="Do not soften profanity in burned-in captions/hooks (default: censored)")
    parser.add_argument("--list", action="store_true", help="Dry run: print chosen clips, hooks and captions without rendering")
    parser.add_argument("--output", default=str(Path(__file__).resolve().parent / "output"), help="Output root directory")
    args = parser.parse_args(argv)

    input_path = Path(args.input)
    try:
        inputs = collect_inputs(input_path)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    if not inputs:
        print("error: no video files found", file=sys.stderr)
        return 1

    failed = 0
    for video in inputs:
        if video.suffix.lower() not in VIDEO_EXTS:
            print(f"skipping non-video: {video.name}")
            continue
        try:
            process_video(args, video)
        except Exception as exc:
            failed += 1
            print(f"ERROR processing {video}: {exc}", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
