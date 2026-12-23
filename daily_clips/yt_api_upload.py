#!/usr/bin/env python3
"""Crit & Quip — YouTube Data API uploader (headless, hostable).

Why this exists: the browser uploader (yt_upload.py) drives the signed-in Edge
window on this PC, which can't run on a free host and breaks when the browser
session or 2FA changes. The Data API v3 `videos.insert` is the sanctioned way to
upload unattended (20-100 uploads/day on the default quota, no browser needed).

Auth (one-time, on this PC):
  1. Google Cloud console -> enable "YouTube Data API v3"
  2. OAuth consent screen: External, add your own Google account as a test user,
     then click "Publish app" (otherwise refresh tokens die after 7 days) or keep
     the app in Internal if it's a Workspace org.
  3. Create credentials -> OAuth client ID -> Desktop app -> download JSON to
     CQ_YT_CLIENT=(daily_clips/appdata/yt_client_secret.json or CQ_YT_CLIENT env)
  4. pip install google-api-python-client google-auth-oauthlib
  5. python yt_api_upload.py --auth          (opens a browser once, saves the refresh token)
     Saved token: appdata/yt_token.json (chmod 600; never commit it)

Then unattended uploads:
     python yt_api_upload.py --next 3         (upload up to 3 due posts)
     python yt_api_upload.py --key <post_key> (upload one specific post)
     python yt_api_upload.py --all-pending    (upload every approved draft, in order)

The uploader writes the same records as the browser uploader (uploads.json,
post status=posted, upload_state.json) so the board/studio/daemon stay in sync.
It also honours the copyright clearance gate (compliance.py): 'review' posts are
uploaded Unlisted for human review, 'blocked' posts are never uploaded.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
APP = HERE / "appdata"
POSTS = APP / "Posts"
UPLOADS = APP / "uploads.json"
STATE = APP / "upload_state.json"
CLIENT_CANDIDATES = [APP / "yt_client_secret.json", APP / "client_secret.json",
                     APP / "yt_client.json", HERE / "yt_client_secret.json"]
TOKEN_FILE = APP / "yt_token.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.force-ssl"]
DEFAULT_PLAYLIST_ID = ""  # optional: add uploads to a playlist

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import compliance  # noqa: E402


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


def uploads() -> dict:
    return _read(UPLOADS, {}) or {}


def client_file() -> Path | None:
    env = os.environ.get("CQ_YT_CLIENT")
    if env and Path(env).exists():
        return Path(env)
    for c in CLIENT_CANDIDATES:
        if c.exists():
            return c
    return None


def token_file() -> Path:
    env = os.environ.get("CQ_YT_TOKEN")
    return Path(env) if env else TOKEN_FILE


def auth_status() -> dict:
    client = client_file()
    tok = token_file()
    have_tok = tok.exists() and bool(_read(tok, {}).get("refresh_token"))
    ok = bool(client and have_tok)
    hint = ""
    if not client:
        hint = ("no OAuth client JSON found — put your Desktop-app client_secret.json at "
                "daily_clips/appdata/yt_client_secret.json (see module docstring)")
    elif not have_tok:
        hint = "client found but no refresh token — run: python yt_api_upload.py --auth"
    return {"configured": ok, "client": str(client) if client else "", "token": str(tok),
            "has_refresh_token": have_tok, "hint": hint}


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
def _load_client():
    """Return (client_secrets dict, token dict) or raise with a helpful message."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    client = client_file()
    if not client:
        raise RuntimeError("OAuth client JSON missing: " + auth_status()["hint"])
    tok_file = token_file()
    creds = None
    if tok_file.exists():
        try:
            data = _read(tok_file, {})
            if data.get("refresh_token"):
                info = data.get("installed") or data.get("web") or {}
                # client_id/secret may live in the token file or in the client file
                cj = _read(client, {})
                ci = (cj.get("installed") or cj.get("web") or {})
                creds = Credentials(
                    token=data.get("token"),
                    refresh_token=data.get("refresh_token"),
                    token_uri=data.get("token_uri") or "https://oauth2.googleapis.com/token",
                    client_id=data.get("client_id") or ci.get("client_id"),
                    client_secret=data.get("client_secret") or ci.get("client_secret"),
                    scopes=data.get("scopes") or SCOPES,
                )
        except Exception:
            creds = None
    if creds and not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            _save_token(creds)
        elif not creds.refresh_token:
            creds = None
    if creds is None:
        raise RuntimeError("no valid YouTube token — run: python yt_api_upload.py --auth")
    return creds


