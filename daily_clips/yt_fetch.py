#!/usr/bin/env python3
"""Crit & Quip — fetch a YouTube video's source + transcript for clipping.

Usage: python yt_fetch.py <watch-or-share-url-or-id> [--out DIR] [--height 1080]

Tries several yt-dlp player clients; if YouTube asks for a sign-in, retries with
cookies from a local browser profile (Chrome "Profile 1" first — the one signed
into the Crit & Quip channel). Transcript comes from the human "en-US" captions
if present, else the auto "en" track (which is split into readable chunks).

Output in --out (default: <project>/../videos):
  <id>.mp4              merged source (video + audio)
  <id>.captions.json    transcript segments [{start,end,text}] for clipper.py --transcript
  <id>.meta.json        title / channel / duration / url
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT = HERE.parent
DEFAULT_OUT = PROJECT.parent / "videos"  # scratch/<session>/videos (keeps big sources out of the tool folder)


def video_id(url_or_id: str) -> str:
    s = url_or_id.strip()
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", s)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", s):
        return s
    raise SystemExit(f"not a YouTube URL or video id: {url_or_id}")


def run(cmd: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


COOKIES_FILE = HERE / "appdata" / "cookies.txt"


def ytdlp_base(clients: list[str] | None = None, cookies: str | None = None) -> list[str]:
    cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-playlist", "--retries", "5",
           "--socket-timeout", "30", "--js-runtimes", "node"]
    # A cookies.txt exported by export_cookies.py is the most reliable path on
    # machines where yt-dlp can't decrypt the browser's cookie DB directly.
    try:
        has_cookies = COOKIES_FILE.exists() and any(
            line.strip() and not line.startswith("#") for line in COOKIES_FILE.read_text(encoding="utf-8", errors="ignore").splitlines())
    except OSError:
        has_cookies = False
    if has_cookies:
        cmd += ["--cookies", str(COOKIES_FILE)]
    if clients:
        cmd += ["--extractor-args", "youtube:player_client=" + ",".join(clients)]
    if cookies:
        cmd += ["--cookies-from-browser", cookies]
    return cmd


def probe(vid: str) -> dict | None:
    """Metadata via any client that works (no login needed usually)."""
    for clients in (None, ["android_vr"], ["web"], ["web_safari"], ["ios"]):
        base = ytdlp_base(clients)
        p = run(base + ["--skip-download", "--dump-single-json", f"https://www.youtube.com/watch?v={vid}"], timeout=120)
        if p.returncode == 0:
            try:
                return json.loads(p.stdout)
            except Exception:
                pass
        if "Sign in to confirm" in p.stdout and "cookies" in p.stdout:
            continue
    return None


def fetch_transcript(vid: str) -> list[dict] | None:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except Exception as exc:
        print(f"  (youtube-transcript-api unavailable: {exc})")
        return None
    api = YouTubeTranscriptApi()
    last = None
    for langs in (["en-US"], ["en"]):
        try:
            tr = api.fetch(vid, languages=langs)
            segs = [{"start": round(float(s.start), 3), "end": round(float(s.start + s.duration), 3),
                     "text": re.sub(r"\s+", " ", str(s.text)).strip()} for s in tr]
            segs = [s for s in segs if s["text"] and s["end"] > s["start"]]
            if segs:
                return segs
        except Exception as exc:
            last = exc
    print(f"  (transcript fetch failed: {type(last).__name__}: {str(last)[:160]})")
    return None


def download(vid: str, out: Path, height: int) -> tuple[Path, str | None]:
    """Download best <=height mp4 video + m4a audio; return (final_mp4, cookies_used)."""
    out.mkdir(parents=True, exist_ok=True)
    final = out / f"{vid}.mp4"
    if final.exists() and final.stat().st_size > 500_000:
        return final, None
    header = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36",
              "Accept-Language": "en-US,en;q=0.9"}
    # yt-dlp cannot mux here (no ffprobe), so grab the two streams and mux with ffmpeg.
    vfmt = f"bv*[ext=mp4][height<={height}]/bv*[height<={height}]/bv*"
    attempts: list[tuple[list[str] | None, str | None]] = [
        # Plain yt-dlp (default client mix) currently returns real format URLs while
        # forcing web_safari/ios/web often yields storyboards only — try it first.
        (None, None), (["android_vr"], None), (["web_safari", "ios"], None), (["web"], None), (["tv"], None),
        (["web_safari", "ios", "web"], "chrome:Profile 1"), (None, "chrome:Profile 1"), (None, "chrome"),
        (["tv"], "chrome:Profile 1"),
    ]
    last_err = ""
    cookies_broken = False
    for clients, cookies in attempts:
        if cookies and cookies_broken:
            continue  # DPAPI can't decrypt this browser's cookie DB; retrying only wastes time
        base = ytdlp_base(clients, cookies)
        # headers avoid some bot checks
        base += ["--add-headers", f"User-Agent:{header['User-Agent']}", "--add-headers", f"Accept-Language:{header['Accept-Language']}"]
        p = run(base + ["-f", vfmt, "-o", str(out / f"{vid}.v.%(ext)s"), f"https://www.youtube.com/watch?v={vid}"], timeout=1500)
        if p.returncode != 0:
            last_err = (p.stdout or "").strip().splitlines()[-1] if p.stdout.strip() else f"exit {p.returncode}"
            print(f"  video via {clients} cookies={cookies}: {last_err[:160]}")
            if cookies and ("DPAPI" in last_err or "decrypt" in last_err.lower() or "cookie" in last_err.lower()):
                cookies_broken = True
                print("  (browser cookies unavailable on this machine; skipping cookie attempts)")
            continue
        p2 = run(base + ["-f", "ba[ext=m4a]/ba", "-o", str(out / f"{vid}.a.%(ext)s"), f"https://www.youtube.com/watch?v={vid}"], timeout=900)
        if p2.returncode != 0:
            last_err = (p2.stdout or "").strip().splitlines()[-1] if p2.stdout.strip() else f"exit {p2.returncode}"
            print(f"  audio via {clients} cookies={cookies}: {last_err[:160]}")
            continue
        vfiles = sorted(out.glob(f"{vid}.v.*"))
        afiles = sorted(out.glob(f"{vid}.a.*"))
        if not vfiles or not afiles:
            last_err = "download produced no files"
            continue
        try:
            import imageio_ffmpeg
            ff = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ff = "ffmpeg"
        mux = subprocess.run([ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(vfiles[0]), "-i", str(afiles[0]),
                              "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movflags", "+faststart", str(final)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if mux.returncode != 0 or not final.exists():
            last_err = "ffmpeg mux failed: " + mux.stdout[-300:]
            continue
        for f in vfiles + afiles:
            try:
                f.unlink()
            except OSError:
                pass
        return final, cookies
    raise RuntimeError(f"download failed for {vid}: {last_err[:300]}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("url")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--height", type=int, default=1080)
    args = ap.parse_args(argv)
    vid = video_id(args.url)
    out = Path(args.out)
    meta = probe(vid) or {}
    print(f"video: {vid} {meta.get('title', '?')!r} ({meta.get('duration', '?')}s) by {meta.get('channel', '?')}")
    segs = fetch_transcript(vid)
    if segs:
        (out / f"{vid}.captions.json").write_text(json.dumps(segs, indent=1, ensure_ascii=False), encoding="utf-8")
        print(f"transcript: {len(segs)} segments")
    mp4, cookies = download(vid, out, args.height)
    info = {
        "id": vid, "url": f"https://www.youtube.com/watch?v={vid}", "title": meta.get("title", vid),
        "channel": meta.get("channel", ""), "uploader": meta.get("uploader", ""),
        "license": meta.get("license") or "",
        "duration": meta.get("duration"), "upload_date": meta.get("upload_date"),
        "description": (meta.get("description") or "")[:600], "mp4": str(mp4),
        "transcript": str(out / f"{vid}.captions.json") if segs else None, "cookies": cookies,
    }
    # Keep richer discovery metadata (playlist/RSS title + full description) if present.
    mf = out / f"{vid}.meta.json"
    try:
        old = json.loads(mf.read_text(encoding="utf-8"))
        for k, v in old.items():
            if v and not info.get(k):
                info[k] = v
        if len(str(old.get("description") or "")) > len(str(info.get("description") or "")):
            info["description"] = old["description"]
    except Exception:
        pass
    mf.write_text(json.dumps(info, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"done: {mp4}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
