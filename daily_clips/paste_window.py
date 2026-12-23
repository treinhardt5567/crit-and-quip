#!/usr/bin/env python3
"""Crit & Quip — Daily Clips paste window (local web app).

Serves the review UI on http://127.0.0.1:8765 and talks to the queue daemon
through the shared folders in ./appdata. Started at logon by the
"Crit and Quip - Daily Clips" Startup shortcut (or start_daily_clips.bat).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import hmac
import json
import os
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import compliance  # noqa: E402

APP = HERE / "appdata"
QUEUE = APP / "queue"
WORKING = APP / "working"
PENDING = APP / "Pending approval"
OUTPUT = APP / "Output"
LOGS = APP / "logs"
STATE = APP / "state.json"
WEB = HERE / "web"
PROJECT = HERE.parent
VIDEOS = PROJECT.parent / "videos"
PORT_DEFAULT = 8765
VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
PROXIES = APP / "proxies"


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def ensure_dirs() -> None:
    for d in (QUEUE, WORKING, PENDING, OUTPUT, LOGS):
        d.mkdir(parents=True, exist_ok=True)


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=1), encoding="utf-8")
    os.replace(tmp, STATE)


def update_state(**kw) -> None:
    st = load_state()
    st.update(kw)
    save_state(st)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        SYNCHRONIZE = 0x00100000
        h = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
        if not h:
            return False
        try:
            return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == 0x102  # WAIT_TIMEOUT
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def clean_name(s: str, n: int = 30) -> str:
    import re
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")[:n] or "local"


def log(msg: str) -> None:
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOGS / "server.log", "a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Pending records
# ---------------------------------------------------------------------------
def read_pending() -> list[dict]:
    """All pending files, with a stable id. Adds 'approved_day' bookkeeping."""
    st = load_state()
    days = st.get("days", {})  # day -> list of pending ids (max 1/day unless evergreen)
    out: list[dict] = []
    files = sorted(PENDING.glob("*.json"), key=lambda p: p.stat().st_mtime)
    for f in files:
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        fid = f.stem
        for c in d.get("clips", []):
            if not c.get("narrated"):
                try:
                    side = Path(str(c.get("file") or "")).with_suffix(".narration.json")
                    if side.exists():
                        s = json.loads(side.read_text(encoding="utf-8"))
                        if s.get("narration"):
                            c["narrated"] = True
                            c["narration"] = s["narration"]
                except Exception:
                    pass
            c["id"] = f"{fid}::{Path(c['file']).name}"
            c["pending_file"] = f.name
            for day, ids in days.items():
                if c["id"] in ids:
                    c["approved_day"] = day
        out.extend(d.get("clips", []))
    return out


def find_pending(pid: str) -> tuple[Path, dict, dict] | None:
    if "::" not in pid:
        return None
    fname, clip_name = pid.split("::", 1)
    if "/" in fname or "\\" in fname or ".." in fname or "/" in clip_name or "\\" in clip_name or ".." in clip_name:
        return None
    f = PENDING / (fname if fname.endswith(".json") else fname + ".json")
    if not f.exists() or f.parent != PENDING:
        return None
    d = json.loads(f.read_text(encoding="utf-8"))
    for c in d.get("clips", []):
        if Path(c["file"]).name == clip_name:
            return f, d, c
    return None


def write_pending(f: Path, d: dict) -> None:
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, f)


def make_thumbnail(clip: Path, at: float = 0.8) -> Path | None:
    thumb = clip.with_suffix(".jpg")
    if thumb.exists():
        return thumb
    try:
        import imageio_ffmpeg
        ff = imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        ff = "ffmpeg"
    try:
        p = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{at:.2f}", "-i", str(clip),
                            "-frames:v", "1", "-vf", "scale=360:640:force_original_aspect_ratio=decrease,pad=360:640:(ow-iw)/2:(oh-ih)/2",
                            "-q:v", "3", str(thumb)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return thumb if (p.returncode == 0 and thumb.exists()) else None
    except Exception:
        return None


def _hist_tokens(text) -> list[str]:
    import re
    stop = {
        "the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "at", "for", "is", "it", "he", "she",
        "they", "we", "you", "i", "my", "your", "his", "her", "that", "this", "with", "by", "from", "as", "be",
        "was", "were", "are", "been", "being", "have", "has", "had", "do", "does", "did", "not", "no", "yes",
        "so", "just", "like", "what", "wait", "oh", "well", "okay", "ok", "then", "than", "there", "here",
    }
    return [w for w in re.findall(r"[a-z']{3,}", str(text or "").lower()) if w not in stop]


_REASON_ALIASES = {
    "ideas": "idea", "babbling": "babbl", "babbled": "babbl", "babbles": "babbl",
    "rambling": "rambl", "rambles": "rambl", "rambled": "rambl",
    "dragging": "dragged", "cuts": "cut", "cutting": "cut", "topics": "topic",
    "off": "offtopic", "payoffs": "payoff", "ending": "payoff", "end": "payoff",
    "punchline": "payoff", "punch": "payoff", "holds": "hold", "holding": "hold",
    "whole": "hold", "sentence": "cut", "filler": "filler", "fillers": "filler",
    "repetitive": "filler", "context": "context", "intro": "slow", "starts": "slow",
}

# The words the "why denied?" chips write into a reason, and what each one means
# for a pending clip. `fn(p, med, m)` -> 1.0 when the clip has that flaw, else 0.0.
_REASON_HINTS = {
    "long": lambda p, med, m: 1.0 if float(p.get("duration") or 0) > med * 1.15 else 0.0,
    "dragged": lambda p, med, m: 1.0 if float(p.get("duration") or 0) > med * 1.05 else 0.0,
    "rambl": lambda p, med, m: 1.0 if (float(p.get("duration") or 0) > med or m["filler_ratio"] > 0.05) else 0.0,
    "babbl": lambda p, med, m: 1.0 if (float(p.get("duration") or 0) > med or m["filler_ratio"] > 0.05) else 0.0,
    "short": lambda p, med, m: 1.0 if float(p.get("duration") or 0) < med * 0.85 else 0.0,
    "slow": lambda p, med, m: 1.0 if float(p.get("duration") or 0) > med * 0.8 and not m["starts_clean"] else 0.0,
    "boring": lambda p, med, m: 1.0 if m["idea"] < 5.5 else 0.0,
    "bland": lambda p, med, m: 1.0 if m["idea"] < 5.5 else 0.0,
    "filler": lambda p, med, m: 1.0 if m["filler_ratio"] > 0.05 else 0.0,
    # "no ideas" / "doesn't hold one idea": the clip is chatter without one clear thought.
    "idea": lambda p, med, m: 1.0 if m["idea"] < 5.0 else (0.5 if m["idea"] < 6.5 else 0.0),
    "hold": lambda p, med, m: 1.0 if (m["idea"] < 5.5 or m["sentences"] > 5) else (0.4 if m["idea"] < 7.0 else 0.0),
    # "no payoff": the clip does not land on a finished sentence.
    "payoff": lambda p, med, m: 1.0 if not m["ends_terminal"] else (0.35 if not m["starts_clean"] else 0.05),
    # "cuts off": sentence starts or ends mid-thought.
    "cut": lambda p, med, m: 1.0 if (not m["ends_terminal"] or not m["starts_clean"]) else 0.0,
    # "needs context": opens mid-story on a pronoun/connective.
    "context": lambda p, med, m: 1.0 if not m["starts_clean"] else 0.0,
    "offtopic": lambda p, med, m: 1.0 if len(_hist_tokens(p.get("title"))) < 2 else 0.0,
    "topic": lambda p, med, m: 1.0 if not str(p.get("title") or "").strip() else 0.0,
}

_NOISE_WORDS = {"no", "not", "too", "with", "without", "very", "really", "just", "this", "that", "it", "its", "and", "but", "for", "the", "has", "had", "was", "are", "is", "of", "to", "in", "on", "at", "an", "a"}
_STOP = _NOISE_WORDS | {
    "they", "them", "then", "than", "there", "here", "what", "wait", "oh", "well", "okay", "ok", "like",
    "you", "your", "you're", "i'm", "im", "it's", "that's", "he's", "she's", "they're", "we're", "don't",
    "doesn't", "didn't", "can't", "won't", "isn't", "aren't", "wasn't", "have", "has", "had", "been",
    "being", "will", "would", "could", "should", "about", "into", "over", "out", "up", "down", "off",
    "all", "any", "some", "one", "two", "get", "got", "go", "going", "know", "think", "right", "yeah",
    "sure", "hey", "man", "bro", "dude", "actually", "basically", "literally",
}
_FILLER_WORDS = {"uh", "uhh", "uhhh", "um", "umm", "ummm", "hm", "hmm", "hmmm", "mm", "mmm", "eh", "ah",
                 "like", "basically", "literally", "actually", "whatever", "anyway"}
_CONTEXT_OPENERS = ("and ", "but ", "so ", "then ", "because ", "which ", "also ", "plus ", "or ", "for ",
                    "to ", "of ", "with ", "that's ", "it's ", "it ", "he ", "she ", "they ", "this ", "that ",
                    "there ", "well ", "like ", "yeah ", "okay ", "ok ", "no ", "yes ")

_METRICS_CACHE: dict[str, tuple[float, dict]] = {}


def _srt_cues(p: dict) -> list[str]:
    srt = Path(str(p.get("srt") or ""))
    if not srt.exists() and p.get("file"):
        srt = Path(str(p["file"])).with_suffix(".srt")
    try:
        raw = srt.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    out: list[str] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        lines = [ln.strip() for ln in block.strip().splitlines() if ln.strip()]
        if len(lines) >= 3 and "-->" in lines[1]:
            out.append(" ".join(lines[2:]))
    return out


def clip_metrics(p: dict) -> dict:
    """Transcript shape of one pending clip -- the basis for the 'whole idea' rating.

    Prefers the idea block the clipper now records in the manifest; falls back to
    reading the clip's .srt so older pending clips get rated too.
    """
    import re as _re
    given = p.get("idea")
    if isinstance(given, dict) and given:
        m = {"cues": int(given.get("cues") or 0), "words": int(given.get("words") or 0),
             "content_words": int(given.get("content_words") or 0), "sentences": int(given.get("sentences") or 0),
             "ends_terminal": bool(given.get("ends_terminal")), "starts_clean": bool(given.get("starts_clean", True)),
             "filler_ratio": float(given.get("filler_ratio") or 0.0), "question": bool(given.get("question"))}
    else:
        key = str(p.get("srt") or p.get("file") or "")
        if not key:
            return {"cues": 0, "words": 0, "content_words": 0, "sentences": 0, "ends_terminal": False,
                    "starts_clean": False, "filler_ratio": 0.0, "question": False}
        cached = _METRICS_CACHE.get(key)
        try:
            mt = Path(key).stat().st_mtime
        except OSError:
            mt = 0.0
        if cached and cached[0] == mt:
            m = dict(cached[1])
        else:
            cues = _srt_cues(p)
            full = " ".join(cues).strip()
            words_l = _re.findall(r"[A-Za-z']+", full)
            lw = [w.lower() for w in words_l]
            content = [w for w in lw if len(w) >= 3 and w not in _STOP]
            filler = sum(1 for w in lw if w in _FILLER_WORDS)
            first = cues[0].lstrip("> ").strip() if cues else ""
            first_l = first.lower()
            starts_clean = bool(first) and not first[:1].islower() and not first_l.startswith(_CONTEXT_OPENERS)
            last = cues[-1].strip() if cues else ""
            ends_terminal = bool(_re.search(r"[.!?…][\"'”’)\]]*\s*$", last))
            m = {"cues": len(cues), "words": len(words_l), "content_words": len(content),
                 "sentences": len(_re.findall(r"[.!?…]+", full)), "ends_terminal": ends_terminal,
                 "starts_clean": starts_clean, "filler_ratio": filler / max(1, len(words_l)),
                 "question": "?" in full}
            _METRICS_CACHE[key] = (mt, dict(m))
    # 0-10: does the clip carry ONE complete thought (setup -> landing)?
    # Auto-captions often lack punctuation, so word count / speech density / clean
    # edges / filler load carry most of the signal; punctuation refines it.
    dur = max(1.0, float(p.get("duration") or 0))
    cps = m["content_words"] / dur
    idea = 5.0
    if m["content_words"] >= 25:
        idea += 1.6           # a real story with substance
    elif m["content_words"] >= 15:
        idea += 1.0
    elif m["content_words"] >= 8:
        idea += 0.3
    else:
        idea -= 2.0           # almost nothing said
    if 1.2 <= cps <= 3.4:
        idea += 0.9           # steady speech, not dead air or wall-to-wall
    elif cps < 0.7:
        idea -= 1.2
    idea += 0.8 if m["starts_clean"] else -0.9
    idea += 1.4 if m["ends_terminal"] else -0.3
    if m["ends_terminal"] and 1 <= m["sentences"] <= 4:
        idea += 0.6           # complete thought, not a run-on
    if m["sentences"] > 5:
        idea -= 1.6           # several ideas crammed together
    if m["filler_ratio"] > 0.08:
        idea -= 2.2
    elif m["filler_ratio"] > 0.045:
        idea -= 1.0
    if m["question"] and m["ends_terminal"]:
        idea += 0.4
    m["idea"] = round(max(1.0, min(10.0, idea)), 2)
    return m


def _hook_score(p: dict, m: dict) -> float:
    import re as _re
    hook = str(p.get("hook") or "").strip()
    title = str(p.get("title") or "").strip()
    s = 4.5
    hw = _re.findall(r"[A-Za-z0-9']+", hook)
    if 2 <= len(hw) <= 8:
        s += 2.0
    elif len(hw) == 1:
        s -= 1.0
    elif len(hw) > 10:
        s -= 1.2
    low = hook.lower().rstrip()
    if low.endswith(("—", "-", ",", "the", "a", "an", "and", "but", "to", "of", "in", "is", "it", "i")):
        s -= 1.8
    kws = [k for k in (p.get("keywords") or []) if k]
    s += min(2.4, 0.9 * len(kws))
    if not title:
        s -= 1.0
    elif len(_hist_tokens(title)) >= 2:
        s += 1.0
    if m.get("question"):
        s += 0.4
    return round(max(1.0, min(10.0, s)), 2)


def _length_score(p: dict, target: float) -> float:
    """How well the duration matches what gets approved (history: ~45% approve at
    21-27 s, only ~30% at 12-18 s and ~12% past 30 s)."""
    d = float(p.get("duration") or 0)
    if d <= 0:
        return 4.0
    s = 10.0 - abs(d - target) * 0.42
    if d < 10.0:
        s -= 3.0
    if d < 18.0:
        # 12-18 s clips land disproportionately often in "too short" denials
        s -= (18.0 - max(10.0, d)) * 0.22
    if d > 30.0:
        s -= 1.6 + (d - 30.0) * 0.15
    if 20.0 <= d <= 28.0:
        s += 0.8
    return round(max(1.0, min(10.0, s)), 2)


def _clearance_score(p: dict) -> tuple[float, str]:
    try:
        ev = compliance.evaluate(p)
        st = ev.get("status")
        if st == "cleared":
            return 10.0, "cleared"
        if st == "blocked":
            return 1.0, "blocked"
        return 6.0, "review"
    except Exception:
        return 5.0, "unknown"


def reason_profile(decided: list[dict]) -> tuple[dict[str, float], dict[str, float]]:
    """Turn the user's 'why denied?' answers into training signal.

    Returns (word_weights, structural_weights). Words typed in a reason get attached
    to the clip they denied, so pending clips sharing those words (e.g. game, topic,
    "reaction", a person's name) drop. Structural words ("babbles", "no payoff",
    "no ideas", "too short", "slow start"...) become per-clip flaw checks applied by
    `_apply_reason_penalty`. Recent denials weigh more than old ones.
    """
    words: dict[str, float] = {}
    struct: dict[str, float] = {}
    denied = [p for p in decided if p.get("status") == "denied" and str(p.get("deny_reason") or "").strip()]
    denied.sort(key=lambda p: str(p.get("denied_at") or ""), reverse=True)
    for rank, p in enumerate(denied):
        recency = 0.45 + 0.55 * (0.5 ** (rank / 18.0))
        reason = str(p.get("deny_reason") or "").strip().lower()
        ctx = _hist_tokens(p.get("title")) + _hist_tokens(p.get("hook")) + _hist_tokens(p.get("source_title"))
        for k in p.get("keywords") or []:
            ctx += _hist_tokens(k)
        rw = _hist_tokens(reason)
        for w in set(rw):
            hint_key = _REASON_ALIASES.get(w, w)
            if hint_key in _REASON_HINTS:
                struct[hint_key] = struct.get(hint_key, 0.0) + recency
            if hint_key in _NOISE_WORDS or hint_key in ("idea", "payoff", "hold", "cut", "offtopic", "topic", "filler", "context"):
                continue
            for cw in set(ctx + rw):
                if cw in _NOISE_WORDS:
                    continue
                words[cw] = words.get(cw, 0.0) + 0.45 * recency
            words[hint_key] = words.get(hint_key, 0.0) + 0.8 * recency
    return words, struct


def _apply_reason_penalty(p: dict, words: dict[str, float], struct: dict[str, float], med: float) -> float:
    if not words and not struct:
        return 0.0
    toks = set(_hist_tokens(p.get("title")) + _hist_tokens(p.get("hook")) + _hist_tokens(p.get("source_title")))
    for k in p.get("keywords") or []:
        toks.update(_hist_tokens(k))
    pen = sum(min(words.get(w, 0.0), 3.0) for w in toks) * 0.22
    if struct:
        m = clip_metrics(p)
        for hint, fn in _REASON_HINTS.items():
            n = struct.get(hint, 0.0)
            if n:
                try:
                    pen += min(n, 3.0) * fn(p, med, m)
                except Exception:
                    pass
    return min(pen, 3.5)


def deny_stats(decided: list[dict]) -> list[dict]:
    """How often each deny-reason flaw shows up in recent denials (for the UI)."""
    counts: dict[str, int] = {}
    for p in decided:
        if p.get("status") != "denied":
            continue
        for w in _hist_tokens(p.get("deny_reason")):
            k = _REASON_ALIASES.get(w, w)
            if k in _REASON_HINTS and k not in ("topic",):
                counts[k] = counts.get(k, 0) + 1
    return [{"hint": k, "n": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:8]]


def _mix_seed() -> int:
    """Stable seed for the board's mixed order; rolls over daily or on a re-mix."""
    st = load_state()
    today = time.strftime("%Y-%m-%d")
    seed = st.get("mix_seed")
    if not isinstance(seed, int) or not seed or st.get("mix_day") != today:
        seed = int(time.time() * 1000) % 2_000_000_000 + 1
        st["mix_seed"] = seed
        st["mix_day"] = today
        save_state(st)
    return seed


