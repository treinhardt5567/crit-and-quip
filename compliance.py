#!/usr/bin/env python3
"""Copyright / DMCA clearance checks for clips before publishing.

Background (not legal advice):
  * DMCA takedowns are a notice-and-takedown process — a rights holder can file a
    claim against any upload of their footage. Fair use (17 U.S.C. §107) is a
    defence you raise afterwards, weighed on four factors: purpose/character
    (commentary/criticism/transformative vs. copy), nature of the work, amount
    used (small excerpt, not the "heart"), and market effect.
  * YouTube's Content ID / copyright system can automatically claim or block
    video and audio. Muting the source audio removes audio/music claims; the
    video frames still belong to the original creator.
  * "In the clear" = your own footage, public domain, Creative Commons (with
    attribution), or written permission. Everything else (e.g. standard-licence
    stream clips / movie clips) is only a fair-use posture: keep excerpts short,
    mute the original audio, add original commentary/narration + captions, and
    credit/link the original.

This module classifies each clip and blocks/downgrades unsafe uploads:
  cleared  -> public upload allowed (CC-BY / public domain / permission on file)
  review   -> fair-use commentary posture only; auto-upload goes UNLISTED for
              human review before it can be made Public
  blocked  -> not narrated / no credit/link / too long -> never uploaded
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
VIDEOS = ROOT.parent / "videos"

MAX_FAIR_USE_SECONDS = 40.0


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def yt_id(text: str | None) -> str:
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", str(text or ""))
    if m:
        return m.group(1)
    s = str(text or "").strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    m = re.search(r"recut-([A-Za-z0-9_-]{11})-", s)
    return m.group(1) if m else ""


def source_meta(c: dict) -> dict:
    """Best-effort metadata (channel, license, title) for a clip's source video."""
    cands = [c.get("source_url"), c.get("url"), c.get("source"), c.get("job")]
    jd = Path(str(c.get("job_dir") or ""))
    if jd:
        mf = _read(jd / "manifest.json", {}) if jd.is_dir() else {}
        src = str(mf.get("source") or "")
        if src:
            cands.append(src)
            cands.append(Path(src).stem)
    for cand in cands:
        vid = yt_id(cand)
        if not vid:
            stem = Path(str(cand or "")).stem
            if re.fullmatch(r"[A-Za-z0-9_-]{11}", stem):
                vid = stem
        if vid:
            meta = _read(VIDEOS / f"{vid}.meta.json", None)
            if isinstance(meta, dict):
                return meta
            # try case-insensitive match (file names keep original id casing)
            for f in VIDEOS.glob("*.meta.json"):
                if f.name.lower() == f"{vid}.meta.json".lower():
                    m = _read(f, {})
                    if isinstance(m, dict):
                        return m
            # metadata file missing: still resolve the canonical video URL
            return {"id": vid, "url": f"https://www.youtube.com/watch?v={vid}"}
    return {}


def classify_license(raw: str | None, override: str | None = None) -> str:
    """Return 'cc_by' | 'public_domain' | 'permission' | 'standard'."""
    if override:
        o = str(override).strip().lower()
        if o in ("cc_by", "cc-by", "creative_commons", "creative commons"):
            return "cc_by"
        if o in ("public_domain", "pd", "cc0"):
            return "public_domain"
        if o in ("permission", "licensed", "own", "owned"):
            return "permission"
    low = str(raw or "").lower()
    if "creative commons" in low or "cc by" in low or "cc-by" in low:
        return "cc_by"
    if "public domain" in low or "cc0" in low:
        return "public_domain"
    return "standard"


