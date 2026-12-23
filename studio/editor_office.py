"""Editor & Reviewer office for the Crit & Quip Studio.

Scans the pending clip queue for the three jobs the editor owns:
  1. video quality (resolution / fps / codec / bitrate / audio / duration)
  2. duplicate detection (exact files, near-duplicate subtitle text, repeated titles)
  3. subtitle accuracy & readability (missing SRT, out-of-order cues, overlaps, weak titles)

Runs in a background thread so the Studio UI stays responsive. Results are cached
in appdata/logs/editor_office_report.json and exposed via /api/editor_office.
"""
from __future__ import annotations

import collections
import glob
import hashlib
import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
DAILY = PROJECT / "daily_clips"
APP = DAILY / "appdata"
PENDING = APP / "Pending approval"
CACHE = APP / "logs" / "editor_office_report.json"

FFPROBE = None
for cand in (r"C:\Program Files\Krita (x64)\bin\ffprobe.exe",):
    if os.path.exists(cand):
        FFPROBE = cand
        break
if FFPROBE is None:
    try:
        import shutil
        FFPROBE = shutil.which("ffprobe")
    except Exception:
        FFPROBE = None

_lock = threading.Lock()
_state = {"running": False, "started_at": None, "report": None, "error": None}


def _load_cached():
    try:
        if CACHE.exists():
            return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return None
    return None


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


def _load_clips():
    clips = []
    for f in sorted(glob.glob(str(PENDING / "*.json"))):
        try:
            j = json.load(open(f, encoding="utf-8"))
        except Exception:
            continue
        for c in j.get("clips", []) or []:
            c["_file"] = os.path.basename(f)
            clips.append(c)
    return clips


def _shingles(s):
    w = s.split()
    return set(tuple(w[i:i + 4]) for i in range(max(0, len(w) - 3)))