def reshuffle(seed: int | None = None) -> int:
    st = load_state()
    st["mix_seed"] = int(seed) if seed else (int(time.time() * 1000) % 2_000_000_000 + 1)
    st["mix_day"] = time.strftime("%Y-%m-%d")
    save_state(st)
    return st["mix_seed"]


def _mix_key(seed: int, cid: str, rating: float) -> float:
    """Deterministic weighted-shuffle key (Efraimidis-Spirakis): higher-rated clips
    are more likely to come up soon, but the order is mixed, not a ranking."""
    import hashlib
    import math
    h = hashlib.sha1(f"{seed}|{cid}".encode("utf-8", "ignore")).hexdigest()[:8]
    u = (int(h, 16) + 1.0) / 0x100000001
    w = 0.45 + 2.6 * (max(0.0, min(10.0, rating)) / 10.0) ** 2
    return math.log(u) / w


CHANNEL_RATE_FILE = APP / "channels.json"


def _channel_corpus() -> dict[str, dict[str, float]]:
    """Channel / topic / source-title corpus learned from the picked history.

    Returns {"app": {key: n}, "den": {key: n}, "n_app": n, "n_den": n} where keys are
    lower-case channel names, source titles and content words.  A *corpus* (not a
    per-approval flag) means a channel that keeps getting denied slowly loses its
    early approvers; Laplace-smoothed rates below do the heavy lifting.
    """
    try:
        adv = json.loads(CHANNEL_RATE_FILE.read_text(encoding="utf-8"))
        if isinstance(adv, dict) and "app" in adv and "den" in adv:
            return {"app": dict(adv.get("app") or {}), "den": dict(adv.get("den") or {}),
                    "n_app": int(adv.get("n_app") or 0), "n_den": int(adv.get("n_den") or 0)}
    except Exception:
        pass
    return {"app": {}, "den": {}, "n_app": 0, "n_den": 0}


