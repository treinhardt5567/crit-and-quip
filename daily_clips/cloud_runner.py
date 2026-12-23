#!/usr/bin/env python3
"""Crit & Quip — headless cloud runner (GitHub Actions / any small VPS).

One run does everything the local daemon does, without a browser:
  1. flip Unlisted uploads whose clearance hold has passed to Public (Data API)
  2. upload approved, unposted clips via the YouTube Data API (yt_api_upload)
  3. if nothing was due: pull the next unseen video from the configured playlist,
     clip it with clipper.py, auto-approve the best clip(s), make post drafts, upload

State is the normal appdata JSON (uploads.json, upload_state.json, Posts/,
Pending approval/, upload_state.json) plus appdata/cloud_state.json (sources seen,
auto-approve log), so the local board/Studio stay in sync when the repo is pulled.

Secrets (GitHub Actions -> Settings -> Secrets, or env on a VPS):
  CQ_YT_CLIENT_JSON   contents of the OAuth desktop client JSON (client_secret.json)
  CQ_YT_TOKEN_JSON    contents of appdata/yt_token.json (from: python yt_api_upload.py --auth)
When those env vars are set they are written to the usual appdata files.

Usage:
  python cloud_runner.py [--max-uploads 1] [--auto-approve 1] [--no-clip] [--dry]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT))

APP = HERE / "appdata"
CLOUD_STATE = APP / "cloud_state.json"


def _read(p: Path, default=None):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(p: Path, obj) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)


def cstate() -> dict:
    return _read(CLOUD_STATE, {}) or {}


def save_cstate(d: dict) -> None:
    _write(CLOUD_STATE, d)


def materialize_secrets() -> None:
    """Write OAuth JSON from env (CI secrets) into the files the uploader reads."""
    for env, name in (("CQ_YT_CLIENT_JSON", "yt_client_secret.json"), ("CQ_YT_TOKEN_JSON", "yt_token.json")):
        raw = (os.environ.get(env) or "").strip()
        if raw:
            dest = APP / name
            try:
                json.loads(raw)          # only write valid JSON
                dest.write_text(raw, encoding="utf-8")
            except Exception as exc:
                print(f"[cloud] {env} is not valid JSON: {exc}")


def playlist_ids(url: str, limit: int = 30) -> list[str]:
    """Newest video ids in a playlist (yt-dlp flat playlist; no video download)."""
    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--dump-single-json",
           "--no-warnings", "--playlist-end", str(limit), url]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if p.returncode != 0:
            print("[cloud] playlist scan failed:", (p.stderr or p.stdout or "")[-200:])
            return []
        data = json.loads(p.stdout)
        return [e.get("id") for e in (data.get("entries") or []) if e.get("id")]
    except Exception as exc:
        print("[cloud] playlist scan error:", exc)
        return []


def search_ids(query: str, limit: int = 20) -> list[str]:
    """Video ids from a YouTube search (yt-dlp ytsearch). Fallback source when
    configured playlists are empty/invalid/exhausted."""
    cmd = [sys.executable, "-m", "yt_dlp", "--flat-playlist", "--dump-single-json",
           "--no-warnings", "--playlist-end", str(limit), "ytsearch:" + query]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
        if p.returncode != 0:
            print("[cloud] search scan failed:", (p.stderr or p.stdout or "")[-200:])
            return []
        data = json.loads(p.stdout)
        return [e.get("id") for e in (data.get("entries") or []) if e.get("id")]
    except Exception as exc:
        print("[cloud] search scan error:", exc)
        return []


def pick_next_source() -> str | None:
    """Next URL to clip: manual cloud queue first, then the newest unseen playlist video,
    then a YouTube search fallback so the cloud never runs dry of sources."""
    st = cstate()
    urls = list(st.get("urls") or [])
    if urls:
        url = urls[0]
        st["urls"] = urls[1:]
        save_cstate(st)
        return url
    cfg = _read(APP / "playlist.json", {}) or {}
    pls = [p.get("url") for p in (cfg.get("playlists") or []) if p.get("enabled", True) and p.get("url")]
    if not pls and cfg.get("url"):
        pls = [cfg["url"]]
    seen = set(st.get("seen_sources") or [])
    for url in pls:
        for vid in playlist_ids(url):
            if vid not in seen:
                return "https://www.youtube.com/watch?v=" + vid
    # Fallback: search recent gaming content so the cloud keeps producing clips.
    queries = cfg.get("search_queries") or ["gaming funny moments", "gaming highlights"]
    for q in queries:
        for vid in search_ids(q):
            if vid not in seen:
                print(f"[cloud] using search fallback for query: {q}")
                return "https://www.youtube.com/watch?v=" + vid
    return None


def clip_source(url: str) -> Path | None:
    """Fetch + clip one source through the daemon's normal job pipeline."""
    import queue_daemon as qd
    qd.ensure_dirs()
    stamp = time.strftime("%Y%m%d-%H%M%S")
    base = f"cloud-{stamp}"
    (qd.QUEUE / f"{base}.url").write_text(url + "\n", encoding="utf-8")
    cfg = _read(APP / "playlist.json", {}) or {}
    opts = dict(cfg.get("options") or {})
    opts.setdefault("clips", 3)
    opts.setdefault("clip_length", 26)
    (qd.QUEUE / f"{base}.json").write_text(json.dumps(opts, indent=1), encoding="utf-8")
    job = qd.claim_next_job()
    if not job:
        print("[cloud] could not claim job")
        return None
    qd.update_state(current={"name": job["name"], "job_id": job["job_id"], "status": "fetching", "started": time.time()})
    try:
        qd.process_job(job)
    finally:
        try:
            qd.update_state(current=None)
        except Exception:
            pass
    cands = sorted(qd.PENDING.glob(f"{qd.clean_name(base)}_*.json"), key=lambda p: p.stat().st_mtime)
    if not cands:
        print("[cloud] no pending file produced")
        return None
    st = cstate()
    vid = ""
    parts = url.rstrip("/").split("v=")
    if len(parts) > 1:
        vid = parts[1].split("&")[0]
    if vid:
        st.setdefault("seen_sources", []).append(vid)
        st["seen_sources"] = list(dict.fromkeys(st["seen_sources"]))[-500:]
    st.setdefault("clipped", []).append({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "url": url, "file": str(cands[-1])})
    st["clipped"] = st["clipped"][-200:]
    save_cstate(st)
    return cands[-1]


