#!/usr/bin/env python3
"""Social-media dept: turn approved clips into ready-to-post drafts.

Each approved clip gets one post file in appdata/Posts/ with per-platform
captions (YouTube Shorts, TikTok, X, Instagram) built from its title,
description, hashtags and source. The Studio shows the queue and can mark a
post as posted.
"""
from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import compliance  # noqa: E402

APP = Path(__file__).resolve().parent / "appdata"
PENDING = APP / "Pending approval"
POSTS = APP / "Posts"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def approved_clips() -> list[tuple[Path, dict]]:
    out: list[tuple[Path, dict]] = []
    for f in sorted(PENDING.glob("*.json")):
        d = _read(f, {})
        for c in d.get("clips", []) if isinstance(d, dict) else []:
            if c.get("status") == "approved":
                if not c.get("narrated"):
                    try:
                        side = Path(str(c.get("file") or "")).with_suffix(".narration.json")
                        if side.exists():
                            s = _read(side, {})
                            if s.get("narration"):
                                c["narrated"] = True
                                c["narration"] = s["narration"]
                    except Exception:
                        pass
                out.append((f, c))
    return out


def _hashtags(c: dict) -> list[str]:
    tags = [t.strip() for t in re.split(r"[\s,]+", str(c.get("hashtags") or "")) if t.strip().startswith("#")]
    game = re.sub(r"\W+", "", str(c.get("game") or "gaming"))
    base = ["#shorts", "#gaming"] + ([f"#{game}"] if game and game != "gaming" else [])
    return list(dict.fromkeys(tags + base))[:8]


def _spoken_line(c: dict) -> str:
    """First clean spoken sentence from the clip's SRT (the real punchline)."""
    srt = Path(str(c.get("srt") or ""))
    if not srt.exists() and c.get("file"):
        srt = Path(str(c["file"])).with_suffix(".srt")
    try:
        raw = srt.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""
    lines = []
    for block in raw.split("\n\n"):
        parts = [p.strip() for p in block.strip().splitlines() if p.strip()]
        if len(parts) >= 3:
            text = " ".join(parts[2:]).replace("\n", " ")
            if text:
                lines.append(re.sub(r"\s+", " ", text).strip())
        if len(" ".join(lines)) >= 70:
            break
    quote = " ".join(lines).strip()
    if len(quote) > 140:
        quote = quote[:137].rsplit(" ", 1)[0] + "…"
    return quote


def _source_line(c: dict) -> str:
    # Credit + license/disclosure footer (DMCA / fair-use transparency).
    try:
        foot = compliance.attribution_footer(c)
        if foot:
            return foot
    except Exception:
        pass
    src = str(c.get("source_title") or "").strip()
    url = str(c.get("source_url") or "").strip()
    if src and url:
        return f"Full video: {src}\n{url}"
    if src:
        return f"Full video: {src}"
    return url


def post_variants(c: dict) -> dict:
    title = str(c.get("title") or "").strip()
    tags = _hashtags(c)
    tagstr = " ".join(tags)
    quote = _spoken_line(c)
    credit = _source_line(c)
    # Natural caption: what is said in the clip, where the full video is, hashtags.
    body_lines = [quote] if quote and quote.lower() not in title.lower() else []
    if credit:
        body_lines.append(credit)
    body = "\n\n".join(body_lines + [tagstr]).strip()
    return {
        "youtube": {"title": title[:100], "caption": body, "tags": tags},
        "tiktok": {"caption": f"{title} {tagstr}".strip(), "tags": tags},
        "x": {"caption": f"{title}\n\n{credit}\n\n@critandquip {tagstr}".replace("\n\n\n", "\n\n").strip(), "tags": tags},
        "instagram": {"caption": body, "tags": tags},
        "facebook": {"caption": body, "tags": tags},
    }


def generate(force: bool = False) -> dict:
    POSTS.mkdir(parents=True, exist_ok=True)
    made = 0
    items: list[dict] = []
    for f, c in approved_clips():
        key = f"{f.stem}__{Path(str(c.get('file', ''))).stem}"
        key = re.sub(r"[^A-Za-z0-9_.-]+", "-", key)
        path = POSTS / f"{key}.json"
        if path.exists() and not force:
            entry = _read(path, None)
            if isinstance(entry, dict):
                entry["variants"] = post_variants(c)  # keep captions in sync with edits
                entry["title"] = c.get("title")
                entry.pop("narration", None)
                entry.pop("narrated", None)
                entry["duration"] = c.get("duration")
                entry["compliance"] = compliance.evaluate(c)
                path.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
                items.append(entry)
                continue
        entry = {
            "key": key, "clip": c.get("file"), "title": c.get("title"),
            "source_title": c.get("source_title"), "source_url": c.get("source_url"),
            "approved_day": c.get("approved_day"), "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "status": _read(path, {}).get("status", "draft") if path.exists() else "draft",
            "duration": c.get("duration"),
            "compliance": compliance.evaluate(c),
            "variants": post_variants(c),
        }
        path.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
        items.append(entry)
        made += 1
    items.sort(key=lambda e: (e.get("status") == "posted", e.get("approved_day") or "", e.get("created") or ""), reverse=False)
    return {"ok": True, "made": made, "posts": items,
            "drafts": sum(1 for e in items if e.get("status") != "posted"),
            "posted": sum(1 for e in items if e.get("status") == "posted")}


def set_status(key: str, status: str) -> dict:
    path = POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', str(key))}.json"
    entry = _read(path, None)
    if not isinstance(entry, dict):
        raise ValueError("post not found")
    entry["status"] = "posted" if status == "posted" else "draft"
    entry["posted_at"] = time.strftime("%Y-%m-%d %H:%M:%S") if entry["status"] == "posted" else None
    path.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
    return entry