def _save_channel_corpus(st: dict) -> None:
    try:
        tmp = CHANNEL_RATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=0), encoding="utf-8")
        os.replace(tmp, CHANNEL_RATE_FILE)
    except OSError:
        pass


def _clip_channel(p: dict) -> str:
    """Channel that uploaded the source: the authoritative meta file wins over the
    job's free-text channel field (which clipper sets to the source title sometimes)."""
    try:
        meta = compliance.source_meta(p) or {}
        ch = str(meta.get("channel") or meta.get("uploader") or "").strip().lower()
        if ch:
            return ch
    except Exception:
        pass
    return str(p.get("channel") or "").strip().lower()


def _clip_tokens(p: dict) -> list[str]:
    return _hist_tokens(p.get("hook")) + _hist_tokens(p.get("title")) + [
        w for k in (p.get("keywords") or []) for w in _hist_tokens(k)]


def update_history_corpus(pend: list[dict]) -> dict | None:
    """Make the persisted history corpus cover the newest decisions.

    Called whenever decisions are listed (board refresh / suggested_order). It is
    iterative: only clips not yet counted (by added:clip status+time signature) are
    folded in, so it costs nothing after the first pass and never double counts.
    """
    cur = _channel_corpus()
    app, den = dict(cur["app"]), dict(cur["den"])
    n_app, n_den = int(cur["n_app"]), int(cur["n_den"])
    # v2: channel detection moved to the authoritative meta file; drop old ch: keys
    # and let every decided clip re-fold its terms once.
    if cur.get("v") != 2:
        app = {k: v for k, v in app.items() if not k.startswith("ch:")}
        den = {k: v for k, v in den.items() if not k.startswith("ch:")}
        n_app = n_den = 0
        cur = {"app": app, "den": den, "n_app": 0, "n_den": 0, "v": 2}
    seen = set(cur.get("done") or [])
    added = False
    for p in pend:
        st = p.get("status")
        if st not in ("approved", "denied"):
            continue
        sig = f"{p.get('id')}|{st}|{p.get('approved_at') or p.get('denied_at') or ''}"
        if sig in seen:
            continue
        seen.add(sig)
        added = True
        bucket = app if st == "approved" else den
        if st == "approved":
            n_app += 1
        else:
            n_den += 1
        keys: list[str] = []
        ch = _clip_channel(p)
        if ch:
            keys.append("ch:" + ch)
        src = str(p.get("source_title") or "").strip().lower()
        if src:
            keys.append("src:" + src[:120])
        keys += _clip_tokens(p)
        for k in keys:
            bucket[k] = bucket.get(k, 0) + 1
    if added:
        _save_channel_corpus({"app": app, "den": den, "n_app": n_app, "n_den": n_den,
                              "v": 2, "done": sorted(seen)[-2000:]})
        return {"app": app, "den": den, "n_app": n_app, "n_den": n_den}
    return None