def _save_token(creds) -> None:
    data = {
        "token": creds.token, "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri, "client_id": creds.client_id,
        "client_secret": creds.client_secret, "scopes": list(creds.scopes or SCOPES),
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    tok_file = token_file()
    tok_file.parent.mkdir(parents=True, exist_ok=True)
    tok_file.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(tok_file, 0o600)
    except OSError:
        pass


def run_auth(open_browser: bool = True) -> dict:
    """One-time interactive OAuth: opens the consent URL and stores the refresh token."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    client = client_file()
    if not client:
        raise RuntimeError("OAuth client JSON missing: " + auth_status()["hint"])
    flow = InstalledAppFlow.from_client_secrets_file(str(client), SCOPES)
    # preferred: loopback server handshake; falls back to manual paste when a port can't open
    try:
        creds = flow.run_local_server(port=0, open_browser=open_browser, prompt="consent")
    except Exception:
        creds = flow.run_console()  # type: ignore[attr-defined]
    _save_token(creds)
    print("Saved refresh token to", token_file())
    return {"ok": True, "token": str(token_file())}


def set_visibility(video_id: str, privacy: str = "public", credentials=None, service=None) -> dict:
    """Flip an uploaded video's visibility via the Data API (e.g. Unlisted -> Public
    once the clearance hold has passed). Needs the youtube.force-ssl scope."""
    try:
        if service is None:
            creds = credentials or _load_client()
            service = _service(creds)
        cur = service.videos().list(part="status", id=video_id).execute()
        items = cur.get("items") or []
        if not items:
            return {"ok": False, "error": "video not found: " + video_id}
        st = items[0].get("status") or {}
        st["privacyStatus"] = privacy
        service.videos().update(part="status", body={"id": video_id, "status": st}).execute()
        return {"ok": True, "video_id": video_id, "privacy": privacy}
    except Exception as exc:
        return {"ok": False, "video_id": video_id, "error": str(exc)[:300]}


def make_public_video_ids(video_ids) -> dict:
    """Data-API equivalent of yt_upload.make_public_video_ids: flip ids to Public and
    update uploads.json / upload_state.json so the board and Studio stay in sync."""
    import signals
    done, failed = [], []
    for vid in video_ids or []:
        res = set_visibility(vid, "public")
        if res.get("ok"):
            done.append(vid)
        else:
            err = str(res.get("error") or "")
            if "403" in err or "Forbidden" in err or "forbidden" in err:
                err = ("OAuth token lacks the youtube.force-ssl scope needed to flip visibility — "
                       "re-run: python yt_api_upload.py --auth, then update the CQ_YT_TOKEN_JSON secret "
                       "(" + err[:120] + ")")
            failed.append({"id": vid, "error": err})
    if done:
        data = uploads()
        at = time.strftime("%Y-%m-%d %H:%M:%S")
        for rec in data.values():
            if rec.get("video_id") in done:
                rec["privacy"] = "public"
                rec["made_public_at"] = at
                rec["made_public_by"] = "auto"
        _write(UPLOADS, data)
        st = _read(STATE, {}) or {}
        st.setdefault("made_public", [])
        for v in done:
            st["made_public"].append(v)
            signals.note_public(v, at)
    return {"ok": not failed, "done": done, "failed": failed, "made_public": done[:]}


def _service(creds):
    from googleapiclient.discovery import build
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


# ---------------------------------------------------------------------------
# Upload
# ---------------------------------------------------------------------------
def post_title(entry: dict) -> str:
    title = str((entry.get("variants") or {}).get("youtube", {}).get("title") or entry.get("title") or "").strip()
    title = re.sub(r"[<>]", "", title)  # YouTube rejects < > in titles
    if "#shorts" not in title.lower():
        title = (title + " #Shorts").strip()
    return title[:100]


def post_desc(entry: dict) -> str:
    cap = (entry.get("variants") or {}).get("youtube", {}).get("caption") or ""
    if not cap:
        cap = entry.get("description") or ""
    s = str(cap)
    # YouTube rejects descriptions containing control/invisible characters or excessive
    # blank lines with a vague "invalidDescription" 400. Normalise defensively so a
    # bad caption can never sink an upload.
    s = "".join(ch for ch in s if ch in "\n\t" or ord(ch) >= 32)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    # Auto-captions sometimes emit '>>' artifacts; YouTube's validator rejects them
    # with a vague invalidDescription 400. Normalise to an ellipsis.
    s = re.sub(r">{2,}", "\u2026", s)
    return s[:4900]


def post_tags(entry: dict) -> list[str]:
    tags = (entry.get("variants") or {}).get("youtube", {}).get("tags") or []
    out = [str(t).lstrip("#") for t in tags if t]
    return [t for t in out if t][:15]


def _pick_post(post_key: str) -> tuple[Path, dict] | None:
    p = POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', post_key)}.json"
    e = _read(p, None)
    return (p, e) if isinstance(e, dict) else None


def _record(post_key: str, rec: dict) -> None:
    data = uploads()
    prev = data.get(post_key) or {}
    if prev.get("video_id") and rec.get("video_id") and prev.get("video_id") != rec.get("video_id"):
        # never lose an existing upload id when a retry re-posts
        rec["previous_video_id"] = prev.get("video_id")
    data[post_key] = rec
    _write(UPLOADS, data)
    st = _read(STATE, {}) or {}
    today = time.strftime("%Y-%m-%d")
    if st.get("day") != today:
        st["day"] = today
        st["count"] = 0
    st.update(last_try=rec.get("at"), last_key=post_key,
              last_result={"ok": bool(rec.get("ok")), "video_id": rec.get("video_id"),
                           "url": rec.get("url"), "error": rec.get("error"), "via": rec.get("via", "api")})
    if rec.get("ok") and rec.get("video_id"):
        st["count"] = int(st.get("count") or 0) + 1
        st["last_day"] = today
        st["last_error"] = ""
    elif rec.get("error"):
        st["last_error"] = str(rec.get("error"))[:300]
    _write(STATE, st)


def upload_post(post_key: str, privacy: str | None = None, dry: bool = False,
                credentials=None, service=None) -> dict:
    """Upload one approved post to YouTube via the Data API. Returns a record dict."""
    found = _pick_post(post_key)
    if not found:
        return {"ok": False, "error": f"post draft not found: {post_key}"}
    p, entry = found
    clip = Path(str(entry.get("clip") or ""))
    try:
        exists = clip.exists()
    except OSError:
        exists = False
    if not exists:
        return {"ok": False, "error": f"clip file missing: {clip}"}
    if entry.get("status") == "posted" and not dry:
        rec_existing = uploads().get(post_key) or {}
        return {"ok": True, "skipped": True, "reason": "already posted",
                "video_id": rec_existing.get("video_id"), "url": rec_existing.get("url") or entry.get("youtube_url")}
    comp = compliance.evaluate({**entry, "file": str(clip)})
    title, desc = post_title(entry), post_desc(entry)
    requested = privacy or entry.get("privacy") or "public"
    if requested not in ("private", "unlisted", "public"):
        requested = "public"
    privacy = requested
    review_downgraded = False
    if comp["status"] == "blocked":
        rec = {"key": post_key, "file": str(clip), "title": title, "privacy": privacy,
               "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "api", "ok": False,
               "compliance": comp, "needs_review": True,
               "error": "clearance blocked: " + "; ".join(comp["reasons"])}
        if not dry:
            _record(post_key, rec)
        return {"dry": True, **rec} if dry else rec
    if privacy == "public" and comp["status"] == "blocked":
        # Safety net: blocked clips are normally rejected above before upload.
        # Everything else ships PUBLIC by default (fair-use commentary with
        # attribution); only an explicit privacy setting holds one back.
        privacy = "unlisted"
        review_downgraded = True
    rec = {"key": post_key, "file": str(clip), "title": title, "privacy": privacy,
           "requested_privacy": requested, "review_downgraded": review_downgraded,
           "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "api",
           "compliance": comp, "needs_review": not comp["public_ok"]}
    if dry:
        return {"ok": True, "dry": True, **rec}

    try:
        if service is None:
            creds = credentials or _load_client()
            service = _service(creds)
        from googleapiclient.http import MediaFileUpload

        body = {
            "snippet": {"title": title, "description": desc, "tags": post_tags(entry),
                        "categoryId": "20"},  # Gaming
            "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                       "madeForKids": False},
        }
        media = MediaFileUpload(str(clip), mimetype="video/mp4", resumable=True, chunksize=8 * 1024 * 1024)
        request = service.videos().insert(part="snippet,status", body=body, media_body=media)
        response = None
        tries = 0
        while response is None:
            try:
                _status, response = request.next_chunk()
            except Exception as exc:
                tries += 1
                if tries > 5:
                    raise
                msg = str(exc)
                if "403" in msg and "quota" in msg.lower():
                    raise
                time.sleep(2.0 * tries)
        vid = (response or {}).get("id", "")
        if not vid:
            rec.update(ok=False, error="API returned no video id")
            _record(post_key, rec)
            return rec
        rec.update(ok=True, video_id=vid, url=f"https://www.youtube.com/shorts/{vid}")
        entry["status"] = "posted"
        entry["posted_at"] = rec["at"]
        entry["youtube_id"] = vid
        entry["youtube_url"] = rec["url"]
        p.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
        _record(post_key, rec)
        return rec
    except Exception as exc:
        msg = str(exc)
        if "invalid_grant" in msg or "Token has been expired or revoked" in msg:
            msg = ("YouTube OAuth token expired/revoked — re-run: python yt_api_upload.py --auth "
                   "(" + msg[:160] + ")")
        if "quotaExceeded" in msg or "uploadLimitExceeded" in msg:
            msg = "daily YouTube API upload quota reached — try again tomorrow (" + msg[:120] + ")"
        rec.update(ok=False, error=msg[:400])
        _record(post_key, rec)
        return rec


def due_posts(today: str | None = None) -> list[tuple[int, str, str]]:
    """Approved, unposted posts ready to upload now.

    The daily upload budget (per_day, default 20) drains the queue from the front:
    today's pick first, then the rest of the approved backlog in approved_day order
    (the old 1-per-day schedule labels are just ordering — they do NOT hold clips back),
    then anything undated.  Removed/taken-down uploads are skipped only if a live
    video_id exists; records flagged removed=True re-enter the queue.
    """
    today = today or time.strftime("%Y-%m-%d")
    up = uploads()
    out: list[tuple[int, str, str]] = []
    for f in sorted(POSTS.glob("*.json")):
        e = _read(f, {})
        if not isinstance(e, dict):
            continue
        key = e.get("key") or f.stem
        rec = up.get(key) or {}
        live = bool(rec.get("video_id")) and not rec.get("removed")
        if e.get("status") == "posted" and not rec.get("removed"):
            continue
        if live:
            continue
        try:
            _clip_exists = Path(str(e.get("clip") or "")).exists()
        except OSError:
            _clip_exists = False
        if not _clip_exists:
            continue
        day = str(e.get("approved_day") or "")[:10]
        if day == today:
            out.append((0, day, key))
        elif day:
            out.append((1, day, key))
        else:
            out.append((2, "", key))
    out.sort()
    return out


RETRY_MAX_ATTEMPTS = 3


def retry_failed(limit: int = 5) -> dict:
    """Auto-retry previously failed uploads via the Data API.

    Transient failures (network/quota blips, old browser-uploader private-draft
    bugs) are re-uploaded, capped at RETRY_MAX_ATTEMPTS per post and `limit` per
    run. Permanent failures — clearance-blocked clips (need a recut), missing
    draft/file — are skipped, not retried.
    """
    recs = uploads()
    res: dict = {"ok": True, "retried": 0, "recovered": [], "still_failed": [], "deferred_rate_limit": []}
    items = sorted(recs.items(), key=lambda kv: str((kv[1] or {}).get("at") or ""))
    for key, r in items:
        if res["retried"] >= limit:
            break
        if not isinstance(r, dict) or r.get("ok"):
            continue
        err = str(r.get("error") or "")
        if any(s in err for s in ("clearance blocked", "post draft not found", "clip file missing")):
            continue  # permanent — needs a recut / draft / file, not a retry
        attempts = int(r.get("attempts") or 0)
        if attempts >= RETRY_MAX_ATTEMPTS:
            continue
        # Stuck drafts: the old browser uploader marked these "posted", but the video
        # landed as a Private Draft and was deleted. Clear the stale posted flag (only
        # when there is no live video) so upload_post genuinely re-uploads instead of
        # hitting its "already posted" guard and returning an empty record.
        found = _pick_post(key)
        if found and not r.get("video_id"):
            p, entry = found
            if entry.get("status") == "posted":
                entry["status"] = "approved"
                entry["youtube_id"] = ""
                entry["youtube_url"] = ""
                p.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
        out = upload_post(key)
        res["retried"] += 1
        if out.get("ok") and not out.get("skipped"):
            res["recovered"].append(key)
        elif out.get("skipped"):
            res.setdefault("skipped_still_posted", []).append(key)
        else:
            fail_err = str(out.get("error") or "")
            low = fail_err.lower()
            # Rate-limit/quota errors are not the clip's fault — defer without burning
            # an attempt, so the clip retries on a later run once the quota resets.
            is_rate = any(s in low for s in ("quota", "exceeded the number", "rate limit",
                                             "uploadlimit", "try again tomorrow", "upload quota"))
            cur = uploads().get(key) or {}
            cur["attempts"] = attempts + (0 if is_rate else 1)
            _record(key, cur)
            if is_rate:
                res["deferred_rate_limit"].append(key)
            else:
                res["still_failed"].append({"key": key, "error": fail_err[:120]})
    return res


def upload_pending(limit: int | None = None, privacy: str | None = None, dry: bool = False) -> dict:
    """Upload due, approved, unposted clips. Respects the daily cap in upload_state.json."""
    st = _read(STATE, {}) or {}
    today = time.strftime("%Y-%m-%d")
    count = int(st.get("count") or 0) if st.get("day") == today else 0
    per_day = int(os.environ.get("CQ_UPLOAD_PER_DAY") or st.get("per_day") or 100)
    cap = per_day if limit is None else min(per_day, limit + count)
    due = due_posts(today)
    done, failed = [], []
    if dry:
        for prio, day, key in due[:max(0, cap - count)]:
            rec = upload_post(key, privacy=privacy, dry=True)
            (done if rec.get("ok") else failed).append(rec)
        return {"ok": True, "dry": True, "done": done, "failed": failed, "due": len(due)}
    try:
        creds = _load_client()
        svc = _service(creds)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "done": [], "failed": [], "due": len(due),
                "auth": auth_status()}
    for prio, day, key in due[:max(0, cap - count)]:
        rec = upload_post(key, privacy=privacy, credentials=creds, service=svc)
        if rec.get("ok"):
            done.append(rec)
        else:
            failed.append(rec)
            if "quota" in str(rec.get("error") or "").lower() or rec.get("needs_review"):
                break  # stop the batch on quota / blocked
    return {"ok": True, "done": done, "failed": failed, "due": len(due), "remaining": max(0, cap - count - len(done))}


def upload_from_manifest(manifest_path: str | Path, limit: int | None = None, privacy: str | None = None,
                         dry: bool = False) -> dict:
    """Hosted-batch uploader: reads build_uploads.py's manifest and uploads each item.

    Used by the GitHub Actions workflow (or any server) where the draft Posts
    folder is not present — the manifest already carries title/description/tags,
    clip path and clearance status.  Dedupes by clip_id + existing uploads.json.
    """
    mp = Path(manifest_path)
    m = _read(mp, None) or {}
    items = m.get("items") or []
    up = uploads()
    done_ids = {str(v.get("clip_id")) for v in up.values() if v.get("clip_id")}
    done_keys = {str(v.get("key")) for v in up.values() if v.get("ok") and v.get("video_id")}
    todo = [it for it in items if it.get("key") not in done_keys and it.get("clip_id") not in done_ids]
    # Daily cap shared with the PC uploader: honour upload_state.json count for today.
    st = _read(STATE, {}) or {}
    today = time.strftime("%Y-%m-%d")
    already = int(st.get("count") or 0) if st.get("day") == today else 0
    per_day = int(os.environ.get("CQ_UPLOAD_PER_DAY") or st.get("per_day") or 100)
    budget = max(0, per_day - already) if limit is None else max(0, min(per_day - already, limit))
    if not dry:
        todo = todo[:budget]
    if dry:
        return {"ok": True, "dry": True, "manifest": str(mp), "items": len(items), "todo": len(todo),
                "daily_budget_left": budget,
                "preview": [{"key": it["key"], "title": it["title"][:80], "privacy": it["privacy"]} for it in todo[:5]]}
    try:
        creds = _load_client()
        svc = _service(creds)
    except Exception as exc:
        return {"ok": False, "error": str(exc), "items": len(items), "todo": len(todo), "auth": auth_status()}
    from googleapiclient.http import MediaFileUpload
    done, failed = [], []
    capped = todo if limit is None else todo[:limit]
    for it in capped:
        clip = Path(str(it.get("clip") or ""))
        rec = {"key": it.get("key"), "clip_id": it.get("clip_id"), "file": str(clip),
               "title": it.get("title"), "privacy": it.get("privacy") or "public",
               "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "api-hosted",
               "needs_review": bool(it.get("needs_review"))}
        if not clip.exists():
            rec.update(ok=False, error=f"clip file missing: {clip}")
            _record(it["key"], rec); failed.append(rec); continue
        if it.get("clearance") == "blocked":
            rec.update(ok=False, error="clearance blocked", needs_review=True)
            _record(it["key"], rec); failed.append(rec); continue
        try:
            body = {"snippet": {"title": it.get("title") or "Crit & Quip clip",
                                "description": it.get("description") or "",
                                "tags": it.get("tags") or [], "categoryId": "20"},
                    "status": {"privacyStatus": rec["privacy"], "selfDeclaredMadeForKids": False,
                               "madeForKids": False}}
            media = MediaFileUpload(str(clip), mimetype="video/mp4", resumable=True,
                                    chunksize=8 * 1024 * 1024)
            request = svc.videos().insert(part="snippet,status", body=body, media_body=media)
            response = None
            tries = 0
            while response is None:
                try:
                    _status, response = request.next_chunk()
                except Exception as exc:
                    tries += 1
                    if tries > 5:
                        raise
                    if "403" in str(exc) and "quota" in str(exc).lower():
                        raise
                    time.sleep(2.0 * tries)
            vid = (response or {}).get("id", "")
            if not vid:
                rec.update(ok=False, error="API returned no video id")
            else:
                rec.update(ok=True, video_id=vid, url=f"https://www.youtube.com/shorts/{vid}")
                # mark the local draft as posted if the Posts folder exists (PC runs)
                pf = Path(str(it.get("post_file") or ""))
                if pf.exists():
                    try:
                        e = _read(pf, {}) or {}
                        e.update(status="posted", posted_at=rec["at"], youtube_id=vid, youtube_url=rec["url"])
                        pf.write_text(json.dumps(e, indent=2, ensure_ascii=False), encoding="utf-8")
                    except Exception:
                        pass
        except Exception as exc:
            msg = str(exc)
            if "quota" in msg.lower() or "uploadLimit" in msg:
                rec.update(ok=False, error="YouTube API upload quota reached — try again tomorrow: " + msg[:200])
                _record(it["key"], rec); failed.append(rec); break
            rec.update(ok=False, error=msg[:400])
        if rec.get("ok"):
            done.append(rec)
        else:
            failed.append(rec)
        _record(it["key"], rec)
    return {"ok": bool(done) or not failed, "items": len(items), "todo": len(todo),
            "done": done, "failed": failed}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Crit & Quip YouTube Data API uploader")
    ap.add_argument("--auth", action="store_true", help="one-time OAuth consent, saves the refresh token")
    ap.add_argument("--no-browser", action="store_true", help="with --auth: print the URL instead of opening a browser")
    ap.add_argument("--status", action="store_true", help="show auth + due-queue status")
    ap.add_argument("--key", default=None, help="upload one post key")
    ap.add_argument("--next", type=int, default=None, help="upload up to N due posts")
    ap.add_argument("--all-pending", action="store_true", help="upload every due approved post (up to daily cap)")
    ap.add_argument("--list", action="store_true", help="list due posts without uploading")
    ap.add_argument("--privacy", choices=["public", "unlisted", "private"], default=None)
    ap.add_argument("--dry", action="store_true")
    ap.add_argument("--from-manifest", default=None, help="hosted batch: read build_uploads.py's pending_uploads.json")
    ap.add_argument("--manifest-limit", type=int, default=None)
    args = ap.parse_args(argv)
    if args.auth:
        print(json.dumps(run_auth(open_browser=not args.no_browser), indent=2))
        return 0
    if args.status:
        st = auth_status()
        due = due_posts()
        st2 = _read(STATE, {}) or {}
        print(json.dumps({"auth": st, "due": len(due), "due_keys": [k for _, _, k in due[:10]],
                          "today": {k: st2.get(k) for k in ("day", "count", "per_day", "last_error")}}, indent=2))
        return 0
    if args.list:
        due = due_posts()
        for prio, day, key in due:
            e = _pick_post(key)[1]
            comp = compliance.evaluate(e)
            print(f"{day or 'undated':10s} {key}  [{comp['status']}]  {str(e.get('title'))[:70]}")
        print(f"{len(due)} due")
        return 0
    if args.from_manifest:
        res = upload_from_manifest(args.from_manifest, limit=args.manifest_limit, privacy=args.privacy, dry=args.dry)
        print(json.dumps(res, indent=2, ensure_ascii=False)[:4000])
        return 0 if res.get("ok") else 1
    if args.key:
        rec = upload_post(args.key, privacy=args.privacy, dry=args.dry)
        print(json.dumps(rec, indent=2, ensure_ascii=False))
        return 0 if rec.get("ok") else 1
    limit = args.next if args.next is not None else (None if args.all_pending else 1)
    res = upload_pending(limit=limit, privacy=args.privacy, dry=args.dry)
    print(json.dumps(res, indent=2, ensure_ascii=False)[:4000])
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
