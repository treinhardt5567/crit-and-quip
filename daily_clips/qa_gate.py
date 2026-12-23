"""QA gate for uploads: only upload clips that pass the editor's checks."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

APP = Path(__file__).resolve().parent / "appdata"
POSTS = APP / "Posts"
FFPROBE = shutil.which("ffprobe") or r"C:\Program Files\Krita (x64)\bin\ffprobe.exe"


def _read(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _parse_srt(path):
    raw = open(path, encoding="utf-8-sig", errors="replace").read()
    lines = raw.replace("\r\n", "\n").split("\n")

    def sec(t):
        t = t.strip().replace(",", ".")
        h, mm, ss = t.split(":")
        return int(h) * 3600 + int(mm) * 60 + float(ss)

    out = []
    i = 0
    while i < len(lines):
        if re.match(r"^\s*\d+\s*$", lines[i]):
            i += 1
            if i < len(lines) and "-->" in lines[i]:
                a, b = lines[i].split("-->")
                i += 1
                txt = []
                while i < len(lines) and lines[i].strip() != "":
                    txt.append(lines[i].strip())
                    i += 1
                try:
                    out.append((sec(a.strip().split()[0]), sec(b.strip().split()[0]), " ".join(txt)))
                except Exception:
                    pass
        else:
            i += 1
    return out


def _bad_reasons_from_report(key, title, source, start, end):
    report_path = APP / "logs" / "editor_office_report.json"
    rep = _read(report_path, {}) or {}
    # duplicate pairs
    for p in rep.get("duplicates", {}).get("near_duplicate_examples", []) or []:
        for side in ("a", "b"):
            s = p.get(side, {})
            if s.get("source") == source and abs(float(s.get("start", -999)) - float(start)) < 0.6 and abs(float(s.get("end", -999)) - float(end)) < 0.6:
                return f"near-duplicate subtitle pair ({p.get('similarity')})"
    # repeated titles
    for g in rep.get("duplicates", {}).get("repeated_title_examples", []) or []:
        if (title or "").strip().lower() == (g.get("title") or "").strip().lower():
            return "repeated title group (possible duplicate)"
    return None


def clip_ok(key):
    """Return (ok, reason)."""
    post_path = POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', key)}.json"
    entry = _read(post_path, None)
    if not isinstance(entry, dict):
        return False, "post draft missing"
    clip = Path(str(entry.get("clip") or ""))
    if not clip.exists():
        return False, "clip file missing"
    # technical quality
    try:
        r = subprocess.run([FFPROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(clip)],
                           capture_output=True, text=True, timeout=20)
        j = json.loads(r.stdout)
        v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), None)
        a = next((s for s in j.get("streams", []) if s.get("codec_type") == "audio"), None)
        if not v or not a:
            return False, "no video/audio stream"
        if (v.get("width"), v.get("height")) != (1080, 1920):
            return False, f"bad resolution {v.get('width')}x{v.get('height')}"
        fr = v.get("avg_frame_rate") or v.get("r_frame_rate", "0/1")
        n, dn = fr.split("/")
        fps = int(n) / int(dn) if int(dn) else 0
        if abs(fps - 60) > 1:
            return False, f"bad fps {fps}"
        dur = float(j.get("format", {}).get("duration") or 0)
        if dur < 6 or dur > 60:
            return False, f"bad duration {dur}"
        br = int(j.get("format", {}).get("bit_rate") or 0)
        if br and br < 800_000:
            return False, f"low bitrate {br/1e6:.2f}Mbps"
    except Exception as ex:
        return False, f"ffprobe failed: {ex}"
    srt = clip.with_suffix(".srt")
    if not srt.exists():
        return False, "missing SRT"
    try:
        cues = _parse_srt(str(srt))
    except Exception as ex:
        return False, f"SRT parse failed: {ex}"
    if not cues:
        return False, "empty SRT"
    if any(b <= a for a, b, _ in cues):
        return False, "bad cue timing"
    if any(b[0] < a[0] - 0.02 for a, b in zip(cues, cues[1:])):
        return False, "out-of-order cues"
    if any(a[1] > b[0] + 0.05 for a, b in zip(cues, cues[1:])):
        return False, "overlapping cues"
    dur = float(entry.get("duration") or 0) or dur
    last = max(b for _, b, _ in cues)
    if dur and (dur - last) > max(3.0, 0.25 * dur):
        return False, "missing subs at end"
    words = " ".join(t for _, _, t in cues).split()
    if dur >= 8 and len(words) / dur < 0.6:
        return False, "sparse subtitles"
    title = entry.get("title") or ""
    lead = title.split("—")[0].strip()
    if len(lead.split()) < 2:
        return False, "weak title lead"
    dup_reason = _bad_reasons_from_report(key, title, entry.get("source_title"), entry.get("start"), entry.get("end"))
    if dup_reason:
        return False, dup_reason
    return True, "ok"


def filter_due(due):
    """Filter a list of due tuples (prio, day, key) to QA-clean ones, returning (clean, skipped)."""
    clean = []
    skipped = []
    for item in due:
        key = item[2] if isinstance(item, (tuple, list)) else item
        ok, reason = clip_ok(key)
        if ok:
            clean.append(item)
        else:
            skipped.append((key, reason))
    return clean, skipped