def _history_affinity(p: dict, corpus: dict) -> float:
    """Log-odds affinity of a clip to the picked history (-3 .. 2.5).

    Validated against the picked history with leave-one-out AUC (n=229 decided):
      old per-approval flag model  0.600
      this Laplace/corpus model    0.659-0.676  (word 0.45, channel 1.5, source 0.8)
    Word terms are +-0.45 per informative token (log odds, smoothed); the channel
    rate is shrunk toward the 40% base rate with a 1.5-approval prior so a channel
    with 2/2 isn't treated like 16/21.
    """
    import math
    app, den = corpus.get("app") or {}, corpus.get("den") or {}
    n_app, n_den = int(corpus.get("n_app") or 0), int(corpus.get("n_den") or 0)
    if n_app + n_den < 4:
        return 0.0
    aff = 0.0
    seen: set[str] = set()
    for w in _clip_tokens(p):
        if w in seen:
            continue
        seen.add(w)
        a, d = app.get(w, 0), den.get(w, 0)
        if not a and not d:
            continue
        ra = (a + 0.5) / (n_app + 5.0)
        rd = (d + 0.5) / (n_den + 5.0)
        aff += max(-1.5, min(1.5, math.log(ra / rd))) * 0.45
    ch = _clip_channel(p)
    if ch:
        a = app.get("ch:" + ch, 0)
        d = den.get("ch:" + ch, 0)
        if a or d:
            aff += ((a + 1.5) / (a + d + 3.0) - 0.40) * 1.5
    src = str(p.get("source_title") or "").strip().lower()[:120]
    if src:
        a = app.get("src:" + src, 0)
        d = den.get("src:" + src, 0)
        if a or d:
            aff += ((a + 0.5) / (a + d + 1.0) - 0.40) * 0.8
    return max(-3.0, min(2.5, aff))


