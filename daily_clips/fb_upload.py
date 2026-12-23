#!/usr/bin/env python3
"""Upload approved Crit & Quip reels to Facebook (Page Reels / video).

The same clip that goes to YouTube Shorts is posted to the Facebook Page as a
Reel. Two paths, same as the YouTube uploader:

  * API (headless, the reliable one): a long-lived **Page access token** with
    `pages_manage_posts` + `pages_read_engagement` (and `pages_manage_engagement`
    for scheduling). Put it in `daily_clips/appdata/fb_config.json`:
        {"page_id": "1234567890", "page_token": "EAAG...", "privacy": "public"}
    Then `python daily_clips/fb_upload.py --upload` works without any browser.
    Get a token once at https://developers.facebook.com/tools/explorer/ (select
    the Page → "Get Page Access Token") or via a Facebook app's Graph API
    Explorer with `pages_manage_posts`.

  * Browser (fallback): when the browse relay is connected to a profile that is
    signed in to Facebook, `--browser` opens facebook.com/<page>/reels/create
    and drives the native "Add video" dialog (same technique as yt_upload.py).

State lives in `appdata/fb_uploads.json` (per post key: video details, ok, error)
and `appdata/fb_upload_state.json` (per-day count, failed cooldowns).

Usage:
  python fb_upload.py --status
  python fb_upload.py --next 1 [--dry]
  python fb_upload.py --key <post_key>
  python fb_upload.py --all-pending
  python fb_upload.py --set-token <page_id> <page_token>
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "appdata"
POSTS = APP / "Posts"
CFG = APP / "fb_config.json"
UPLOADS = APP / "fb_uploads.json"
STATE = APP / "fb_upload_state.json"
PER_DAY = 25            # Facebook tolerates fewer automated posts per day than YouTube
FAIL_COOLDOWN = 1200.0  # same 20 min retry window as the YouTube uploader
GRAPH = "https://graph.facebook.com/v21.0"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_cfg() -> dict:
    c = _read(CFG, {}) or {}
    return {"page_id": str(c.get("page_id") or "").strip(),
            "page_token": str(c.get("page_token") or "").strip(),
            "privacy": str(c.get("privacy") or "public")}


def save_cfg(patch: dict) -> dict:
    c = load_cfg()
    c.update({k: v for k, v in (patch or {}).items() if k in c})
    _write(CFG, c)
    return c


def auth_status() -> dict:
    c = load_cfg()
    ok = bool(c["page_id"] and c["page_token"])
    hint = "" if ok else ("Facebook API not configured: put page_id + a Page access token in "
                          "daily_clips/appdata/fb_config.json (or run --set-token), or sign in to "
                          "Facebook in the browse-connected browser for the browser path.")
    return {"configured": ok, "api": ok, "page_id": c["page_id"], "hint": hint}


def uploads() -> dict:
    d = _read(UPLOADS, {}) or {}
    return d if isinstance(d, dict) else {}


def _post_for(key: str) -> dict | None:
    p = POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', key)}.json"
    e = _read(p, None)
    return e if isinstance(e, dict) else None


def _caption(entry: dict) -> str:
    v = (entry.get("variants") or {}).get("facebook") or {}
    cap = str(v.get("caption") or "").strip()
    if cap:
        return cap
    return "\n\n".join(x for x in [entry.get("title") or "", " ".join(v.get("tags") or [])] if x)


def due_posts(max_age_days: int = 7) -> list[dict]:
    """Approved+posted YouTube posts that are not yet on Facebook, oldest first.

    Facebook gets the same reels that YouTube got (so the clip passed clearance);
    the approved_day schedule is ordering only, like the YouTube backlog drain.
    """
    fb = uploads()
    out: list[dict] = []
    for f in sorted(POSTS.glob("*.json")):
        e = _read(f, {})
        if not isinstance(e, dict):
            continue
        key = e.get("key") or f.stem
        rec = fb.get(key) or {}
        if rec.get("video_id") and not rec.get("removed"):
            continue
        clip = Path(str(e.get("clip") or ""))
        if not clip.exists():
            continue
        # Only clips that actually went to YouTube (or have an explicit ok record)
        if e.get("status") != "posted" and not e.get("youtube_id"):
            continue
        out.append({"key": key, "post": e, "approved_day": str(e.get("approved_day") or "")})
    out.sort(key=lambda x: (0 if x["approved_day"] == time.strftime("%Y-%m-%d") else 1, x["approved_day"] or "9999"))
    return out


def _graph_post(path: str, data: dict, token: str, timeout: int = 120) -> dict:
    body = urllib.parse.urlencode({**data, "access_token": token}).encode("utf-8")
    req = urllib.request.Request(f"{GRAPH}/{path}", data=body, method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode("utf-8", "replace"))
        except Exception:
            err = {"error": {"message": str(exc)}}
        raise RuntimeError(f"Graph API {exc.code}: " + str((err.get("error") or {}).get("message") or err)[:300])


def api_upload(key: str, entry: dict, dry: bool = False) -> dict:
    """Headless upload through the Graph API: init → chunked upload → finish."""
    c = load_cfg()
    if not (c["page_id"] and c["page_token"]):
        return {"ok": False, "key": key, "error": "Facebook API not configured (page_id + page_token)"}
    if dry:
        return {"ok": True, "dry": True, "key": key, "title": entry.get("title")}
    clip = Path(str(entry.get("clip") or ""))
    if not clip.exists():
        return {"ok": False, "key": key, "error": f"clip missing: {clip}"}
    caption = _caption(entry)
    size = clip.stat().st_size
    desc = caption[:2000]
    # Video Reels publish flow (Page): start → upload bytes → finish.
    init = _graph_post(f"{c['page_id']}/video_reels",
                       {"upload_phase": "start", "access_token": c["page_token"]}, c["page_token"])
    video_id = str(init.get("video_id") or "")
    up_url = str(init.get("upload_url") or "")
    if not video_id or not up_url:
        raise RuntimeError("start did not return video_id/upload_url: " + json.dumps(init)[:200])
    # Upload the whole file in one request (reels limit ~1 GB; our clips are < 50 MB).
    data = clip.read_bytes()
    req = urllib.request.Request(up_url, data=data, method="POST", headers={
        "Authorization": f"OAuth {c['page_token']}", "offset": "0", "file_size": str(size),
        "Content-Type": "application/octet-stream"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            up_res = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"upload HTTP {exc.code}: {exc.read().decode('utf-8','replace')[:200]}")
    fin = _graph_post(f"{c['page_id']}/video_reels",
                      {"upload_phase": "finish", "video_id": video_id,
                       "video_state": "PUBLISHED" if c["privacy"] == "public" else "DRAFT",
                       "description": desc, "access_token": c["page_token"]}, c["page_token"])
    if not fin.get("success"):
        raise RuntimeError("finish failed: " + json.dumps(fin)[:200])
    return {"ok": True, "key": key, "video_id": video_id,
            "url": f"https://www.facebook.com/reel/{video_id}", "title": entry.get("title"),
            "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "graph", "upload_raw": up_res}


def _browse(*args, timeout: int = 120):
    import subprocess
    exe = str(Path.home() / ".local" / "bin" / "browse.exe")
    if not Path(exe).exists():
        exe = "browse"
    p = subprocess.run([exe, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return p.returncode, (p.stdout or "").strip()


def browser_upload(key: str, entry: dict, dry: bool = False) -> dict:
    """Fallback: post the clip through the signed-in browser (browse relay).

    Reels composer: https://www.facebook.com/reel/create → "Add video" file input.
    """
    rc, out = _browse("status", "--json", timeout=30)
    if rc != 0 or '"connected": true' not in out:
        return {"ok": False, "key": key, "error": "browse relay not connected"}
    clip = Path(str(entry.get("clip") or ""))
    if not clip.exists():
        return {"ok": False, "key": key, "error": f"clip missing: {clip}"}
    if dry:
        return {"ok": True, "dry": True, "key": key}
    tab = "fb-reel"
    rc, out = _browse("tabs", "new", "--id", tab, "--url", "https://www.facebook.com/reel/create", "--keepOpen", timeout=90)
    if rc != 0:
        return {"ok": False, "key": key, "error": "could not open Facebook reel composer: " + out[:120]}
    time.sleep(5)
    # If Facebook asks to log in, stop with a clear message (never loop on a login wall).
    rc, body = _browse("eval", tab, "--expression", "(document.body.innerText||'').slice(0,400)", timeout=30)
    if re.search(r"log in|create new account|password", body or "", re.I) and not re.search(r"reel|video", body or "", re.I):
        _browse("tabs", "close", "--tab", tab, timeout=20)
        return {"ok": False, "key": key, "error": "Facebook is not signed in in the browse browser — log in once in Edge to enable browser uploads"}
    rc, out = _browse("upload", tab, "--selector", "input[type=file]", "--files", str(clip), timeout=300)
    if rc != 0:
        _browse("tabs", "close", "--tab", tab, timeout=20)
        return {"ok": False, "key": key, "error": "file input not found on the reel composer: " + out[:160]}
    # Caption
    cap = _caption(entry)
    _browse("eval", tab, "--expression",
            "(async () => { const ta=[...document.querySelectorAll('[contenteditable=true], textarea')].find(x=>x.offsetParent!==null);"
            " if (!ta) return 'none'; ta.focus(); document.execCommand('insertText', false, " + json.dumps(cap[:1800]) + "); return 'typed'; })()",
            timeout=30)
    time.sleep(3)
    # Wait for the reel to finish processing, then Publish.
    for _ in range(40):
        rc, out = _browse("eval", tab, "--expression",
                          "(() => { const b=[...document.querySelectorAll('[role=button], button')].find(x=>/^Publish$/i.test((x.innerText||'').trim()) && x.getAttribute('aria-disabled')!=='true' && x.offsetParent!==null);"
                          " if (b) { b.click(); return 'clicked'; } return 'wait'; })()", timeout=30)
        if "clicked" in (out or ""):
            break
        time.sleep(6)
    else:
        _browse("tabs", "close", "--tab", tab, timeout=20)
        return {"ok": False, "key": key, "error": "Publish button never became available (reel upload stalled)"}
    time.sleep(6)
    rc, url = _browse("eval", tab, "--expression", "(document.body.innerText||'').match(/https:\\/\\/www\\.facebook\\.com\\/reel\\/\\d+/)?.[0] || ''", timeout=30)
    url = (url or "").strip().strip('"')
    _browse("tabs", "close", "--tab", tab, timeout=20)
    vid = url.rsplit("/", 1)[-1] if url else ""
    return {"ok": True, "key": key, "video_id": vid, "url": url or "https://www.facebook.com/reel/",
            "title": entry.get("title"), "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "browser"}


def upload_post(key: str, dry: bool = False, force_browser: bool = False) -> dict:
    entry = _post_for(key)
    if entry is None:
        return {"ok": False, "key": key, "error": "post not found"}
    recs = uploads()
    old = recs.get(key) or {}
    if old.get("video_id") and not old.get("removed") and not dry:
        return {"ok": True, "key": key, "skipped": True, "reason": "already on Facebook", "video_id": old["video_id"], "url": old.get("url")}
    try:
        if not force_browser and auth_status()["api"]:
            rec = api_upload(key, entry, dry=dry)
        else:
            rec = browser_upload(key, entry, dry=dry)
    except Exception as exc:
        rec = {"ok": False, "key": key, "error": f"{type(exc).__name__}: {exc}"}
    if dry:
        return rec
    rec.setdefault("at", time.strftime("%Y-%m-%d %H:%M:%S"))
    rec.setdefault("title", entry.get("title"))
    recs[key] = rec
    _write(UPLOADS, recs)
    st = _read(STATE, {}) or {}
    today = time.strftime("%Y-%m-%d")
    if st.get("day") != today:
        st["day"] = today
        st["count"] = 0
    if rec.get("ok") and rec.get("video_id"):
        st["count"] = int(st.get("count") or 0) + 1
        st["last_ok"] = rec["at"]
        (st.get("failed") or {}).pop(key, None)
    else:
        fm = st.get("failed") if isinstance(st.get("failed"), dict) else {}
        fm[key] = time.time()
        st["failed"] = fm
        st["last_error"] = str(rec.get("error") or "")[:300]
    st["last_try"] = rec["at"]
    st["last_key"] = key
    _write(STATE, st)
    return rec


def next_keys(n: int = 1) -> list[str]:
    st = _read(STATE, {}) or {}
    failed = st.get("failed") or {}
    now = time.time()
    today = time.strftime("%Y-%m-%d")
    if st.get("day") != today:
        st = {**st, "day": today, "count": 0}
        _write(STATE, st)
    budget = int(st.get("per_day") or PER_DAY) - int(st.get("count") or 0)
    if budget <= 0:
        return []
    out = []
    for item in due_posts():
        k = item["key"]
        if isinstance(failed, dict) and now - float(failed.get(k) or 0) < FAIL_COOLDOWN:
            continue
        out.append(k)
        if len(out) >= min(n, budget):
            break
    return out


def upload_pending(limit: int = 1, dry: bool = False) -> dict:
    keys = next_keys(limit)
    done, errors = [], []
    for k in keys:
        r = upload_post(k, dry=dry)
        if r.get("ok") and not r.get("dry"):
            done.append(r)
        elif not r.get("ok"):
            errors.append(r.get("error") or "upload failed")
            break
    return {"ok": not errors, "done": done, "errors": errors, "due": len(keys)}


def status() -> dict:
    st = _read(STATE, {}) or {}
    fb = uploads()
    ok = [r for r in fb.values() if r.get("ok") and r.get("video_id")]
    due = due_posts()
    return {"configured": auth_status()["configured"], "api": auth_status()["api"],
            "uploads": len(ok), "due": len(due), "count_today": int(st.get("count") or 0),
            "per_day": int(st.get("per_day") or PER_DAY), "last_error": st.get("last_error", ""),
            "last_ok": st.get("last_ok", "")}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Crit & Quip → Facebook Reels uploader")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--next", type=int, default=0, help="upload the next N due posts")
    ap.add_argument("--all-pending", action="store_true")
    ap.add_argument("--key", default="")
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--browser", action="store_true", help="force the browser path")
    ap.add_argument("--set-token", nargs=2, metavar=("PAGE_ID", "PAGE_TOKEN"))
    ap.add_argument("--set-privacy", choices=["public", "draft"])
    args = ap.parse_args(argv)
    if args.set_token:
        save_cfg({"page_id": args.set_token[0], "page_token": args.set_token[1]})
        print(json.dumps(auth_status()))
        return 0
    if args.set_privacy:
        save_cfg({"privacy": args.set_privacy})
    if args.status:
        print(json.dumps({**status(), "posts_due": [d["key"] for d in due_posts()][:10]}, indent=2))
        return 0
    if args.key:
        r = upload_post(args.key, dry=args.dry, force_browser=args.browser)
        print(json.dumps(r, indent=2))
        return 0 if r.get("ok") else 1
    if args.all_pending or args.next:
        n = 0 if args.all_pending else args.next
        res = upload_pending(limit=n if n else 999, dry=args.dry)
        print(json.dumps({k: v for k, v in res.items() if k != "done"} | {"uploaded": [(d.get("video_id"), d.get("url")) for d in res.get("done", [])]}, indent=2))
        return 0 if res.get("ok") else 1
    ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