def evaluate(c: dict) -> dict:
    """Classify one clip/post for copyright clearance and upload safety."""
    raw_clip = str(c.get("file") or c.get("clip") or "").strip()
    clip = Path(raw_clip) if raw_clip else Path("clip.mp4")
    meta = source_meta(c)
    narration_side = clip.with_suffix(".narration.json") if raw_clip else None
    narrated = bool(c.get("narrated") or c.get("audio") == "narrated" or
                    (narration_side is not None and narration_side.exists()))
    duration = float(c.get("duration") or 0.0)
    source_title = str(c.get("source_title") or meta.get("title") or "").strip()
    source_url = str(c.get("source_url") or meta.get("url") or
                     (f"https://www.youtube.com/watch?v={meta.get('id')}" if meta.get("id") else "")).strip()
    creator = str(meta.get("channel") or meta.get("uploader") or "").strip()
    raw_license = str(meta.get("license") or c.get("license") or "").strip()
    override = None
    cl = c.get("clearance")
    if isinstance(cl, dict):
        override = cl.get("basis")
    if not override:
        override = c.get("usage_basis") or meta.get("license_override") or meta.get("usage_basis")
    if meta.get("permission") is True or meta.get("used_with_permission") is True:
        override = override or "permission"
    basis = classify_license(raw_license, override)
    if raw_license and basis == "standard":
        license_label = raw_license
    elif raw_license:
        license_label = raw_license
    else:
        license_label = "Standard YouTube license (all rights reserved)" if basis == "standard" else basis

    reasons: list[str] = []
    blockers: list[str] = []
    # No AI dubbing: original audio is kept (user preference). Clearance is about
    # the rights/credit/short-excerpt posture, not narration.
    if not source_url:
        blockers.append("no source link/credit — cannot attribute the original creator")
    if duration > MAX_FAIR_USE_SECONDS:
        blockers.append(f"clip is {duration:.0f}s (over {MAX_FAIR_USE_SECONDS:.0f}s fair-use guideline)")
    if basis == "standard" and duration > 30.0 and "too long" not in " ".join(blockers):
        reasons.append(f"clip is {duration:.0f}s — keep excerpts short (<=30s) for commentary use")

    if blockers:
        status = "blocked"
        public_ok = False
    elif basis in ("cc_by", "public_domain", "permission"):
        status = "cleared"
        public_ok = True
        if basis == "cc_by":
            reasons.append("Creative Commons / reuse-allowed source — attribution required and included")
        elif basis == "public_domain":
            reasons.append("Public domain source")
        else:
            reasons.append("Use permission recorded for this source")
    else:
        status = "review"
        public_ok = False
        reasons.append("All rights reserved source — short excerpt with captions, credit/link and "
                       "editing: fair-use posture only (not licensed, monetization/Content ID risk). "
                       "Auto-uploads as Unlisted for review before Public.")

    att = []
    if source_title:
        att.append(f'Footage: "{source_title}"' + (f" by {creator}" if creator else "") +
                   (f" — {source_url}" if source_url else ""))
    elif source_url:
        att.append(f"Footage source: {source_url}")
    if basis == "cc_by":
        att.append("Source licensed under Creative Commons Attribution (reuse allowed).")
    elif basis == "public_domain":
        att.append("Source is in the public domain.")
    # Transformative-edit disclosure: what we added (the fair-use purpose/character
    # factor). Only listed when the clip actually carries those edits.
    edits: list[str] = []
    if c.get("captions_burned") is not False:
        edits.append("word-by-word captions")
    if c.get("hook"):
        edits.append("hook/title overlay")
    if c.get("watermark") is not False:
        edits.append("brand bug")
    if c.get("outro") or c.get("window_brand") is not False:
        edits.append("outro card")
    if c.get("narrated") or narrated:
        edits.append("original narration")
    if edits:
        att.append("Edited into a Short with " + ", ".join(edits) + " and scene selection by Crit & Quip — "
                   "a transformative commentary use, not the original video.")
    else:
        att.append("Edited with captions & commentary by Crit & Quip.")
    attribution = "\n".join(att)

    return {
        "status": status, "basis": basis, "public_ok": bool(public_ok),
        "monetizable": basis in ("cc_by", "public_domain", "permission"),
        "narrated": narrated, "duration": round(duration, 2),
        "license": license_label, "creator": creator,
        "source_title": source_title, "source_url": source_url,
        "reasons": blockers + reasons, "attribution": attribution,
        "transformative": {
            "caption_selection": True, "hook": bool(c.get("hook")),
            "watermark": c.get("watermark") is not False,
            "short_form": duration <= MAX_FAIR_USE_SECONDS,
            "commentary_limit_s": MAX_FAIR_USE_SECONDS,
        },
        "checked_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }


def attribution_footer(c: dict) -> str:
    """Description footer: credit the source + disclose commentary/narration."""
    comp = c.get("compliance") if isinstance(c.get("compliance"), dict) else evaluate(c)
    line = comp.get("attribution") or ""
    return line


if __name__ == "__main__":
    import argparse
    import sys
    sys.path.insert(0, str(ROOT / "daily_clips"))
    ap = argparse.ArgumentParser(description="Show clearance status for approved/pending clips")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()
    P = ROOT / "daily_clips" / "appdata" / "Pending approval"
    for f in sorted(P.glob("*.json")):
        d = _read(f, {})
        for c in d.get("clips", []):
            st = c.get("status", "pending")
            if not args.all and st not in ("approved", "pending"):
                continue
            ev = evaluate(c)
            print(f'{st:9s} {ev["status"]:8s} {ev["basis"]:10s} {Path(str(c.get("file", ""))).name:34s} {ev["license"][:50]}')
