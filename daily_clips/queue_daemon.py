#!/usr/bin/env python3
"""Crit & Quip — Daily Clips queue daemon.

Runs in the background (started at logon by the Startup shortcut). Watches the
queue folder for jobs and turns each one into ready-to-approve vertical clips.

Folders (all under the app data root, default: <this folder>/appdata):
  queue\\         drop a URL or file here:
                    <name>.url   one YouTube link per line (or a single line)
                    <name>.txt   same
                    <name>.mp4|...  a local recording (OBS capture) to clip
  working\\       jobs being processed right now
  Pending approval\\   finished clips waiting for you (open the paste window to review)
  Output\\<job>\\      everything the job produced (clips, manifest.json, review.md, uploads.csv)

Optional <name>.json next to a job file overrides settings:
  {"game": "overwatch|runescape|gtav|minecraft|gaming", "clips": 4, "clip_length": 28,
   "layout": "blur|crop", "quality": "high|draft", "hook": null, "fps": 60}

State (state.json): paused flag, current job, history of finished/approved jobs.
Stop the daemon by creating state.json with {"paused": true} (set by the window's
"Pause" button) or by exiting it from the window.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import threading
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "appdata"
QUEUE = APP / "queue"
WORKING = APP / "working"
PENDING = APP / "Pending approval"
OUTPUT = APP / "Output"
LOGS = APP / "logs"
STATE = APP / "state.json"
LOG = LOGS / "daemon.log"
PROJECT = HERE.parent
CLIPPER = PROJECT / "clipper.py"
VIDEOS = PROJECT.parent / "videos"  # downloaded sources (outside the tool folder)

VIDEO_EXTS = {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}
URL_RE = re.compile(r"https?://(?:www\.)?(?:youtube\.com|youtu\.be|m\.youtube\.com)/\S+|(?<![A-Za-z0-9_-])[A-Za-z0-9_-]{11}(?![A-Za-z0-9_-])")


def ensure_dirs() -> None:
    for d in (QUEUE, WORKING, PENDING, OUTPUT, LOGS, VIDEOS):
        d.mkdir(parents=True, exist_ok=True)


def log(msg: str) -> None:
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def load_state() -> dict:
    try:
        return json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return {}


_STATE_LOCK = threading.RLock()


def save_state(st: dict) -> None:
    with _STATE_LOCK:
        _save_state_locked(st)


def _save_state_locked(st: dict) -> None:
    payload = json.dumps(st, indent=1)
    # The board server and Studio also write state.json (pause, heartbeat). A
    # transient sharing violation on Windows must not kill the daemon loop.
    last = None
    for attempt in range(5):
        tmp = STATE.with_suffix(".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, STATE)
            return
        except OSError as exc:
            last = exc
            time.sleep(0.05 * (attempt + 1))
    try:
        STATE.write_text(payload, encoding="utf-8")
    except OSError:
        if last:
            log(f"state save deferred: {last}")


def update_state(**kw) -> dict:
    with _STATE_LOCK:
        st = load_state()
        st.update(kw)
        st["heartbeat"] = time.time()
        _save_state_locked(st)
        return st


def _heartbeat_loop() -> None:
    """Keep the heartbeat fresh even while a long browser upload blocks the main loop."""
    while True:
        time.sleep(4.0)
        try:
            update_state()
        except Exception:
            pass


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
            WAIT_TIMEOUT = 0x102
            return ctypes.windll.kernel32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
        finally:
            ctypes.windll.kernel32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def acquire_singleton() -> bool:
    """Only one daemon may run. A fresh boot can leave a stale pid in state.json."""
    st = load_state()
    old = int(st.get("daemon_pid") or 0)
    if old and old != os.getpid() and pid_alive(old):
        return False
    update_state(daemon_pid=os.getpid(), started=time.time(), current=None)
    return True


def run(cmd: list[str], cwd: Path | None = None, timeout: int | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
    e = os.environ.copy()
    e["PYTHONIOENCODING"] = "utf-8"
    if env:
        e.update(env)
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace", timeout=timeout, env=e,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


_CLIP_RE = re.compile(r"rendering clip (\d+)/(\d+)")
_PHASE_RE = re.compile(r"^(duration|transcript|auto-transcript|history)")


def _clipper_progress(line: str, total_clips: int, base: float = 0.15) -> tuple[float, str] | None:
    """Map a clipper output line to (fraction 0..1, phase label) for the studio status bar."""
    line = (line or "").strip()
    if not line:
        return None
    m = _CLIP_RE.search(line)
    if m:
        idx, tot = int(m.group(1)), int(m.group(2)) or total_clips or 1
        # rendering starts ~ after analysis; spread rendering across 0.15..0.92
        frac = base + (0.92 - base) * ((idx - 1) / max(1, tot))
        return frac, f"rendering clip {idx}/{tot}"
    if line.startswith("done in") or line.startswith("Done"):
        return 0.98, "finishing"
    if line.startswith("=== "):
        return 0.05, "reading source"
    if "transcript" in line:
        return 0.08, "loading transcript"
    if "history" in line:
        return 0.10, "scoring against your history"
    if line.startswith("["):
        return 0.12, "picking moments"
    if "hook:" in line:
        return 0.15, "captioning"
    return None


def run_stream(cmd: list[str], cwd: Path | None = None, timeout: int | None = None,
               env: dict | None = None, on_line=None):
    """Run a command, streaming stdout lines to on_line(line) and collecting them for the result."""
    import threading

    e = os.environ.copy()
    e["PYTHONIOENCODING"] = "utf-8"
    e["PYTHONUNBUFFERED"] = "1"
    if env:
        e.update(env)
    proc = subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1, env=e,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines: list[str] = []
    killer = None
    if timeout:
        def _kill():
            try:
                proc.kill()
            except Exception:
                pass
        killer = threading.Timer(timeout, _kill)
        killer.daemon = True
        killer.start()
    try:
        assert proc.stdout is not None
        for ln in proc.stdout:
            lines.append(ln.rstrip("\n"))
            if on_line:
                try:
                    on_line(ln.rstrip("\n"))
                except Exception:
                    pass
        proc.wait()
    finally:
        if killer:
            killer.cancel()

    class _R:
        pass
    r = _R()
    r.returncode = proc.returncode
    r.stdout = "\n".join(lines)
    return r


def clean_name(s: str, n: int = 40) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-")[:n] or "job"


# ---------------------------------------------------------------------------
# Job discovery
# ---------------------------------------------------------------------------
JOB_EXTS = (".url", ".txt", ".path") + tuple(VIDEO_EXTS)
RETRY = APP / "retry.json"
# A URL job that fails to fetch is put back in the queue and retried after this
# many seconds (doubling each attempt, up to 6 hours).
RETRY_BASE = 420
RETRY_MAX = 6 * 3600


def load_retry() -> dict:
    try:
        return json.loads(RETRY.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_retry(d: dict) -> None:
    try:
        tmp = RETRY.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        os.replace(tmp, RETRY)
    except OSError:
        pass


def claim_next_job() -> dict | None:
    """Move the oldest due queue item into working/ and describe it."""
    retry = load_retry()
    now = time.time()
    files = sorted((p for p in QUEUE.iterdir() if p.is_file() and not p.name.startswith(".")),
                   key=lambda p: p.stat().st_mtime)
    for f in files:
        ext = f.suffix.lower()
        if ext not in JOB_EXTS:
            continue  # settings sidecars / stray files are handled with their job
        due = float((retry.get(f.stem) or {}).get("next", 0))
        if due > now:
            continue  # waiting out a fetch backoff
        dest = WORKING / f.name
        try:
            shutil.move(str(f), str(dest))
        except OSError:
            continue  # still locked / being written
        override = {}
        side = WORKING / (f.stem + ".json")
        side_in_queue = QUEUE / (f.stem + ".json")
        if not side.exists() and side_in_queue.exists():
            try:
                shutil.move(str(side_in_queue), str(side))
            except OSError:
                pass
        if side.exists():
            try:
                override = json.loads(side.read_text(encoding="utf-8-sig"))
                if not isinstance(override, dict):
                    override = {}
            except Exception:
                override = {}
        name = clean_name(f.stem)
        job_dir = OUTPUT / f"{name}_{time.strftime('%Y%m%d-%H%M%S')}"
        if ext in (".url", ".txt"):
            text = dest.read_text(encoding="utf-8-sig", errors="replace")
            urls = [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]
            return {"type": "urls", "job_id": f.stem, "name": name, "urls": urls, "override": override,
                    "src": dest, "side": side if side.exists() else None, "job_dir": job_dir, "ext": ext}
        if ext == ".path":
            target = dest.read_text(encoding="utf-8-sig", errors="replace").strip().splitlines()
            src_path = Path(target[0].strip()) if target else Path("")
            return {"type": "local", "job_id": f.stem, "name": name, "path": src_path, "override": override,
                    "src": dest, "side": side if side.exists() else None, "job_dir": job_dir, "ext": ext}
        return {"type": "local", "job_id": f.stem, "name": name, "path": dest, "override": override,
                "src": dest, "side": side if side.exists() else None, "job_dir": job_dir, "ext": ext}
    return None


# ---------------------------------------------------------------------------
# Processing
# ---------------------------------------------------------------------------
def record(job: dict, status: str, **kw) -> None:
    st = load_state()
    hist = st.setdefault("history", [])
    entry = next((h for h in hist if h.get("job_dir") == str(job["job_dir"])), None)
    if entry is None:
        entry = {"job_dir": str(job["job_dir"]), "name": job["name"], "queued": time.time()}
        hist.append(entry)
    entry.update(status=status, updated=time.time(), **kw)
    st["history"] = hist[-200:]
    save_state(st)


def clipper_args(override: dict, transcript: Path | None, video: Path, out_dir: Path, extra: list[str] | None = None) -> tuple[list[str], dict]:
    o = override or {}
    game = str(o.get("game") or "gaming").lower()
    if game not in ("overwatch", "runescape", "gtav", "minecraft", "gaming", "memes"):
        game = "gaming"
    clips = int(o.get("clips") or 4)
    clip_len = float(o.get("clip_length") or 28.0)
    layout = o.get("layout") if o.get("layout") in ("blur", "crop") else "blur"
    fps = int(o.get("fps") or 60)
    quality = o.get("quality") if o.get("quality") in ("high", "draft") else "high"
    cmd = [sys.executable, str(CLIPPER), str(video), "--game", game, "--clips", str(clips),
           "--clip-length", str(clip_len), "--layout", layout, "--fps", str(fps),
           "--quality", quality, "--output", str(out_dir)]
    if transcript and transcript.exists():
        cmd += ["--transcript", str(transcript)]
    if o.get("hook"):
        cmd += ["--hook", str(o["hook"])]
    if o.get("voiceover"):
        cmd += ["--voiceover", str(o["voiceover"])]
    elif o.get("narrate") is True:
        # Opt-in only: user said no AI dubs for normal clips (only fair-use/cleared clips without dubbing).
        cmd += ["--narrate"]
        if o.get("narrate_voice"):
            cmd += ["--narrate-voice", str(o["narrate_voice"])]
    if o.get("dub_sync") is True:
        # Opt-in: timing-matched AI dub (voice placed on the original speech/lip timing).
        cmd += ["--dub-sync"]
        if o.get("dub_voice"):
            cmd += ["--dub-voice", str(o["dub_voice"])]
    if o.get("no_captions"):
        cmd += ["--no-captions"]
    if o.get("no_outro"):
        cmd += ["--no-outro"]
    if o.get("keep_profanity"):
        cmd += ["--keep-profanity"]
    source_title = str(o.get("source_title") or "").strip()
    if source_title:
        cmd += ["--source-title", source_title]
    source_description = str(o.get("source_description") or "").strip()
    if source_description:
        cmd += ["--source-description", source_description]
    if extra:
        cmd += extra
    settings = {"game": game, "clips": clips, "clip_length": clip_len, "layout": layout, "fps": fps, "quality": quality}
    return cmd, settings


def process_job(job: dict) -> None:
    job_dir: Path = job["job_dir"]
    stage_dir = job_dir / "_fetch"
    stage_dir.mkdir(parents=True, exist_ok=True)
    override = job.get("override") or {}
    update_state(current={"name": job["name"], "job_id": job["job_id"], "status": "fetching", "started": time.time()})
    record(job, "fetching")
    sources: list[tuple[Path, Path | None]] = []

    failed_urls: list[str] = []
    if job["type"] == "urls":
        for i, line in enumerate(job["urls"], 1):
            m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", line) or re.search(r"([A-Za-z0-9_-]{11})", line)
            vid = m.group(1) if m else line
            if (VIDEOS / f"{vid}.mp4").exists() and (VIDEOS / f"{vid}.mp4").stat().st_size > 500_000:
                # already downloaded by an earlier job — skip the network entirely
                sources.append(((VIDEOS / f"{vid}.mp4"), (VIDEOS / f"{vid}.captions.json") if (VIDEOS / f"{vid}.captions.json").exists() else None))
                continue
            log(f"{job['job_id']}: fetching {line}")
            p = run([sys.executable, str(HERE / "yt_fetch.py"), line], timeout=3600)
            if p.returncode != 0:
                out_tail = "\n".join(p.stdout.strip().splitlines()[-3:])
                log(f"{job['job_id']}: fetch failed for {line}: {out_tail}")
                (job_dir / f"fetch_error_{vid}.txt").write_text(p.stdout[-4000:], encoding="utf-8")
                failed_urls.append(line)
                continue
            mp4 = VIDEOS / f"{vid}.mp4"
            caps = VIDEOS / f"{vid}.captions.json"
            meta = {}
            try:
                meta = json.loads((VIDEOS / f"{vid}.meta.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            sources.append((mp4, caps if caps.exists() else None))
            record(job, "fetching", sources=[s[0].name for s in sources], last_title=meta.get("title"))
    else:
        vpath: Path = job["path"]
        caps: Path | None = None
        # explicit transcript from the job options, else next to the video file
        if override.get("transcript"):
            tp = Path(str(override["transcript"]))
            if tp.exists():
                caps = tp
        if caps is None:
            for cand in (vpath.with_suffix(".srt"), vpath.with_suffix(".vtt"),
                         vpath.with_suffix(".captions.json"), vpath.with_suffix(".transcript.json")):
                if cand.exists():
                    caps = cand
                    break
        sources.append((vpath, caps))

    if job["type"] == "urls" and failed_urls and len(failed_urls) == len(job["urls"]):
        # Everything failed (YouTube throttling / bot check): put the job back with backoff.
        requeue_with_backoff(job)
        return

    all_clips: list[dict] = []
    errors: list[str] = []
    for mp4, caps in sources:
        if not mp4.exists():
            errors.append(f"missing {mp4.name}")
            continue
        meta = {}
        try:
            meta = json.loads((VIDEOS / f"{mp4.stem}.meta.json").read_text(encoding="utf-8"))
        except Exception:
            pass
        # recut-<youtubeid>-<stamp>.mp4: map back to the original video's metadata.
        m_id = re.search(r"recut-([A-Za-z0-9_-]{11})-", mp4.stem)
        if not meta and m_id:
            for mf in VIDEOS.glob("*.meta.json"):
                if mf.name.lower() == f"{m_id.group(1)}.meta.json".lower():
                    try:
                        meta = json.loads(mf.read_text(encoding="utf-8"))
                    except Exception:
                        meta = {}
                    break
        src_id = str(meta.get("id") or (m_id.group(1) if m_id else "") or
                     (mp4.stem if re.fullmatch(r"[A-Za-z0-9_-]{11}", mp4.stem) else ""))
        eff_title = str(meta.get("title") or override.get("source_title") or "").strip()
        # Never let an internal recut stem (recut-<id>-<stamp>) / bare video id act as the title.
        if re.search(r"recut-[A-Za-z0-9_-]{11}-\d{8}-\d{6}", eff_title) or re.fullmatch(r"[A-Za-z0-9_-]{11}", eff_title):
            eff_title = ""
        if not eff_title:
            eff_title = str(meta.get("title") or "").strip() or override.get("source_title") or ""
        eff_url = str(meta.get("url") or override.get("source_url") or "").strip()
        if not eff_url and src_id:
            eff_url = f"https://www.youtube.com/watch?v={src_id}"
        update_state(current={"name": job["name"], "job_id": job["job_id"], "status": "rendering", "source": mp4.name})
        record(job, "rendering", source=mp4.name)
        src_override = dict(override)
        src_override["source_title"] = eff_title
        if not src_override.get("source_title") and meta.get("title"):
            src_override["source_title"] = meta["title"]
            # longform: let the clipper read the video description to keep clips on-topic
            if meta.get("description"):
                src_override["source_description"] = str(meta["description"])[:4000]
        cmd, settings = clipper_args(src_override, caps, mp4, stage_dir)
        log(f"{job['job_id']}: rendering {mp4.name} -> {settings}")
        total_clips = int(settings.get("clips") or 1)
        last_state = {"frac": 0.0, "phase": "starting"}
        def _on_line(ln, _job=job, _src=mp4.name, _tot=total_clips, _ls=last_state):
            pr = _clipper_progress(ln, _tot)
            if not pr:
                return
            frac, phase = pr
            if frac < _ls["frac"] - 0.05:
                frac = _ls["frac"]
            _ls["frac"], _ls["phase"] = max(_ls["frac"], frac), phase
            try:
                update_state(current={"name": _job["name"], "job_id": _job["job_id"], "status": "rendering",
                                      "source": _src, "progress": round(_ls["frac"], 3), "phase": phase})
            except Exception:
                pass
        p = run_stream(cmd, cwd=PROJECT, timeout=6 * 3600, on_line=_on_line)
        try:
            update_state(current={"name": job["name"], "job_id": job["job_id"], "status": "rendering",
                                  "source": mp4.name, "progress": 0.98, "phase": "collecting clips"})
        except Exception:
            pass
        out_lines = p.stdout.strip().splitlines()
        for ln in out_lines[-40:]:
            log("  " + ln)
        if p.returncode != 0:
            errors.append(f"{mp4.name}: clipper failed ({p.returncode}): " + (out_lines[-1] if out_lines else ""))
            continue
        subdirs = sorted(stage_dir.glob(f"{mp4.stem}_*"), key=lambda d: d.stat().st_mtime)
        if not subdirs:
            errors.append(f"{mp4.name}: no clip output produced")
            continue
        out_job = subdirs[-1]
        manifest = json.loads((out_job / "manifest.json").read_text(encoding="utf-8"))
        for c in manifest.get("clips", []):
            clip_path = out_job / c["file"]
            thumbnail = clip_path.with_suffix(".jpg")
            if c.get("narrated"):
                try:
                    clip_path.with_suffix(".narration.json").write_text(
                        json.dumps({"narrated": True, "narration": c.get("narration") or "",
                                    "at": time.strftime("%Y-%m-%d %H:%M:%S")},
                                   indent=1, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
            all_clips.append({
                "job": job["name"], "source": mp4.stem, "source_title": eff_title,
                "source_url": eff_url, "source_id": src_id, "channel": meta.get("channel") or "",
                "file": str(clip_path), "thumbnail": str(thumbnail) if thumbnail.exists() else "",
                "srt": str(clip_path.with_suffix(".srt")),
                "start": c["start"], "end": c["end"], "duration": c["duration"], "hook": c.get("hook"),
                "title": c.get("title", ""), "title_ideas": c.get("title_ideas", []),
                "description": c.get("description", ""), "hashtags": c.get("hashtags", ""),
                "keywords": c.get("keywords", []), "score": c.get("score"),
                "idea": c.get("idea"), "watermark": c.get("watermark"),
                "narrated": bool(c.get("narrated")), "narration": c.get("narration") or "",
                "dub_synced": bool(c.get("dub_synced")), "dub": c.get("dub"),
                "status": "pending", "created": time.time(), "job_dir": str(out_job),
            })
        all_clips[-1]["source_title"] = eff_title
        all_clips[-1]["source_url"] = eff_url

    if all_clips:
        # Copy top-level manifest/review/csv for the paste window.
        summary = {
            "job": job["name"], "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "clips": all_clips, "errors": errors,
            "override": override,
        }
        dest = PENDING / f"{job['name']}_{time.strftime('%Y%m%d-%H%M%S')}.json"
        dest.write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
    if job["type"] == "urls" and failed_urls:
        errors.append(f"retrying later: {len(failed_urls)} link(s) could not be fetched")
    move_finished(job, bool(all_clips), errors)


def requeue_with_backoff(job: dict) -> None:
    r = load_retry()
    ent = r.get(job["job_id"], {"attempts": 0})
    ent["attempts"] = int(ent.get("attempts", 0)) + 1
    delay = min(RETRY_MAX, RETRY_BASE * (2 ** (ent["attempts"] - 1)))
    ent["next"] = time.time() + delay
    ent["last_error"] = "fetch failed (YouTube throttling or sign-in check)"
    ent["reason"] = ent["last_error"]
    r[job["job_id"]] = ent
    save_retry(r)
    # put the .url file (and its sidecar) back in the queue
    try:
        shutil.move(str(job["src"]), str(QUEUE / job["src"].name))
    except OSError:
        pass
    side = job.get("side")
    if side and side.exists():
        try:
            shutil.move(str(side), str(QUEUE / side.name))
        except OSError:
            pass
    nxt = time.strftime("%H:%M", time.localtime(ent["next"]))
    record(job, "retry_wait", errors=[f"attempt {ent['attempts']} failed; retrying after {nxt}"], retry_attempts=ent["attempts"])
    log(f"{job['job_id']}: fetch failed ({ent['attempts']}x) — retrying after {nxt}")


def move_finished(job: dict, ok: bool, errors: list[str]) -> None:
    src: Path = job["src"]
    if ok:
        r = load_retry()
        if job["job_id"] in r:
            r.pop(job["job_id"], None)
            save_retry(r)
    if job["type"] == "local":
        # never touch the user's original recording: only the queued copy in working/ goes away
        target = OUTPUT / f"{job['name']}_DONE.txt" if ok else OUTPUT / f"{job['name']}_FAILED.txt"
        target.write_text("\n".join(errors) or "ok", encoding="utf-8")
    try:
        if src.exists():
            src.unlink()
    except OSError:
        pass
    side = job.get("side")
    if side and side.exists():
        try:
            side.unlink()
        except OSError:
            pass
    record(job, "done" if ok else "failed", errors=errors)


def tick() -> float:
    """One daemon loop. Returns seconds to sleep."""
    st = load_state()
    if st.get("stop_requested"):
        log("stop requested; exiting")
        save_state({k: v for k, v in st.items() if k not in ("daemon_pid", "stop_requested")} | {"stopped": time.time()})
        raise SystemExit(0)
    update_state()  # heartbeat
    if st.get("paused"):
        return 5.0
    job = claim_next_job()
    if not job:
        # Queue is empty: pull anything new from the daily playlist so the channel
        # keeps running without the user touching the studio (playlist_scan exits
        # instantly if no URL is set or it already ran today).
        try:
            import playlist_scan
            res = playlist_scan.scan(force=False)
            if res.get("queued"):
                log(f"playlist: queue was empty -> queued {len(res['queued'])} new video(s) {res['queued']}")
                job = claim_next_job()
        except Exception as exc:
            log(f"playlist scan error: {exc}")
        if not job:
            # Still empty: let the user's own approval history find candidates
            # (creator roster + topics they liked; runs at most every 15 min).
            try:
                job = history_discover_tick()
            except Exception as exc:
                log(f"history discovery error: {exc}")
        if not job:
            return 5.0
    log(f"job {job['job_id']} ({job['type']}) started")
    try:
        process_job(job)
    except Exception as exc:  # keep the daemon alive through job failures
        tb = traceback.format_exc()
        log(f"job {job['job_id']} crashed: {exc}\n{tb}")
        try:
            (job["job_dir"]).mkdir(parents=True, exist_ok=True)
            (job["job_dir"] / "error.txt").write_text(tb, encoding="utf-8")
            move_finished(job, False, [str(exc)])
        except Exception:
            pass
    update_state(current=None)
    return 2.0


HISTORY_CHECK_FILE = APP / "history_discovery.json"
HISTORY_EVERY = 900.0   # seconds between history-driven discovery runs


def history_discover_tick(limit: int = 0) -> dict | None:
    """Queue videos from the user's own approval/denial history (max every HISTORY_EVERY s)."""
    try:
        last = float((json.loads(HISTORY_CHECK_FILE.read_text(encoding="utf-8")) if HISTORY_CHECK_FILE.exists() else {}).get("last_run_ts") or 0)
    except Exception:
        last = 0.0
    if time.time() - last < HISTORY_EVERY:
        return None
    _pl, h_lim = discovery_batch()
    if not limit:
        limit = h_lim
    if limit <= 0:
        return None
    import history_discovery
    res = history_discovery.discover(limit=limit, use_channels=True, dry=False)
    try:
        st = json.loads(HISTORY_CHECK_FILE.read_text(encoding="utf-8")) if HISTORY_CHECK_FILE.exists() else {}
    except Exception:
        st = {}
    st["last_run_ts"] = time.time()
    st["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
    st.setdefault("runs", []).append({"at": st["last_run"], "picked": [c.get("id") for c in res.get("picked", [])],
                                       "titles": [c.get("title") for c in res.get("picked", [])],
                                       "queries": res.get("queries")})
    st["runs"] = st["runs"][-30:]
    HISTORY_CHECK_FILE.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
    if res.get("picked"):
        log(f"history discovery: queued {len(res['picked'])} video(s): " +
            " | ".join(str(c.get("title") or "")[:60] for c in res["picked"]))
    return claim_next_job()


RECUT_EVERY = 90.0      # seconds between denied-clip recut checks
_recut_last = [0.0]
RECUT_LIMIT = 3


def recut_denied_tick() -> None:
    """Automation: send a few denied clips back through the pipeline with ~1 minute
    more source material, so clips the user rejected ("no payoff", "cuts off") get a
    second chance at a complete idea.  Runs in the background (recut_denied.py only
    cuts extended sources + drops queue jobs; the normal loop renders them)."""
    now = time.time()
    if now - _recut_last[0] < RECUT_EVERY:
        return
    _recut_last[0] = now
    first = not (APP / "recut_done.flag").exists()
    limit = 40 if first else RECUT_LIMIT
    try:
        p = run([sys.executable, str(PROJECT / "recut_denied.py"), "--limit", str(limit)],
                cwd=PROJECT, timeout=1800)
    except Exception as exc:
        log(f"recut: error: {exc}")
        return
    tail = (p.stdout or "").strip().splitlines()
    if tail:
        msg = tail[-1]
        if "0 denied" not in msg:
            log("recut: " + msg)
    if first and p.returncode == 0:
        try:
            (APP / "recut_done.flag").write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        except OSError:
            pass


HISTORY_HEALTH_FILE = APP / "history_discovery.json"


def history_health() -> dict:
    """How well fetching has been going lately (drives discovery aggressiveness).

    The queue worker fetches source videos from YouTube; when it hits the
    "confirm you're not a bot" wall every fetch fails.  Discovery keeps the queue
    fed, but pushing more URLs at a wall only builds a backlog of retries, so the
    discovery batch sizes scale with the recent fetch success rate.
    """
    try:
        st = json.loads(HISTORY_HEALTH_FILE.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    return st


def _jobs_queued_count() -> int:
    try:
        r = load_retry()
        n = 0
        for f in QUEUE.iterdir():
            if f.is_file() and f.suffix.lower() in (".url", ".txt") and not f.name.startswith("."):
                n += 1
        return n
    except Exception:
        return 0


AUTO_PUBLISH_EVERY = 900.0   # seconds between "unlisted hold passed -> Public" checks
_auto_pub_last = [0.0]


def discovery_batch(last_run: dict | None = None) -> tuple[int, int]:
    """(playlist limit, history limit) based on fetch health and queue depth."""
    import signals
    q = _jobs_queued_count()
    health = signals.fetch_health()
    hist_n = 3 if q < 8 else (1 if q < 20 else 0)
    if health.get("wall"):
        # YouTube is bot-walling downloads: keep discovery at a trickle
        hist_n = min(hist_n, 1)
    return (4 if q < 4 else (2 if q < 10 else 0)), hist_n


FB_EVERY = 420.0            # seconds between Facebook Reel upload checks
_fb_last = [0.0]


def facebook_tick() -> None:
    """Automation: post the same approved reels to the Facebook Page.

    Runs after the YouTube upload tick: only clips that already went to YouTube
    are eligible (so Facebook gets exactly the cleared reels).  Uses the Graph API
    Page token (fb_config.json) when configured, else the signed-in browser.
    Skips quietly when Facebook isn't set up yet.
    """
    now = time.time()
    if now - _fb_last[0] < FB_EVERY:
        return
    _fb_last[0] = now
    try:
        import fb_upload
    except Exception as exc:
        log(f"facebook: import failed: {exc}")
        return
    if not fb_upload.due_posts():
        return
    if not fb_upload.auth_status().get("configured"):
        # Browser fallback only when the relay is actually connected.
        if not os.environ.get("CQ_FB_BROWSER"):
            return
    try:
        update_state(current={"name": "Facebook Reels upload", "job_id": "fb-upload", "status": "uploading",
                              "source": "Facebook", "phase": "posting reel to Facebook", "progress": 0.4,
                              "started": time.time()})
        res = fb_upload.upload_pending(limit=1)
    except Exception as exc:
        log(f"facebook: error: {exc}")
        return
    finally:
        try:
            update_state(current=None)
        except Exception:
            pass
    done = res.get("done") or []
    for rec in done:
        log(f"facebook: reel posted → {rec.get('url')} ({str(rec.get('title', ''))[:60]})")
    if not res.get("ok") and res.get("errors") and not done:
        err = str(res["errors"][0])[:160]
        st = _read_json(APP / "fb_upload_state.json", {}) or {}
        if st.get("notified_error") != err:
            st["notified_error"] = err
            _write_json(APP / "fb_upload_state.json", st)
            log(f"facebook: {err}")


def auto_publish_tick() -> None:
    """Automation: after the clearance hold, turn reviewed unlisted uploads Public."""
    now = time.time()
    if now - _auto_pub_last[0] < AUTO_PUBLISH_EVERY:
        return
    _auto_pub_last[0] = now
    try:
        import signals
    except Exception:
        return
    due = signals.auto_publish_due()
    if not due:
        return
    try:
        import yt_upload
    except Exception:
        return
    for item in due:
        vid = item.get("video_id")
        if not vid:
            continue
        try:
            res = yt_upload.make_public_video_ids([vid]) or {}
        except Exception as exc:
            log(f"auto-publish: {vid} failed: {exc}")
            continue
        if res.get("ok") or res.get("made_public"):
            signals.note_public(vid)
            log(f"auto-publish: {vid} -> Public after {item.get('age_hours')}h hold ({str(item.get('title', ''))[:50]})")
        else:
            log(f"auto-publish: {vid} not published: {str(res)[:120]}")
        break  # one per tick (browser automation: stay gentle)


UPLOAD_STATE = APP / "upload_state.json"
UPLOAD_EVERY = 150.0        # min seconds between upload checks
UPLOAD_PER_DAY = 100        # uploads/day default — backlog drain (raised from 20; per_day in upload_state.json overrides)
_upload_last_check = [0.0]


def upload_tick() -> None:
    """Auto-upload the approved clip queue to YouTube Shorts via the signed-in browser.

    Every tick (throttled): refresh post drafts, then upload unposted approved clips
    in schedule order (today's pick first, then any older unposted ones) through the
    `yt_upload` browser driver, capped at UPLOAD_PER_DAY per day.
    """
    now = time.time()
    if now - _upload_last_check[0] < UPLOAD_EVERY:
        return
    _upload_last_check[0] = now
    st = _read_json(UPLOAD_STATE, {}) or {}
    today = time.strftime("%Y-%m-%d")
    if st.get("day") != today:
        st["day"] = today
        st["count"] = 0
    if int(st.get("count") or 0) >= int(st.get("per_day") or UPLOAD_PER_DAY):
        return
    try:
        import posts_lib
        import yt_upload
    except Exception as exc:
        log(f"upload: import failed: {exc}")
        return
    try:
        posts_lib.generate(force=False)
    except Exception:
        pass
    try:
        import build_uploads
        build_uploads.write_manifest()
    except Exception:
        pass
    # Headless API uploader first (no browser, hostable); browser automation only as fallback.
    api_mod = None
    try:
        import yt_api_upload as api_mod
    except Exception:
        api_mod = None
    use_api = bool(api_mod and api_mod.auth_status().get("configured"))
    if use_api:
        try:
            update_state(current={"name": "YouTube Data API upload", "job_id": "api-upload", "status": "uploading",
                                  "source": "YouTube", "phase": "uploading batch via Data API",
                                  "progress": 0.3, "started": time.time()})
            res = api_mod.upload_pending(limit=int(st.get("per_day") or UPLOAD_PER_DAY) - int(st.get("count") or 0),
                                         privacy=st.get("privacy"))
            done = res.get("done") or []
            if res.get("ok"):
                for rec in done:
                    log(f"upload(api): queued clip uploaded → {rec.get('url')} ({str(rec.get('title', ''))[:60]})" +
                        (" [unlisted — clearance review before Public]" if rec.get("needs_review") else ""))
                if done:
                    st2 = _read_json(UPLOAD_STATE, {}) or {}
                    st2.update(last_result={"ok": True, "video_id": done[-1].get("video_id"),
                                            "url": done[-1].get("url"), "error": None, "via": "api"})
                    _write_json(UPLOAD_STATE, st2)
                if not done and res.get("due", 0) == 0:
                    log("upload: no approved clip due yet")
                return
            log(f"upload(api): {str(res.get('error'))[:180]}")
        except Exception as exc:
            log(f"upload(api) error: {exc}")
        finally:
            try:
                update_state(current=None)
            except Exception:
                pass
        return
    due = []
    up_recs = yt_upload.uploads()
    for f in sorted(yt_upload.POSTS.glob("*.json")):
        e = yt_upload._read(f, {})
        if not isinstance(e, dict):
            continue
        key = e.get("key") or f.stem
        rec = up_recs.get(key) or {}
        if rec.get("removed"):
            continue           # deleted on the channel: stays deleted, never re-uploaded
        live = bool(rec.get("video_id"))
        if (e.get("status") == "posted") or live:
            continue
        # The daily upload budget drains the approved backlog in approved_day order;
        # the schedule label is ordering only (it does not hold clips back).
        day = str(e.get("approved_day") or "")[:10]
        due.append((0 if day == today else (1 if day else 2), day, key))
    due.sort()
    # Skip clips that failed in the last 20 minutes (a dialog can stick once; retry later).
    failed_map = st.get("failed") or {}
    if isinstance(failed_map, dict) and failed_map:
        now_ts = time.time()
        fresh_fail = {k for k, v in failed_map.items() if isinstance(v, (int, float)) and now_ts - v < 1200}
        due = [d for d in due if d[2] not in fresh_fail]
    # QA gate: only upload clips that pass the editor's quality/subtitle/duplicate checks.
    try:
        import qa_gate
        clean_due = []
        for d in due:
            ok, reason = qa_gate.clip_ok(d[2])
            if ok:
                clean_due.append(d)
            else:
                log(f"upload(qa): skipped {d[2]} -> {reason}")
        due = clean_due
    except Exception as exc:
        log(f"upload: qa gate unavailable: {exc}")
    if not due:
        st.update(last_try=time.strftime("%Y-%m-%d %H:%M:%S"), last_error="")
        _write_json(UPLOAD_STATE, st)
        return
    auth = yt_upload.auth_status()
    if not auth.get("configured"):
        st.update(last_try=time.strftime("%Y-%m-%d %H:%M:%S"), last_error=auth.get("hint", ""))
        _write_json(UPLOAD_STATE, st)
        if st.get("notified_hint") != auth.get("hint"):
            st["notified_hint"] = auth.get("hint")
            _write_json(UPLOAD_STATE, st)
            log("upload: browser uploader not ready — " + auth.get("hint", "")[:160])
        return
    budget = int(st.get("per_day") or UPLOAD_PER_DAY) - int(st.get("count") or 0)
    # Upload a small batch per tick so the queue keeps rendering between uploads
    # (at 1/tick and UPLOAD_EVERY=150s this drains ~24/hr up to the daily cap).
    # One upload per tick by default: spaced out, never a burst (CQ_UPLOAD_BATCH overrides).
    batch = max(1, int(os.environ.get("CQ_UPLOAD_BATCH") or 3))
    uploaded_any = 0
    for _prio, _day, key in due[:max(0, min(budget, batch))]:
        try:
            _e = yt_upload._read(yt_upload.POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', key)}.json", {}) or {}
            update_state(current={"name": _e.get("title") or key, "job_id": key, "status": "uploading",
                                  "source": "YouTube", "phase": "uploading to YouTube (unlisted review)",
                                  "progress": 0.35, "started": time.time()})
        except Exception:
            pass
        try:
            rec = yt_upload.upload_post(key, privacy=st.get("privacy") or "public")
        except Exception as exc:
            rec = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        st.update(last_try=time.strftime("%Y-%m-%d %H:%M:%S"), last_key=key,
                  last_result={"ok": rec.get("ok"), "video_id": rec.get("video_id"), "url": rec.get("url"),
                               "error": rec.get("error")})
        if rec.get("ok") and rec.get("video_id"):
            st["count"] = int(st.get("count") or 0) + 1
            st["last_error"] = ""
            uploaded_any += 1
            note = " [unlisted — clearance review before Public]" if rec.get("needs_review") else ""
            log(f"upload: queued clip uploaded → {rec.get('url')} ({rec.get('title', '')[:60]}){note}")
        else:
            st["last_error"] = str(rec.get("error") or "upload failed")[:300]
            fm = st.get("failed") if isinstance(st.get("failed"), dict) else {}
            fm[key] = time.time()
            st["failed"] = fm
            _write_json(UPLOAD_STATE, st)
            log(f"upload: {key} failed — {st['last_error'][:180]}")
            break
    _write_json(UPLOAD_STATE, st)
    try:
        update_state(current=None)
    except Exception:
        pass
    if not uploaded_any and not st.get("last_error"):
        log("upload: no approved clip due yet")


def _read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def discover_now(limit: int = 3) -> dict:
    """Force a history-driven discovery run (Studio button / CLI)."""
    import history_discovery
    res = history_discovery.discover(limit=limit, use_channels=True, dry=False)
    try:
        st = json.loads(HISTORY_CHECK_FILE.read_text(encoding="utf-8")) if HISTORY_CHECK_FILE.exists() else {}
    except Exception:
        st = {}
    st["last_run_ts"] = time.time()
    st["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
    st.setdefault("runs", []).append({"at": st["last_run"], "picked": [c.get("id") for c in res.get("picked", [])],
                                       "titles": [c.get("title") for c in res.get("picked", [])],
                                       "queries": res.get("queries")})
    st["runs"] = st["runs"][-30:]
    HISTORY_CHECK_FILE.write_text(json.dumps(st, indent=2, ensure_ascii=False), encoding="utf-8")
    return res


def main() -> int:
    ensure_dirs()
    if not acquire_singleton():
        log("another daemon is already running; exiting")
        return 0
    log(f"daemon started (pid {os.getpid()})")
    try:
        threading.Thread(target=_heartbeat_loop, daemon=True, name="heartbeat").start()
    except Exception:
        pass
    playlist_checked = 0.0
    history_checked = 0.0
    # Make sure the clipper never pops a console window on Windows.
    while True:
        try:
            # Paused: skip every automation (jobs, uploads, auto-publish, recut,
            # discovery) — tick() only returns the sleep delay; the heartbeat thread
            # keeps the daemon marked alive.
            if load_state().get("paused"):
                delay = tick()
                end = time.time() + delay
                while time.time() < end:
                    time.sleep(0.5)
                continue
            # Daily playlist scan: queue any videos added to the configured playlist
            # (playlist_scan exits instantly if no URL is set or it already ran today).
            # Also runs when the queue is empty (see tick), so a new playlist video
            # starts processing even between daily scans.
            if time.time() - playlist_checked > 300:
                playlist_checked = time.time()
                try:
                    import playlist_scan
                    res = playlist_scan.scan(force=False)
                    if res.get("queued"):
                        log(f"playlist: queued {len(res['queued'])} new video(s) {res['queued']}")
                    elif not res.get("ok") and res.get("error") and "no playlist" not in res.get("error", ""):
                        log(f"playlist scan: {res['error'][:160]}")
                except Exception as exc:
                    log(f"playlist scan error: {exc}")
            # Denied clips: re-cut a few with ~1 min more source material so
            # "no payoff" / "cuts off" rejections get a second chance.
            try:
                recut_denied_tick()
            except Exception as exc:
                log(f"recut error: {exc}")
            # History-driven discovery: learns from approvals/denials, queues
            # matching videos from the roster + topics the user liked.
            if time.time() - history_checked > HISTORY_EVERY:
                history_checked = time.time()
                try:
                    history_discover_tick()
                except Exception as exc:
                    log(f"history discovery error: {exc}")
            # Daily upload: today's approved clip → YouTube Shorts (needs OAuth client)
            try:
                upload_tick()
            except Exception as exc:
                log(f"upload error: {exc}")
            # Clearance hold passed: unlisted -> Public
            try:
                auto_publish_tick()
            except Exception as exc:
                log(f"auto-publish error: {exc}")
            # Facebook Reels: same reels, same day (API when configured)
            try:
                facebook_tick()
            except Exception as exc:
                log(f"facebook error: {exc}")
            delay = tick()
        except SystemExit:
            raise
        except Exception as exc:  # pragma: no cover
            log(f"loop error: {exc}")
            delay = 10.0
        # Responsive sleep so stop/pause reacts quickly — keep the heartbeat fresh
        # while idle so the watchdog doesn't think the daemon died and spawn twins.
        end = time.time() + delay
        beat = time.time()
        while time.time() < end:
            time.sleep(min(1.0, max(0.0, end - time.time())))
            if time.time() - beat >= 2.0:
                beat = time.time()
                try:
                    update_state()
                except Exception:
                    pass


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException as _exc:  # keep a traceback on disk when launched via pythonw (no console)
        import traceback
        try:
            (HERE / "appdata" / "logs").mkdir(parents=True, exist_ok=True)
            with open(HERE / "appdata" / "logs" / "daemon_crash.log", "a", encoding="utf-8") as fh:
                fh.write("\n[" + time.strftime("%Y-%m-%d %H:%M:%S") + "]\n" + traceback.format_exc())
        except Exception:
            pass
        raise