def _scan():
    clips = _load_clips()
    pending = [c for c in clips if c.get("status") == "pending"]
    active = [c for c in clips if c.get("status") in ("pending", "approved")]
    statuses = dict(collections.Counter(c.get("status", "?") for c in clips))

    # ---- subtitle scan ----
    missing_srt = []
    out_of_order = []
    overlapping = []
    late_first = []
    missing_tail = []
    sparse = []
    repeated_word = []
    weak_title = []
    flash = 0
    total_cues = 0
    for c in pending:
        name = f"{c.get('source')} {round(float(c.get('start', 0)), 1)}-{round(float(c.get('end', 0)), 1)}"
        sp = c.get("srt")
        if not sp or not os.path.exists(sp):
            missing_srt.append(name)
            continue
        try:
            cues = _parse_srt(sp)
        except Exception:
            missing_srt.append(name)
            continue
        if not cues:
            missing_srt.append(name)
            continue
        total_cues += len(cues)
        dur = float(c.get("duration") or 0)
        nm = sum(1 for a, b in zip(cues, cues[1:]) if b[0] < a[0] - 0.02)
        if nm:
            out_of_order.append({"clip": name, "count": nm, "cues": len(cues)})
        ov = sum(1 for a, b in zip(cues, cues[1:]) if a[1] > b[0] + 0.05)
        if ov:
            overlapping.append({"clip": name, "count": ov, "cues": len(cues)})
        first = min(a for a, _, _ in cues)
        last = max(b for _, b, _ in cues)
        if first > 1.2:
            late_first.append({"clip": name, "first_sub_s": round(first, 2)})
        if dur and (dur - last) > max(3.0, 0.25 * dur):
            missing_tail.append({"clip": name, "last_sub_s": round(last, 2), "clip_s": round(dur, 2)})
        words = " ".join(t for _, _, t in cues).split()
        wps = len(words) / dur if dur else 0
        if dur >= 8 and wps < 0.6:
            sparse.append({"clip": name, "wps": round(wps, 2)})
        if any(b - a < 0.35 for a, b, _ in cues):
            flash += sum(1 for a, b, _ in cues if b - a < 0.35)
        for _, _, t in cues:
            m = re.search(r"\b(\w{3,})\s+\1\b", t, re.I)
            if m and m.group(1).lower() not in {"no", "wait", "that", "had", "is", "very", "yeah", "ha", "haha"}:
                repeated_word.append({"clip": name, "cue": t[:70]})
                break
        title = c.get("title") or ""
        lead = title.split("—")[0].strip()
        if len(lead.split()) < 2 or re.match(r"^(and|but|so|because|well|like|i|you|it|this|that|the|a|to|of|is|was|are|were|he|she|they|we|got|get|just|okay|ok|yeah|no|wait|bro|dude)\b", lead, re.I):
            weak_title.append({"clip": name, "title": title[:80]})

    # ---- duplicates ----
    items = []
    for c in active:
        sp = c.get("srt")
        if not sp or not os.path.exists(sp):
            continue
        try:
            txt = " ".join(t for _, _, t in _parse_srt(sp))
        except Exception:
            continue
        norm = re.sub(r"[^a-z0-9' ]+", " ", txt.lower())
        norm = re.sub(r"\s+", " ", norm).strip()
        sh = _shingles(norm)
        if len(sh) >= 3:
            items.append((c, sh))
    near_dups = []
    for i in range(len(items)):
        ci, si = items[i]
        for j in range(i + 1, len(items)):
            cj, sj = items[j]
            inter = len(si & sj)
            if inter >= 4:
                jac = inter / len(si | sj)
                if jac >= 0.25:
                    near_dups.append({"similarity": round(jac, 2),
                                      "a": {"status": ci.get("status"), "source": ci.get("source"), "start": ci.get("start"), "end": ci.get("end"), "title": ci.get("title")},
                                      "b": {"status": cj.get("status"), "source": cj.get("source"), "start": cj.get("start"), "end": cj.get("end"), "title": cj.get("title")}})
    near_dups.sort(key=lambda x: -x["similarity"])

    by_title = collections.defaultdict(list)
    for c in pending:
        by_title[(c.get("title") or "").strip().lower()].append(c)
    repeated_titles = [{"title": t, "count": len(v), "clips": [{"source": c.get("source"), "start": c.get("start"), "end": c.get("end")} for c in v]}
                      for t, v in by_title.items() if t and len(v) > 1]
    repeated_titles.sort(key=lambda x: -x["count"])

    hashes = collections.defaultdict(list)
    for c in clips:
        p = c.get("file")
        if p and os.path.exists(p):
            try:
                h = hashlib.md5()
                with open(p, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1048576), b""):
                        h.update(chunk)
                hashes[h.hexdigest()].append(c)
            except Exception:
                pass
    exact_dups = [{"md5": k, "count": len(v), "clips": [{"status": c.get("status"), "source": c.get("source"), "start": c.get("start"), "end": c.get("end")} for c in v]}
                  for k, v in hashes.items() if len(v) > 1]

    # ---- video quality ----
    vq = {"probed": 0, "errors": 0, "resolutions": {}, "fps": {}, "vcodec": {}, "acodec": {}, "bitrate_mbps": None,
          "issue_counts": {}, "issue_examples": {}}
    if FFPROBE:
        def probe(c):
            p = c.get("file")
            if not p or not os.path.exists(p):
                return c, None, "missing file"
            try:
                r = subprocess.run([FFPROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", p],
                                   capture_output=True, text=True, timeout=20)
                j = json.loads(r.stdout)
                v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), None)
                a = next((s for s in j.get("streams", []) if s.get("codec_type") == "audio"), None)
                return c, {"v": v, "a": a, "fmt": j.get("format", {})}, None
            except Exception as e:
                return c, None, str(e)

        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            results = list(ex.map(probe, pending))
        res_counts = collections.Counter()
        fps_counts = collections.Counter()
        vcodec = collections.Counter()
        acodec = collections.Counter()
        brs = []
        qissues = collections.defaultdict(list)
        for c, d, err in results:
            name = f"{c.get('source')} {round(float(c.get('start', 0)), 1)}-{round(float(c.get('end', 0)), 1)}"
            if err:
                qissues["probe_failed"].append((name, err))
                continue
            v, a, fmt = d["v"], d["a"], d["fmt"]
            if not v:
                qissues["no_video_stream"].append(name)
                continue
            w, h = v.get("width"), v.get("height")
            res_counts[f"{w}x{h}"] += 1
            fr = v.get("avg_frame_rate") or v.get("r_frame_rate", "0/1")
            try:
                n, dn = fr.split("/")
                fps = round(int(n) / int(dn), 2) if int(dn) else 0
            except Exception:
                fps = fr
            fps_counts[str(fps)] += 1
            vcodec[v.get("codec_name")] += 1
            if a:
                acodec[a.get("codec_name")] += 1
            if (w, h) != (1080, 1920):
                qissues["non_1080x1920"].append((name, f"{w}x{h}"))
            if not a:
                qissues["no_audio"].append(name)
            dur = float(c.get("duration") or 0)
            fdur = float(fmt.get("duration") or 0)
            if abs(fdur - dur) > 1.5:
                qissues["duration_mismatch_gt1.5s"].append((name, round(dur, 2), round(fdur, 2)))
            if dur < 6:
                qissues["short_clip_lt6s"].append((name, dur))
            if dur > 60:
                qissues["long_clip_gt60s"].append((name, dur))
            br = int(fmt.get("bit_rate") or 0)
            if br:
                brs.append(br / 1e6)
            if br and br < 800_000:
                qissues["low_bitrate_lt0.8Mbps"].append((name, round(br / 1e6, 2)))
            if br and br > 20_000_000:
                qissues["high_bitrate_gt20Mbps"].append((name, round(br / 1e6, 2)))
            if a and a.get("channels") and a.get("channels") < 2:
                qissues["mono_audio"].append((name, a.get("channels")))
        vq = {
            "probed": len(results),
            "errors": len(qissues["probe_failed"]),
            "resolutions": dict(res_counts),
            "fps": dict(fps_counts),
            "vcodec": dict(vcodec),
            "acodec": dict(acodec),
            "bitrate_mbps": {"min": round(min(brs), 2), "avg": round(sum(brs) / len(brs), 2), "max": round(max(brs), 2)} if brs else None,
            "issue_counts": {k: len(v) for k, v in qissues.items()},
            "issue_examples": {k: v[:12] for k, v in qissues.items()},
        }

    recommendations = []
    if missing_srt:
        recommendations.append(f"Fix or regenerate subtitles for {len(missing_srt)} clips with missing/empty SRT files.")
    if out_of_order:
        recommendations.append(f"Re-time/re-cut {len(out_of_order)} clips whose subtitle cues are out of order.")
    if overlapping:
        recommendations.append(f"De-overlap subtitle cues in {len(overlapping)} clips (currently flickering on screen).")
    if late_first:
        recommendations.append(f"Add earlier cues to {len(late_first)} clips (first subtitle starts >1.2 s in).")
    if missing_tail:
        recommendations.append(f"Extend subtitle coverage for {len(missing_tail)} clips (tail gap >3 s).")
    if sparse:
        recommendations.append(f"Review sparse subtitles in {len(sparse)} clips (<0.6 words/s).")
    if repeated_word:
        recommendations.append(f"Clean repeated-word stutter in {len(repeated_word)} clips.")
    if weak_title:
        recommendations.append(f"Rewrite {len(weak_title)} weak/caption-fragment titles.")
    if near_dups:
        recommendations.append(f"Remove {len(near_dups)} near-duplicate clip pair(s) before upload.")
    if repeated_titles:
        recommendations.append(f"Deduplicate {sum(x['count'] for x in repeated_titles)} clips sharing {len(repeated_titles)} repeated titles.")
    if exact_dups:
        recommendations.append(f"Remove {len(exact_dups)} exact duplicate video file(s).")
    if not recommendations:
        recommendations.append("No blocking QA issues found.")

    report = {
        "generated": time.strftime("%Y-%m-%d %H:%M:%S"),
        "pending_clips": len(pending),
        "total_clips": len(clips),
        "statuses": statuses,
        "subtitles": {
            "total_cues": total_cues,
            "missing_or_empty_srt": len(missing_srt),
            "missing_examples": missing_srt[:20],
            "out_of_order_clips": len(out_of_order),
            "out_of_order_examples": out_of_order[:20],
            "overlapping_clips": len(overlapping),
            "overlap_examples": overlapping[:20],
            "late_first_sub": len(late_first),
            "late_first_examples": late_first[:20],
            "missing_tail": len(missing_tail),
            "missing_tail_examples": missing_tail[:20],
            "sparse_subs": len(sparse),
            "sparse_examples": sparse[:20],
            "repeated_word_clips": len(repeated_word),
            "repeated_word_examples": repeated_word[:20],
            "flash_cues": flash,
            "weak_title_clips": len(weak_title),
            "weak_title_examples": weak_title[:20],
        },
        "duplicates": {
            "near_duplicate_pairs": len(near_dups),
            "near_duplicate_examples": near_dups[:25],
            "repeated_title_groups": len(repeated_titles),
            "repeated_title_examples": repeated_titles[:25],
            "exact_duplicate_files": len(exact_dups),
            "exact_duplicate_examples": exact_dups[:10],
        },
        "video_quality": vq,
        "recommendations": recommendations,
    }
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass
    return report


def latest():
    with _lock:
        if _state["report"] is not None:
            return _state["report"]
    cached = _load_cached()
    if cached is not None:
        with _lock:
            _state["report"] = cached
        return cached
    return None


def is_scanning():
    with _lock:
        return bool(_state["running"])

def scan_status():
    with _lock:
        return {"running": bool(_state["running"]), "started_at": _state["started_at"], "error": _state["error"]}


def _worker(force):
    with _lock:
        _state["running"] = True
        _state["started_at"] = time.time()
        _state["error"] = None
    try:
        rep = _scan()
        with _lock:
            _state["report"] = rep
    except Exception as exc:
        with _lock:
            _state["error"] = str(exc)
    finally:
        with _lock:
            _state["running"] = False


def start_scan(force=False):
    with _lock:
        if _state["running"]:
            return
        if not force and _state["report"] is None:
            cached = _load_cached()
            if cached is not None:
                _state["report"] = cached
                return
        _state["running"] = True
    t = threading.Thread(target=_worker, args=(force,), daemon=True)
    t.start()


_state["report"] = _load_cached()