def auto_approve(pending_file: Path, n: int = 1) -> list[str]:
    """Approve the top-n passing clips of a pending batch (compliance is re-checked)."""
    import compliance
    import paste_window as pw
    d = _read(pending_file, {}) or {}
    clips = []
    for c in d.get("clips", []):
        if c.get("status") not in (None, "pending"):
            continue
        try:
            comp = compliance.evaluate(c)
        except Exception:
            comp = {"status": "review"}
        if comp.get("status") == "blocked":
            continue
        clips.append((float(c.get("score") or 0), c))
    clips.sort(key=lambda x: -x[0])
    approved = []
    for _score, c in clips[:max(0, n)]:
        pid = f"{pending_file.stem}::{Path(c['file']).name}"
        try:
            pw.decide(pid, "approved", None)
            approved.append(pid)
        except Exception as exc:
            print("[cloud] approve failed", pid, exc)
    return approved


def make_posts() -> None:
    try:
        import posts_lib
        posts_lib.generate(force=False)
    except Exception as exc:
        print("[cloud] posts_lib:", exc)
    try:
        import build_uploads
        build_uploads.write_manifest()
    except Exception as exc:
        print("[cloud] build_uploads:", exc)


def publish_due() -> int:
    """Unlisted -> Public after the clearance hold (Data API)."""
    try:
        import signals
        import yt_api_upload as api
    except Exception as exc:
        print("[cloud] publish imports:", exc)
        return 0
    due = signals.auto_publish_due()
    if not due:
        return 0
    vids = [u.get("video_id") for u in due if u.get("video_id")]
    if not vids:
        return 0
    res = api.make_public_video_ids(vids)
    print(f"[cloud] published: done={res.get('done')} failed={res.get('failed')}")
    return len(res.get("done") or [])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-uploads", type=int, default=1)
    ap.add_argument("--auto-approve", type=int, default=1, help="clips to auto-approve per new batch")
    ap.add_argument("--no-clip", action="store_true", help="only upload/publish, never fetch a new source")
    ap.add_argument("--dry", action="store_true", help="report what would happen; no uploads")
    args = ap.parse_args(argv)

    materialize_secrets()
    try:
        import yt_api_upload as api
    except Exception as exc:
        print("[cloud] yt_api_upload unavailable:", exc)
        return 2
    auth = api.auth_status()
    print("[cloud] auth:", {k: auth.get(k) for k in ("configured", "has_refresh_token")}, auth.get("hint", ""))
    if not auth.get("configured"):
        return 2

    published = 0
    uploaded = 0
    try:
        published = publish_due()
    except Exception as exc:
        print("[cloud] publish_due error:", exc)

    try:
        res = api.upload_pending(limit=args.max_uploads, dry=args.dry)
        for rec in (res.get("done") or []):
            uploaded += 1
            print("[cloud] uploaded:", rec.get("url"), "|", str(rec.get("title", ""))[:60], "|", rec.get("privacy"))
        if res.get("error"):
            print("[cloud] upload_pending:", str(res.get("error"))[:200])
    except Exception as exc:
        print("[cloud] upload_pending error:", exc)

    if uploaded == 0 and not args.no_clip and not args.dry:
        url = pick_next_source()
        print("[cloud] next source:", url)
        if url:
            pf = clip_source(url)
            if pf:
                approved = auto_approve(pf, n=args.auto_approve)
                print("[cloud] auto-approved:", approved)
                make_posts()
                try:
                    res = api.upload_pending(limit=args.max_uploads, dry=args.dry)
                    for rec in (res.get("done") or []):
                        uploaded += 1
                        print("[cloud] uploaded:", rec.get("url"), "|", str(rec.get("title", ""))[:60], "|", rec.get("privacy"))
                    if res.get("error"):
                        print("[cloud] upload_pending:", str(res.get("error"))[:200])
                except Exception as exc:
                    print("[cloud] upload_pending error:", exc)

    try:
        rt = api.retry_failed(limit=5)
        if rt.get("retried"):
            uploaded += len(rt.get("recovered") or [])
            print(f"[cloud] retry: {rt.get('retried')} retried, {len(rt.get('recovered') or [])} recovered, "
                  f"{len(rt.get('deferred_rate_limit') or [])} deferred (quota), {len(rt.get('still_failed') or [])} still failing")
            for sf in rt.get("still_failed") or []:
                print("[cloud]   still failed:", str(sf.get("key", ""))[:44], "|", sf.get("error", "")[:100])
    except Exception as exc:
        print("[cloud] retry_failed error:", exc)

    print(f"[cloud] done: uploaded={uploaded} published={published}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