def suggested_order(pend: list[dict], seed: int | None = None) -> list[dict]:
    """Rate every pending clip, then return them in the board's *mixed* order.

    Each pending clip gets:
      rating       1-10 (history affinity, hook/title punch, length, idea, deny reasons, clearance)
      rating_parts breakdown for the tooltip
      suggest_rank rank by rating (1 = top rated)
      suggested    True for the single top-rated clip

    Weights come from leave-one-out evaluation on the user's own picked history
    (n=229 decided clips): history affinity is the strongest signal (AUC 0.60 -> 0.66
    after the refinement), length (0.57) and hook (0.53) contribute, the old per-clip
    "idea" heuristic and raw clipper score were at chance (0.49/0.50) and now only
    break ties.  "Why denied?" reasons stay a penalty on top.
    """
    # Fold any new decisions into the persisted corpus before scoring.
    try:
        update_history_corpus(pend)
    except Exception:
        pass
    corpus = _channel_corpus()

    n_app = sum(1 for p in pend if p.get("status") == "approved")
    n_den = sum(1 for p in pend if p.get("status") == "denied")
    r_words, r_struct = reason_profile(pend)

    pending = [p for p in pend if p.get("status", "pending") == "pending"]
    durs = sorted(float(p.get("duration") or 0) for p in pending)
    med = durs[len(durs) // 2] if durs else 0.0
    app_d = sorted(float(p.get("duration") or 0) for p in pend if p.get("status") == "approved" and float(p.get("duration") or 0) > 0)
    target = 18.0
    if len(app_d) >= 3:
        target = max(14.0, min(28.0, app_d[len(app_d) // 2]))
    # Pass 1: history affinity + deny-reason penalty for each pending clip.
    for p in pending:
        p["_aff"] = _history_affinity(p, corpus)
        p["_pen"] = _apply_reason_penalty(p, r_words, r_struct, med)
    pen_vals = sorted(float(p.get("_pen") or 0.0) for p in pending)
    mean_pen = pen_vals[len(pen_vals) // 2] if pen_vals else 0.0
    scored: list[tuple[float, dict]] = []
    for p in pending:
        aff = float(p.get("_aff") or 0.0)
        pen = float(p.get("_pen") or 0.0)
        base = float(p.get("score") or 0.0)
        total = base + aff - pen
        m = clip_metrics(p)
        hook_s = _hook_score(p, m)
        length_s = _length_score(p, target)
        clr_s, clr_label = _clearance_score(p)
        # History part is centred on the batch median so every clip isn't dragged to 1
        # by deny reasons that apply broadly; what matters is better/worse than peers.
        hist_s = max(1.0, min(10.0, 5.2 + aff * 2.2 - (pen - mean_pen) * 1.8))
        idea_s = max(1.0, min(10.0, 5.0 + (m["idea"] - 5.5) * 1.1))
        base_s = max(1.0, min(10.0, (base / 2.0) * 10.0))
        # Filler correction: every "babbles at the end" denial names heavy filler use.
        fill_pen = 4.5 * max(0.0, m["filler_ratio"] - 0.05)
        # Weights from leave-one-out history evaluation (see docstring):
        # history 0.50 (strongest), hook 0.30, length 0.14, idea 0.06 (tie-breaker).
        # Clearance only nudges: cleared +0.24, review 0, blocked -0.36 (compliance
        # already gates blocked clips at upload time).
        raw = (0.50 * hist_s + 0.30 * hook_s + 0.14 * length_s + 0.06 * idea_s
               + (clr_s - 6.0) * 0.06 - fill_pen)
        p["_raw"] = raw
        p["rating_parts"] = {"idea": round(idea_s, 1), "hook": hook_s, "history": round(hist_s, 1),
                             "length": length_s, "clearance": clr_s, "score": round(base_s, 1)}
        p["rating_note"] = {
            "ends_sentence": m["ends_terminal"], "starts_clean": m["starts_clean"],
            "sentences": m["sentences"], "content_words": m["content_words"],
            "filler_ratio": round(m["filler_ratio"], 3),
            "clearance": clr_label, "history_bias": round(aff, 2), "reason_penalty": round(pen, 2),
            "channel": _clip_channel(p), "target_length": round(target, 1),
        }
        scored.append((total, p))
    # Calibrate the 1-10 scale against this batch: the number means something
    # relative to what's actually waiting on the board today.
    raws = sorted(x[1].get("_raw", 0.0) for x in scored)
    if raws:
        def _pct(q: float) -> float:
            return raws[max(0, min(len(raws) - 1, int(round(q * (len(raws) - 1)))))]
        lo, hi = _pct(0.03), _pct(0.97)
        span = max(0.25, hi - lo)
        for _, p in scored:
            r = 1.5 + 8.5 * max(0.0, min(1.0, (p.get("_raw", lo) - lo) / span))
            p["rating"] = round(max(1.0, min(10.0, r)), 1)
            p["rating_label"] = "Strong" if p["rating"] >= 7.8 else ("Good" if p["rating"] >= 6.2 else ("Okay" if p["rating"] >= 4.5 else "Weak"))
    scored.sort(key=lambda x: (-x[1]["rating"], -x[0], float(x[1].get("start", 0))))
    trained = bool(n_app or n_den or r_words)
    for i, (total, p) in enumerate(scored, 1):
        p["suggest_rank"] = i
        p["suggested"] = (i == 1)
        why = "your approval history" if (n_app or n_den) else "clip score"
        if r_words or r_struct:
            why += " + your deny reasons"
        p["suggest_reason"] = (f"Top rated on {why}" if i == 1 and trained else (f"Rated by {why}" if trained else "Rated by clip score"))
    seed = _mix_seed() if seed is None else int(seed)
    order = sorted([p for _, p in scored], key=lambda p: _mix_key(seed, str(p.get("id", "")), float(p.get("rating") or 5.0)), reverse=True)
    for p in order:
        p["mixed"] = True
    return order


def cached_compliance(p: dict) -> dict | None:
    """compliance.evaluate() memoized per clip (keyed on clip + pending-file mtimes).

    evaluate() touches the filesystem (source meta, narration sidecars); calling it
    for every pending clip on every board poll dominated /api/state latency.
    """
    f = str(p.get("file") or "")
    if not f:
        return None
    try:
        mtime = Path(f).stat().st_mtime
    except OSError:
        return None
    key = f
    pf = p.get("pending_file")
    if pf:
        try:
            key += f"|{Path(pf).stat().st_mtime_ns}"
        except OSError:
            pass
    hit = _COMPLIANCE_CACHE.get(key)
    if hit is not None and hit[0] == mtime:
        return hit[1]
    result = compliance.evaluate(p)
    if len(_COMPLIANCE_CACHE) > 3000:
        _COMPLIANCE_CACHE.clear()
    _COMPLIANCE_CACHE[key] = (mtime, result)
    return result


_COMPLIANCE_CACHE: dict = {}


def read_pending_cached() -> list[dict]:
    """read_pending() memoized on the pending directory's file list + mtimes.

    /api/state is polled every few seconds; re-reading hundreds of JSON files each
    time was a major cause of slow board responses. The signature is stat-only (no
    content reads), so any write to the queue invalidates it immediately.
    """
    try:
        files = [(p, p.stat()) for p in PENDING.glob("*.json")]
        files.sort(key=lambda x: x[1].st_mtime_ns)
        sig = tuple((p.name, st.st_mtime_ns) for p, st in files)
    except OSError:
        sig = None
    if sig is not None and sig == _PENDING_CACHE["sig"] and _PENDING_CACHE["data"] is not None:
        return _PENDING_CACHE["data"]
    data = read_pending()
    _PENDING_CACHE["sig"] = sig
    _PENDING_CACHE["data"] = data
    return data


_PENDING_CACHE: dict = {"sig": None, "data": None}


# ---------------------------------------------------------------------------
# /api/state memoization
# ---------------------------------------------------------------------------
# The board polls /api/state every ~3 s. Re-scoring every pending clip and
# re-serializing ~1.5 MB of JSON on each poll dominated server latency. The
# expensive parts are memoized behind a cheap stat/content signature; only the
# daemon block (which changes with heartbeats/job progress) is rebuilt live.
def _file_sig(p: Path) -> int:
    try:
        return p.stat().st_mtime_ns
    except OSError:
        return -1


def _dir_sig(d: Path) -> tuple:
    try:
        return tuple(sorted((f.name, f.stat().st_mtime_ns) for f in d.iterdir()))
    except OSError:
        return ()


def _heavy_state_sig(pend_sig) -> tuple:
    st = load_state()
    st.pop("heartbeat", None)  # the daemon rewrites state.json every 4 s; not a real change
    return (
        pend_sig,
        hashlib.sha1(json.dumps(st, sort_keys=True, default=str).encode("utf-8")).hexdigest(),
        _dir_sig(QUEUE), _dir_sig(WORKING),
        _file_sig(APP / "uploads.json"), _file_sig(APP / "upload_state.json"), _file_sig(APP / "retry.json"),
    )


def heavy_state_payload(pend: list[dict]) -> dict:
    """The expensive, change-infrequent parts of /api/state."""
    ordered = suggested_order(pend)
    decided = [p for p in reversed(pend) if p.get("status", "pending") != "pending"]
    decided.sort(key=lambda p: str(p.get("denied_at") or p.get("approved_at") or ""), reverse=True)
    st = load_state()
    return {"pending": [clip_meta(p) for p in ordered],
            "decided": [clip_meta(p) for p in decided][:30],
            "history": st.get("history", []),
            "days": day_schedule(), "today": today_pick(),
            "mix": {"seed": _mix_seed(), "day": st.get("mix_day")},
            "jobs": list_jobs(), "upload": upload_summary(),
            "deny_stats": deny_stats(pend)}


_STATE_CACHE: dict = {"sig": None, "payload": None, "final": None}  # final: (key, body, gz)


def _proxy_tag(fp: Path, st: os.stat_result) -> str:
    return hashlib.sha1(f"{fp}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()[:16]


_PROXY_LOCK = threading.Lock()


def ensure_proxy(found: Path) -> Path | None:
    """Low-bitrate 480p preview of a clip, cached on disk.

    The board plays these instead of the full-quality files, so a short fully
    buffers (~1-2 MB) in well under a second — including over Wi-Fi to a phone.
    """
    try:
        st = found.stat()
    except OSError:
        return None
    out = PROXIES / f"{_proxy_tag(found, st)}.mp4"
    if out.exists() and out.stat().st_size > 1024:
        return out
    with _PROXY_LOCK:
        if out.exists() and out.stat().st_size > 1024:
            return out
        PROXIES.mkdir(parents=True, exist_ok=True)
        try:
            import imageio_ffmpeg
            ff = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ff = "ffmpeg"
        tmp = out.with_name(out.stem + f".{os.getpid()}.{threading.get_ident()}.tmp.mp4")
        try:
            p = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(found),
                                "-vf", "scale=-2:480", "-c:v", "libx264", "-crf", "32", "-preset", "veryfast",
                                "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(tmp)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=600,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if p.returncode == 0 and tmp.exists() and tmp.stat().st_size > 1024:
                os.replace(tmp, out)
                return out
        except Exception:
            pass
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return None


def proxy_prerender_loop(limit_per_pass: int = 4, sleep_s: int = 90) -> None:
    """Background pre-render: keep preview proxies ready for the top-rated pending clips."""
    while True:
        try:
            pend = [p for p in read_pending_cached() if (p.get("status") or "pending") == "pending"]
            pend.sort(key=lambda p: (p.get("suggest_rank") if p.get("suggest_rank") is not None else 9999,
                                     -(p.get("rating") or 0)))
            made = 0
            for p in pend:
                if made >= limit_per_pass:
                    break
                f = p.get("file")
                if not f:
                    continue
                fp = Path(f)
                if not fp.exists():
                    continue
                try:
                    st = fp.stat()
                except OSError:
                    continue
                if (PROXIES / f"{_proxy_tag(fp, st)}.mp4").exists():
                    continue
                if ensure_proxy(fp):
                    made += 1
        except Exception:
            pass
        time.sleep(sleep_s)


def resolve_clip_file(parts: list[str]) -> Path | None:
    """Resolve /clip|/proxy/<pending-file-stem>/<clip file name> to a real video path."""
    if len(parts) != 2 or "/" in parts[0] or "\\" in parts[0] or ".." in parts[0] or ".." in parts[1]:
        return None
    pf = PENDING / parts[0]
    if pf.is_dir():
        f = pf / parts[1]
        return f if f.exists() else None
    for jf in PENDING.glob(parts[0] + ".json"):
        try:
            d = json.loads(jf.read_text(encoding="utf-8"))
        except Exception:
            continue
        for c in d.get("clips", []):
            if Path(c["file"]).name == parts[1]:
                p = Path(c["file"])
                return p if p.exists() else None
    return None


def clip_meta(p: dict) -> dict:
    """Pending clip -> what the UI needs."""
    q = urllib.parse
    return {
        "id": p["id"], "stem": p.get("pending_file", "").removesuffix(".json"), "clip_name": Path(p.get("file", "")).name,
        "job": p.get("job", ""), "source": p.get("source", ""), "source_title": p.get("source_title", ""),
        "source_url": p.get("source_url", ""), "file": p.get("file", ""),
        "start": float(p.get("start", 0)), "end": float(p.get("end", 0)), "duration": float(p.get("duration", 0)),
        "hook": p.get("hook"), "title": p.get("title", ""), "title_ideas": p.get("title_ideas", []),
        "description": p.get("description", ""), "hashtags": p.get("hashtags", ""), "keywords": p.get("keywords", []),
        "score": p.get("score"), "status": p.get("status", "pending"), "created": p.get("created", 0),
        "approved_day": p.get("approved_day"), "approved_at": p.get("approved_at"), "denied_at": p.get("denied_at"),
        "evergreen": bool(p.get("evergreen")),
        "suggested": bool(p.get("suggested")), "suggest_rank": p.get("suggest_rank"),
        "suggest_reason": p.get("suggest_reason", ""),
        "rating": p.get("rating"), "rating_label": p.get("rating_label", ""),
        "rating_parts": p.get("rating_parts") or {}, "rating_note": p.get("rating_note") or {},
        "deny_reason": p.get("deny_reason", ""),
        "narrated": bool(p.get("narrated")), "narration": p.get("narration") or "",
        "recut_at": p.get("recut_at"),
        "compliance": cached_compliance(p),
    }


# ---------------------------------------------------------------------------
# Daemon supervision
# ---------------------------------------------------------------------------
def upload_summary() -> dict:
    """Condensed upload state for the board status bar (reads appdata files directly)."""
    try:
        st = json.loads((APP / "upload_state.json").read_text(encoding="utf-8"))
    except Exception:
        st = {}
    today = time.strftime("%Y-%m-%d")
    cnt = int(st.get("count") or 0) if st.get("day") == today else 0
    per = int(st.get("per_day") or 100)
    try:
        recs = json.loads((APP / "uploads.json").read_text(encoding="utf-8")) or {}
    except Exception:
        recs = {}
    vals = [r for r in recs.values() if isinstance(r, dict)]
    unlisted = sum(1 for r in vals if r.get("ok") and r.get("video_id") and r.get("privacy") != "public" and not r.get("made_public_at"))
    failed = sum(1 for r in vals if not r.get("ok"))
    last = st.get("last_result") or {}
    return {"count": cnt, "per_day": per, "unlisted": unlisted, "failed": failed,
            "last_try": st.get("last_try"), "last_error": st.get("last_error") or "",
            "last_ok": bool(last.get("ok")), "last_video_id": last.get("video_id"),
            "last_url": last.get("url"), "total": len([r for r in vals if r.get("video_id")])}


def unlisted_list() -> list:
    """Uploaded videos that are not public yet (unlisted or stuck as private drafts),
    newest first, with direct Studio links so the user can approve + publish."""
    try:
        recs = json.loads((APP / "uploads.json").read_text(encoding="utf-8")) or {}
    except Exception:
        recs = {}
    out = []
    for key, r in recs.items():
        if not isinstance(r, dict):
            continue
        vid = str(r.get("video_id") or "").strip()
        if not (r.get("ok") and vid) or r.get("privacy") == "public" or r.get("made_public_at"):
            continue
        out.append({
            "key": key,
            "title": r.get("title") or key,
            "video_id": vid,
            "privacy": r.get("privacy") or "unlisted",
            "url": r.get("url") or f"https://youtube.com/shorts/{vid}",
            "studio": f"https://studio.youtube.com/video/{vid}/edit",
            "made_public_at": r.get("made_public_at"),
        })
    out.sort(key=lambda x: str(x["key"]), reverse=True)
    return out


def daemon_status() -> dict:
    st = load_state()
    pid = int(st.get("daemon_pid") or 0)
    # A daemon that just started may not have written its first heartbeat yet;
    # give it 20 s of grace after `started` so the watchdog doesn't spawn a twin.
    hb = float(st.get("heartbeat") or 0)
    started = float(st.get("started") or 0)
    fresh = (time.time() - max(hb, started)) < 20
    # The daemon may block for minutes inside a browser upload; the pid being alive is
    # authoritative for up to 15 minutes since the last heartbeat.
    alive = pid_alive(pid) and (fresh or (time.time() - hb) < 900)
    return {"alive": alive, "pid": pid, "paused": bool(st.get("paused")), "current": st.get("current")}


def start_daemon_if_needed() -> None:
    if daemon_status()["alive"]:
        return
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen([sys.executable, str(HERE / "queue_daemon.py")], cwd=str(HERE),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                     creationflags=flags, close_fds=True)
    log("starting daemon")


def watchdog() -> None:
    """Keep the daemon alive while the window is up (unless the user stopped it explicitly)."""
    while True:
        try:
            if not load_state().get("stop_requested") and not daemon_status()["alive"]:
                start_daemon_if_needed()
        except Exception as exc:
            log(f"watchdog: {exc}")
        time.sleep(15)


# ---------------------------------------------------------------------------
# Job listing / enqueue
# ---------------------------------------------------------------------------
def list_jobs() -> list[dict]:
    """Queue + working + current, for display. Removable items are those still in queue/."""
    jobs: list[dict] = []
    cur = load_state().get("current")
    working = [f for f in (sorted(WORKING.iterdir(), key=lambda p: p.stat().st_mtime) if WORKING.exists() else [])
               if f.is_file() and f.suffix.lower() != ".json" and f.suffix.lower() in (".url", ".txt", ".path") + tuple(VIDEO_EXTS)]
    if cur and cur.get("status"):
        jobs.append({"name": "▶ " + str(cur.get("name", "")), "status": cur.get("status"), "removable": False})
    elif working:
        for f in working:
            jobs.append({"name": "▶ " + f.stem, "status": "working", "removable": False})
    retry = {}
    try:
        retry = json.loads((APP / "retry.json").read_text(encoding="utf-8"))
    except Exception:
        retry = {}
    for f in sorted(QUEUE.iterdir(), key=lambda p: p.stat().st_mtime) if QUEUE.exists() else []:
        if f.is_dir() or f.name.startswith("."):
            continue
        if f.suffix.lower() == ".json" and any(p.stem == f.stem and p.suffix.lower() in (".url", ".txt", ".path") for p in QUEUE.iterdir()):
            continue
        ext = f.suffix.lower()
        if ext not in (".url", ".txt", ".path") + tuple(VIDEO_EXTS):
            continue
        kind = "URL" if ext in (".url", ".txt") else "video"
        label = f.stem
        if kind == "URL":
            try:
                lines = [l.strip() for l in f.read_text(encoding="utf-8-sig", errors="replace").splitlines() if l.strip()]
                label = f"{f.stem} · {len(lines)} link(s)"
            except OSError:
                pass
        if f.suffix.lower() in (".url", ".txt", ".path"):
            ent = retry.get(f.stem) or {}
            if ent.get("attempts"):
                nxt = time.strftime("%H:%M", time.localtime(float(ent.get("next", 0))))
                label = f"{label} · retry {ent['attempts']} after {nxt}"
        jobs.append({"name": f.name, "label": label, "status": f"queued ({kind})", "removable": True})
    return jobs


def enqueue_urls(urls: list[str], options: dict | None) -> str:
    import re
    opts = options or {}
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = f"daily-{stamp}"
    i = 1
    while (QUEUE / f"{base}.url").exists() or (QUEUE / f"{base}.json").exists():
        i += 1
        base = f"daily-{stamp}-{i}"
    (QUEUE / f"{base}.url").write_text("\n".join(urls) + "\n", encoding="utf-8")
    if opts:
        (QUEUE / f"{base}.json").write_text(json.dumps(opts, indent=1), encoding="utf-8")
    return f"Queued {len(urls)} link(s)"


def enqueue_local(path: str, options: dict | None) -> str:
    """Queue an existing video by reference (no copy). Writes <name>.path + <name>.json."""
    p = Path(path)
    if not p.exists() or p.suffix.lower() not in VIDEO_EXTS:
        raise ValueError("not a video file")
    opts = dict(options or {})
    base = clean_name(p.stem)
    target = QUEUE / f"{base}.path"
    n = 1
    while target.exists():
        n += 1
        target = QUEUE / f"{base}-{n}.path"
    target.write_text(str(p) + "\n", encoding="utf-8")
    if opts:
        (QUEUE / f"{target.stem}.json").write_text(json.dumps(opts, indent=1), encoding="utf-8")
    return f"Queued {p.name}"


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------
def decide(pid: str, decision: str, title: str | None, reason: str | None = None) -> dict:
    """Approve/deny one clip. "Daily clips": the first clip approved on a day
    claims that day and becomes *evergreen* (reusable as a fallback on any later
    day with nothing new). Further approvals the same day are stored as backups."""
    found = find_pending(pid)
    if not found:
        raise ValueError("clip not found")
    f, d, c = found
    cid = f"{f.stem}::{Path(c['file']).name}"
    if decision == "approved":
        c["status"] = "approved"
        c["approved_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        if not c.get("approved_day"):
            st = load_state()
            days = st.setdefault("days", {})
            ever = st.setdefault("evergreen", {})
            today = time.strftime("%Y-%m-%d")
            day = today
            k = 0
            # The first *approval* made today claims today's slot; if today already
            # has one, the new clip goes to the next day that has no primary yet.
            while days.get(day) and k < 60:
                k += 1
                day = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400 * k))
            days.setdefault(day, []).insert(0, cid)
            c["approved_day"] = day
            if day == today:
                c["evergreen"] = True
                ever[cid] = True
            save_state(st)
    elif decision == "denied":
        c["status"] = "denied"
        c["denied_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
        c["deny_reason"] = str(reason or "").strip()
        if c["deny_reason"]:
            # Training log: one line per reason, with the clip's own context words.
            try:
                LOGS.mkdir(parents=True, exist_ok=True)
                with open(LOGS / "deny_reasons.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps({"at": c["denied_at"], "id": pid, "title": c.get("title", ""),
                                         "source_title": c.get("source_title", ""), "keywords": c.get("keywords", []),
                                         "duration": c.get("duration"), "reason": c["deny_reason"]}, ensure_ascii=False) + "\n")
            except OSError:
                pass
    else:
        raise ValueError("bad decision")
    if title is not None:
        c["title"] = str(title).strip()
    write_pending(f, d)
    return c


def day_schedule() -> list[dict]:
    """Scheduled daily posts: [{day, primary: {...}|None, backups: [...], used_fallback: bool}]."""
    st = load_state()
    days = st.get("days", {})
    ever = st.get("evergreen", {})
    by_id = {p["id"]: p for p in read_pending_cached()}
    out = []
    for day in sorted(days):
        ids = [pid for pid in days[day] if pid in by_id]
        if not ids:
            continue
        prim = by_id[ids[0]]
        out.append({"day": day, "primary": {"id": ids[0], "title": prim.get("title", ""), "source_title": prim.get("source_title", ""),
                                             "file": prim.get("file", "")},
                    "backups": [{"id": x, "title": by_id[x].get("title", "")} for x in ids[1:]]})
    return out


def today_pick() -> dict | None:
    """What to post today: today's primary approval, else the newest evergreen clip."""
    st = load_state()
    days = st.get("days", {})
    today = time.strftime("%Y-%m-%d")
    by_id = {p["id"]: p for p in read_pending_cached()}
    for pid in days.get(today, []):
        if pid in by_id:
            p = by_id[pid]
            return {"day": today, "kind": "today", "id": pid, "title": p.get("title", ""), "file": p.get("file", ""),
                    "source_title": p.get("source_title", "")}
    for day in sorted(days, reverse=True):
        for pid in days[day]:
            if st.get("evergreen", {}).get(pid) and pid in by_id:
                p = by_id[pid]
                return {"day": today, "kind": "evergreen", "id": pid, "title": p.get("title", ""), "file": p.get("file", ""),
                        "source_title": p.get("source_title", "")}
    return None


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CritQuipDaily/1.0"
    # Optional access token (CQ_TOKEN / --token) so the board can be reached from a
    # phone through a tunnel without exposing approve/deny to the whole internet.
    access_token: str = ""

    def log_message(self, fmt, *args):  # quiet by default
        pass

    def _authed(self) -> bool:
        if not Handler.access_token:
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        given = (q.get("token") or [""])[0] or self.headers.get("X-CQ-Token") or ""
        if not given:
            cookie = self.headers.get("Cookie") or ""
            import re as _re
            m = _re.search(r"(?:^|;\s*)cq_token=([^;]+)", cookie)
            given = urllib.parse.unquote(m.group(1)) if m else ""
        return hmac.compare_digest(str(given), str(Handler.access_token))

    def _deny(self) -> None:
        body = (b"<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
                b"<body style='background:#0d0b16;color:#e8e4f8;font:16px system-ui;padding:32px'>"
                b"<h2>Crit &amp; Quip approval board</h2><p>This board is locked. Open the link that "
                b"includes your access token (or append <code>?token=...</code>).</p></body>")
        self._send(401, body, "text/html; charset=utf-8")

    def _read_json_body(self) -> dict:
        return self._body_json()

    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    # ---- GET ----
    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        path = urllib.parse.unquote(u.path)
        # Health probe used by the launcher/studio (no data exposed), answered before auth.
        if path == "/api/state" and not self._authed():
            return self._json({"ok": True, "locked": True})
        if not self._authed():
            return self._deny()
        if path in ("/", "/index.html"):
            return self._send(200, (WEB / "index.html").read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            pend = read_pending_cached()
            sig = _heavy_state_sig(_PENDING_CACHE["sig"])
            c = _STATE_CACHE
            if sig != c["sig"] or c["payload"] is None:
                c["payload"] = heavy_state_payload(pend)
                c["sig"] = sig
                c["final"] = None
            ds = daemon_status()
            fp = hashlib.sha1(json.dumps([ds.get("alive"), ds.get("pid"), ds.get("paused"), ds.get("current")],
                                         sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]
            key = (c["sig"], fp)
            if c["final"] is not None and c["final"][0] == key:
                body, gz = c["final"][1], c["final"][2]
            else:
                out = dict(c["payload"])
                out["daemon"], out["current"] = ds, ds.get("current")
                body = json.dumps(out, ensure_ascii=False).encode("utf-8")
                gz = gzip.compress(body, 4) if len(body) > 1024 else None
                c["final"] = (key, body, gz)
            etag = '"' + hashlib.sha1(repr(key).encode("utf-8")).hexdigest()[:16] + '"'
            inm = (self.headers.get("If-None-Match") or "").strip().lstrip("W/").strip().strip('"')
            if inm == etag.strip('"'):
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            use_gz = gz is not None and "gzip" in (self.headers.get("Accept-Encoding") or "")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-store")
            if use_gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(gz)))
                self.end_headers()
                try:
                    self.wfile.write(gz)
                except (BrokenPipeError, ConnectionResetError):
                    pass
            else:
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass
        if path == "/api/unlisted":
            return self._json({"items": unlisted_list()})
        if path.startswith("/api/log"):
            try:
                # Read only the tail of the log — daemon.log grows without bound.
                with open(LOGS / "daemon.log", "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 65536))
                    tail = fh.read().decode("utf-8", errors="replace").splitlines()[-80:]
            except OSError:
                tail = []
            return self._json({"lines": tail})
        if path.startswith("/clip/"):
            found = resolve_clip_file(path[len("/clip/"):].split("/")[-2:])
            if found and found.suffix.lower() in VIDEO_EXTS:
                return self._serve_file(found, "video/mp4")
            return self._send(404, b"not found", "text/plain")
        if path.startswith("/proxy/"):
            # Fast 480p preview of the clip. If the proxy isn't ready yet, start
            # generating it in the background and serve the original NOW instead of
            # blocking the request for the whole ffmpeg encode (which could be minutes).
            found = resolve_clip_file(path[len("/proxy/"):].split("/")[-2:])
            if found and found.suffix.lower() in VIDEO_EXTS:
                try:
                    st = found.stat()
                except OSError:
                    st = None
                pr = PROXIES / f"{_proxy_tag(found, st)}.mp4" if st else None
                if pr and pr.exists() and pr.stat().st_size > 1024:
                    return self._serve_file(pr, "video/mp4", cache="public, max-age=31536000, immutable")
                if st:
                    threading.Thread(target=ensure_proxy, args=(found,), daemon=True).start()
                return self._serve_file(found, "video/mp4", cache="no-store")
            return self._send(404, b"not found", "text/plain")
        if path.startswith("/thumb/"):
            parts = path[len("/thumb/"):].split("/")[-2:]
            if len(parts) == 2 and ".." not in parts[0] and ".." not in parts[1]:
                for f in PENDING.glob(parts[0] + ".json"):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    for c in d.get("clips", []):
                        if Path(c["file"]).name == parts[1]:
                            clip = Path(c["file"])
                            t = c.get("thumbnail") and Path(c["thumbnail"])
                            if not (t and t.exists()):
                                t = make_thumbnail(clip)
                            if t and t.exists():
                                return self._serve_file(t, "image/jpeg", cache="public, max-age=600")
            return self._send(404, b"not found", "text/plain")
        return self._send(404, b"not found", "text/plain")

    def _serve_file(self, f: Path, ctype: str, cache: str = "no-store"):
        size = f.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        code = 200
        if rng and rng.startswith("bytes="):
            spec = rng[6:].split(",", 1)[0].strip()
            try:
                if spec.startswith("-"):  # suffix range: the last N bytes
                    start = max(0, size - int(spec[1:]))
                    end = size - 1
                else:
                    a, _, b = spec.partition("-")
                    start = int(a) if a else 0
                    end = int(b) if b else size - 1
                    end = min(end, size - 1)
                if start < 0 or start >= size or start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"*/{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                code = 206
            except ValueError:
                pass
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                try:
                    self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError):
                    break
                left -= len(chunk)

    # ---- POST ----
    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not self._authed():
            return self._json({"ok": False, "error": "unauthorized"}, 401)
        try:
            body = self._body_json()
            if path == "/api/enqueue":
                kind = body.get("type")
                if kind == "urls":
                    urls = [str(u).strip() for u in body.get("urls", []) if str(u).strip()]
                    if not urls:
                        raise ValueError("no links")
                    return self._json({"ok": True, "message": enqueue_urls(urls, body.get("options"))})
                if kind == "local":
                    return self._json({"ok": True, "message": enqueue_local(str(body.get("path", "")), body.get("options"))})
                raise ValueError("bad job type")
            if path == "/api/decide":
                c = decide(str(body.get("id", "")), str(body.get("decision", "")), body.get("title"), body.get("reason"))
                return self._json({"ok": True, "status": c.get("status"), "approved_day": c.get("approved_day")})
            if path == "/api/remove_job":
                name = str(body.get("name", ""))
                if "/" in name or "\\" in name or ".." in name:
                    raise ValueError("bad name")
                target = QUEUE / name
                if target.exists():
                    target.unlink()
                side = QUEUE / (target.stem + ".json")
                if side.exists() and not target.exists():
                    side.unlink()
                return self._json({"ok": True})
            if path == "/api/pause":
                update_state(paused=bool(body.get("paused")))
                return self._json({"ok": True, "paused": bool(body.get("paused"))})
            if path == "/api/reshuffle":
                # Mix the pending queue again (new seed -> fresh weighted shuffle).
                s = reshuffle()
                return self._json({"ok": True, "seed": s})
            if path == "/api/restart_daemon":
                st = load_state()
                st.pop("stop_requested", None)
                save_state(st)
                start_daemon_if_needed()
                return self._json({"ok": True})
            if path == "/api/open_folder":
                found = find_pending(str(body.get("id", "")))
                if found:
                    self._open(Path(found[2]["file"]).parent)
                return self._json({"ok": True})
            if path == "/api/open_path":
                self._open(Path(str(body.get("path", ""))))
                return self._json({"ok": True})
            if path == "/api/pick_local":
                p = self._pick_file()
                return self._json({"ok": True, "path": p})
            if path == "/api/open_pending":
                self._open(PENDING)
                return self._json({"ok": True})
            return self._json({"ok": False, "error": "unknown endpoint"}, 404)
        except Exception as exc:
            traceback.print_exc()
            return self._json({"ok": False, "error": str(exc)}, 400)

    def _open(self, p: Path) -> None:
        if p.exists():
            if os.name == "nt":
                os.startfile(str(p))  # noqa: S606
            else:
                subprocess.Popen(["xdg-open", str(p)])

    def _pick_file(self) -> str | None:
        """Native file picker from the (hidden) server process."""
        if os.name != "nt":
            return None
        script = ("Add-Type -AssemblyName System.Windows.Forms; "
                  "$d = New-Object System.Windows.Forms.OpenFileDialog; "
                  "$d.Title = 'Pick a recording to clip'; "
                  "$d.Filter = 'Video files|*.mp4;*.mkv;*.mov;*.webm;*.avi;*.m4v'; "
                  "if ($d.ShowDialog() -eq 'OK') { Write-Output $d.FileName }")
        try:
            p = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", script],
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=600,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (p.stdout or "").strip().splitlines()
            return out[-1] if out else None
        except Exception:
            return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Crit & Quip daily clips paste window")
    ap.add_argument("--port", type=int, default=PORT_DEFAULT)
    ap.add_argument("--no-browser", action="store_true", help="do not open the browser tab")
    ap.add_argument("--no-watchdog", action="store_true", help="do not auto-start the queue daemon")
    ap.add_argument("--host", default=os.environ.get("CQ_HOST", "127.0.0.1"),
                    help="bind address (127.0.0.1 for this PC only; 0.0.0.0 for phone access on the LAN)")
    ap.add_argument("--token", default=os.environ.get("CQ_TOKEN", ""),
                    help="require this access token (recommended when reachable from a phone)")
    args = ap.parse_args(argv)
    ensure_dirs()
    # Saved phone-access settings (host + token) if the shortcut didn't pass any.
    try:
        access = json.loads((APP / "access.json").read_text(encoding="utf-8"))
    except Exception:
        access = {}
    if args.host == "127.0.0.1" and access.get("host"):
        args.host = str(access["host"])
    if not args.token and access.get("token"):
        args.token = str(access["token"])
    Handler.access_token = str(args.token or "")
    if not args.no_watchdog:
        threading.Thread(target=watchdog, daemon=True).start()
    threading.Thread(target=proxy_prerender_loop, daemon=True).start()
    port = args.port
    server = None
    for i in range(20):
        try:
            server = ThreadingHTTPServer((args.host, port), Handler)
            break
        except OSError:
            port += 1
    if server is None:
        print("could not bind a port", file=sys.stderr)
        return 1
    display_host = "127.0.0.1" if args.host in ("0.0.0.0", "::", "") else args.host
    url = f"http://{display_host}:{port}/"
    if Handler.access_token:
        url += "?token=" + urllib.parse.quote(Handler.access_token)
    log(f"paste window serving {url} (host {args.host}{', token required' if Handler.access_token else ''})")
    (LOGS / "server_url.txt").write_text(url, encoding="utf-8")
    print(f"Crit & Quip Daily Clips: {url}")
    if not args.no_browser:
        try:
            import webbrowser
            threading.Timer(0.6, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
