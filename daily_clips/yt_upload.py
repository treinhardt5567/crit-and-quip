#!/usr/bin/env python3
"""Upload approved clips to YouTube Shorts through the user's signed-in Edge.

Uses the local `browse` CLI (the browser relay the agent already runs against the
user's Edge, which is signed in to the Crit & Quip YouTube Studio channel). No
OAuth client is needed: YouTube Studio's web uploader is driven through the real
browser session — create dialog, file input (via a temp copy inside the relay's
file roots), title/description, Next ×3, visibility, Publish — then the post
draft in appdata/Posts is marked `posted` and appdata/uploads.json records the
video id/url.

Headless by default: the agent's `browse tabs new` opens a background tab; this
script closes the tab when done (unless --keep-tab).

Usage:
  python yt_upload.py --check            # is browse + the signed-in studio reachable?
  python yt_upload.py --dry-run          # what would upload
  python yt_upload.py                    # upload the next unposted approved clip (today first)
  python yt_upload.py --limit 3          # up to N clips
  python yt_upload.py --key KEY          # a specific appdata/Posts/<KEY>.json
  python yt_upload.py --privacy unlisted # private|unlisted|public (default public for Shorts)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import compliance  # noqa: E402

APP = HERE / "appdata"
POSTS = APP / "Posts"
UPLOADS = APP / "uploads.json"
STATE = APP / "upload_state.json"
BROWSE = shutil.which("browse") or str(Path.home() / ".local" / "bin" / "browse.exe")
CHANNEL_URL = "https://studio.youtube.com/channel/UCbhNeEEdYvLiIBMaVSmvOZg"
TAB_ID = "yt-upload"
TEMP_DIR = Path(os.environ.get("TEMP") or os.environ.get("TMP") or "/tmp")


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


def _browse(*args: str, timeout: int = 90) -> tuple[int, str]:
    """Run the browse CLI with a hard timeout.

    Uses temp files instead of pipes: subprocess.run(capture_output=...) waits for
    EOF on the pipes after a timeout kill, and the browse CLI's descendants can
    keep those handles open — that hung the daemon for 20+ minutes. On timeout we
    kill the whole process tree (taskkill /T) and move on.
    """
    import tempfile
    try:
        with tempfile.TemporaryFile() as outf, tempfile.TemporaryFile() as errf:
            p = subprocess.Popen([BROWSE, *args], stdout=outf, stderr=errf, stdin=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                try:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(p.pid)], capture_output=True,
                                   timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                except Exception:
                    try:
                        p.kill()
                    except Exception:
                        pass
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
                return 124, "browse timed out: " + " ".join(args[:2])
            outf.seek(0)
            errf.seek(0)
            out = outf.read().decode("utf-8", "replace") + errf.read().decode("utf-8", "replace")
            return p.returncode, out
    except FileNotFoundError:
        return 127, "browse CLI not found (looked for %s)" % BROWSE


def auth_status() -> dict:
    rc, out = _browse("status", "--json", timeout=20) if BROWSE else (127, "no browse")
    ok = rc == 0 and '"connected": true' in out
    signed = False
    if ok:
        # open (or reuse) the studio tab, force it onto the channel page (reusing an
        # existing tab does not navigate it, so it could be sitting on a video edit page
        # where the channel name isn't shown) and check the channel is really there
        rc2, out2 = _browse("tabs", "new", "--id", TAB_ID, "--url", CHANNEL_URL, "--keepOpen", timeout=60)
        if rc2 == 0:
            _browse("navigate", CHANNEL_URL, "--tab", TAB_ID, timeout=60)
            time.sleep(3.0)
            rc3, out3 = _browse("eval", TAB_ID, "--expression",
                                "(() => { const t = document.body.innerText || '';"
                                " return (/Crit & Quip/.test(t) || (/Channel content|Studio/.test(t) && location.href.includes('studio.youtube.com/channel/'))) ? 'cq-ok' : t.slice(0,80); })()",
                                timeout=30)
            signed = "cq-ok" in out3
    hint = ("browse relay connected; Edge signed in to Crit & Quip Studio" if signed else
            ("browse relay connected, but the Studio page didn't show the Crit & Quip channel — sign in to YouTube Studio in Edge" if ok else
             "browse relay not connected (the browser extension relay must be running)"))
    return {"configured": bool(signed), "browse": bool(ok), "signed_in": bool(signed), "hint": hint}


def _post_title(entry: dict) -> str:
    t = str((entry.get("variants") or {}).get("youtube", {}).get("title") or entry.get("title") or "Crit & Quip clip").strip()
    # YouTube rejects <> in titles; keep #Shorts
    t = t.replace("<", "").replace(">", "").strip()
    if "#shorts" not in t.lower():
        t = (t[:90] + " #Shorts").strip()
    return t[:100]


def _post_desc(entry: dict) -> str:
    desc = str((entry.get("variants") or {}).get("youtube", {}).get("caption") or entry.get("title") or "")
    # YouTube Studio refuses descriptions with < or > ("Angled brackets aren't allowed"):
    # a form error keeps the dialog stuck on "Saving..." and leaves the upload as a
    # private Draft. Spoken lines like ">> close the trunk" hit this, so strip them.
    desc = desc.replace("<", "").replace(">", "")
    return desc[:4900]


def _js_set(locator_sel: str, text: str, tab: str) -> tuple[int, str]:
    expr = ("(el) => { el.focus(); const s = window.getSelection(); const r = document.createRange();"
            " r.selectNodeContents(el); s.removeAllRanges(); s.addRange(r);"
            " document.execCommand('insertText', false, " + json.dumps(text) + ");"
            " el.dispatchEvent(new Event('input', {bubbles:true})); el.blur(); return el.innerText.length; }")
    return _browse("eval", tab, "--selector", locator_sel, "--expression", expr, timeout=30)


def _cleanup_orphan_drafts(before_ids: set[str] | None = None) -> int:
    """Delete draft rows left behind by THIS failed upload attempt only.

    Safety: any row that already existed before the attempt (ids in before_ids) is never
    touched, and only rows whose status is Draft / Checking / Processing are considered.
    Only rows in Studio titled "cq-<Title>" (the uploader's staging name) that were not in
    the list before we started may be removed.  Best effort; never raises.
    """
    removed = 0
    before_ids = before_ids or set()
    try:
        rc, _ = _browse("tabs", "new", "--id", "yt-sweep", "--url", STUDIO_VIDEOS_URL, "--keepOpen", timeout=60)
        if rc != 0:
            return 0
        time.sleep(3.5)
        rc, res = _browse("eval", "yt-sweep", "--expression",
                          "(async () => { const rs=[...document.querySelectorAll('ytcp-video-row')];"
                          " const bad=rs.filter(r=>{const a=r.querySelector('a[href*=\"/video/\"]');"
                          "  const id=a? (a.getAttribute('href')||'').split('/video/')[1].split('/')[0] : '';"
                          "  const t=r.innerText||'';"
                          "  return /^cq-/i.test((r.querySelector('#video-title')?.innerText)||t.split('\\n')[1]||'')"
                          "   && /draft|checking|processing/i.test(t) && id && !" + json.dumps(sorted(before_ids)) + ".includes(id); });"
                          " if (!bad.length) return 'none';"
                          " for (const r of bad) { const cb=r.querySelector('[role=checkbox]'); if (cb && cb.getAttribute('aria-checked')!=='true') cb.click(); }"
                          " return 'selected:' + bad.length; })()", timeout=30)
        if "selected" in (res or ""):
            n = int(res.split(":")[1].strip('"\n '))
            removed += n
            _browse("eval", "yt-sweep", "--expression",
                    "(() => { const el=[...document.querySelectorAll('ytcp-dropdown-trigger')].find(b=>/more actions/i.test(b.innerText||'')); if (el) el.click(); return !!el; })()", timeout=20)
            time.sleep(1.2)
            _browse("eval", "yt-sweep", "--expression",
                    "(() => { const it=[...document.querySelectorAll('tp-yt-paper-item, [role=menuitem]')].find(x=>/Delete forever/i.test(x.innerText||'')); if (it) it.click(); return !!it; })()", timeout=20)
            time.sleep(1.2)
            _browse("eval", "yt-sweep", "--expression",
                    "(() => { const d=[...document.querySelectorAll('ytcp-confirmation-dialog, tp-yt-paper-dialog, ytcp-dialog')].find(x=>x.getBoundingClientRect().width>0 && /Delete forever/i.test(x.innerText||''));"
                    " if (!d) return 'nodialog';"
                    " const cb=d.querySelector('[role=checkbox], tp-yt-paper-checkbox'); if (cb && cb.getAttribute('aria-checked')!=='true') cb.click();"
                    " const b=[...d.querySelectorAll('ytcp-button, button')].find(x=>(x.innerText||'').trim()==='Delete forever' && x.getAttribute('aria-disabled')!=='true');"
                    " if (b) { b.click(); return 'clicked'; } return 'disabled'; })()", timeout=20)
            time.sleep(2.0)
        _browse("tabs", "close", "--tab", "yt-sweep", timeout=20)
    except Exception:
        pass
    return removed


def upload_post(post_key: str, privacy: str | None = None, dry: bool = False, keep_tab: bool = False) -> dict:
    p = POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', post_key)}.json"
    entry = _read(p, None)
    if not isinstance(entry, dict):
        return {"ok": False, "error": f"post draft not found: {post_key}"}
    clip = Path(str(entry.get("clip") or ""))
    if not clip.exists():
        return {"ok": False, "error": f"clip file missing: {clip}"}
    _existing = uploads().get(post_key) or {}
    if _existing.get("removed") and not _existing.get("reupload"):
        # The video was deleted on the channel: a removed video stays removed, never re-uploaded.
        return {"ok": True, "skipped": True, "reason": "removed from channel (not re-uploaded)", "removed": True}
    if _existing.get("video_id") and not _existing.get("removed"):
        if not dry:
            return {"ok": True, "skipped": True, "reason": "already uploaded", "video_id": _existing.get("video_id"),
                    "url": _existing.get("url")}
        return {"ok": True, "dry": True, "skipped": True, "reason": "already uploaded", "post": entry}
    if entry.get("status") == "posted" and not dry:
        return {"ok": True, "skipped": True, "reason": "already posted", "post": entry}
    # Note: AI dubs are disabled by user request. Clips go out with their original
    # audio; the clearance gate below still requires a credit/link and short excerpt.
    # DMCA / copyright clearance gate (see compliance.py).
    comp = compliance.evaluate({**entry, "file": str(clip)})
    title, desc = _post_title(entry), _post_desc(entry)
    privacy = privacy or entry.get("privacy") or "public"
    if privacy not in ("private", "unlisted", "public"):
        privacy = "public"
    review_downgraded = False
    requested = privacy
    if comp["status"] == "blocked":
        rec = {"key": post_key, "file": str(clip), "title": title, "privacy": privacy,
               "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "browser", "ok": False,
               "compliance": comp, "needs_review": True,
               "error": "clearance blocked: " + "; ".join(comp["reasons"])}
        if not dry:
            _write_for_key(post_key, rec)
        return {"dry": True, **rec} if dry else rec
    if privacy == "public" and not comp["public_ok"]:
        # Fair-use commentary posture only: never auto-publish public; upload Unlisted for review.
        privacy = "unlisted"
        review_downgraded = True
    rec = {"key": post_key, "file": str(clip), "title": title, "privacy": privacy,
           "requested_privacy": requested, "review_downgraded": review_downgraded,
           "at": time.strftime("%Y-%m-%d %H:%M:%S"), "via": "browser",
           "compliance": comp, "needs_review": not comp["public_ok"]}
    if dry:
        return {"ok": True, "dry": True, **rec}

    # 1) copy the clip into the relay's file root (temp) so the browser can read it
    # Friendly file name (it shows up in YouTube Studio's upload queue as "cq upload ..." otherwise)
    _safe = re.sub(r"[^A-Za-z0-9]+", "-", str(title or post_key)).strip("-")[:60] or "clip"
    tmp_clip = TEMP_DIR / f"cq-{_safe}.mp4"
    try:
        shutil.copyfile(clip, tmp_clip)
    except OSError as exc:
        return {**rec, "ok": False, "error": f"could not stage clip for upload: {exc}"}

    before_ids: set[str] = set()

    def fail(msg: str, after: list[str] | None = None) -> dict:
        rec.update(ok=False, error=msg)
        _write_for_key(post_key, rec)
        try:
            _cleanup_orphan_drafts(before_ids)
        except Exception:
            pass
        return rec

    # 2) open the Studio tab (reuse if open) and the Create → Upload videos dialog.
    # First make sure the tab is on the channel page with no leftover upload dialog
    # (a previous failed/abandoned upload can leave the dialog open, which blocks
    # the Create button and breaks the flow).
    rc, out = _browse("tabs", "new", "--id", TAB_ID, "--url", CHANNEL_URL, "--keepOpen", timeout=90)
    if rc == 0:
        _browse("navigate", CHANNEL_URL, "--tab", TAB_ID, timeout=60)
        time.sleep(2.0)
        for _ in range(2):
            _browse("eval", TAB_ID, "--expression",
                    "(() => { const d=document.querySelector('ytcp-uploads-dialog');"
                    " if (!d) return 'none'; const c=d.querySelector('#close-button, ytcp-icon-button[aria-label=\"Close\"], button[aria-label=\"Close\"], button[aria-label=\"Save and close\"]');"
                    " if (c) { c.click(); return 'closed'; } return 'still-open'; })()", timeout=20)
            time.sleep(1.0)
            rc2, st = _browse("eval", TAB_ID, "--expression",
                              "(() => document.querySelector('ytcp-uploads-dialog') ? 'open' : 'none')()", timeout=20)
            if "none" in (st or ""):
                break
            # hard reset: close the tab and open a fresh one
            _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
            rc, out = _browse("tabs", "new", "--id", TAB_ID, "--url", CHANNEL_URL, "--keepOpen", timeout=90)
            time.sleep(2.0)
    if rc != 0:
        return fail("could not open YouTube Studio tab: " + out[-200:])
    # Snapshot the channel's existing video ids so the post-failure cleanup can never
    # touch a pre-existing video — it only removes rows newly created by this attempt.
    try:
        rc, ids_out = _browse("eval", TAB_ID, "--expression",
                              "(() => JSON.stringify([...document.querySelectorAll('ytcp-video-row a[href*=\"/video/\"]')].map(a=>a.getAttribute('href').split('/video/')[1].split('/')[0]).filter(Boolean)))()", timeout=30)
        if rc == 0 and ids_out:
            before_ids.update(json.loads(ids_out.strip().strip('"')))
    except Exception:
        pass
    _browse("eval", TAB_ID, "--expression",
            "(() => { const b=[...document.querySelectorAll('button')].find(x=>/^Create$/.test(x.innerText.trim())); if (b) b.click(); return !!b; })()", timeout=30)
    time.sleep(1.2)
    _browse("eval", TAB_ID, "--expression",
            "(() => { const i=[...document.querySelectorAll('[role=menuitem]')].find(x=>/Upload videos/i.test(x.innerText)); if (i) i.click(); return !!i; })()", timeout=30)
    time.sleep(1.5)
    # 3) hand the file to the dialog's file input
    rc, out = _browse("upload", TAB_ID, "--selector", "input[type=file]", "--files", str(tmp_clip), timeout=180)
    if rc != 0 and "found" not in out.lower() and "matches" not in out.lower():
        # the dialog may already hold an input from a previous run; try the dialog directly
        rc, out = _browse("upload", TAB_ID, "--selector", "ytcp-uploads-dialog", "--files", str(tmp_clip), timeout=180)
    time.sleep(3.0)
    # 4) title + description (YouTube rejects < > in titles)
    _js_set("#title-textarea #textbox", title, TAB_ID)
    time.sleep(0.4)
    _js_set("#description-textarea #textbox", desc, TAB_ID)
    time.sleep(0.6)
    # 4b) wait for YouTube's "Saving..." indicator to clear (a long description can keep
    # the dialog saving; clicking Next too early leaves the publish button stuck disabled)
    for _ in range(30):
        rc, sv = _browse("eval", TAB_ID, "--expression",
                         "(() => { const d=document.querySelector('ytcp-uploads-dialog'); return d && /Saving[.][.][.]/i.test(d.innerText) ? 'saving' : 'ok'; })()", timeout=20)
        if "saving" not in (sv or "").lower():
            break
        time.sleep(1.0)
    # 5) Next x3 (Details -> Video elements -> Checks -> Visibility) - wait for each step
    for step_i in range(3):
        clicked_next = False
        for _ in range(20):
            rc, out = _browse("eval", TAB_ID, "--expression",
                              "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'none';"
                              " const t=d.innerText; if (/Saving[.][.][.]/i.test(t)) return 'saving';"
                              " const b=d.querySelector('button[aria-label=\"Next\"]');"
                              " if (b && b.getAttribute('aria-disabled') !== 'true' && b.offsetParent !== null) { b.click(); return 'clicked'; }"
                              " return b ? 'disabled' : 'none'; })()", timeout=30)
            if "clicked" in (out or ""):
                clicked_next = True
                break
            time.sleep(1.0)
        time.sleep(1.2)
        if not clicked_next:
            # A form error (e.g. "Angled brackets aren't allowed" in the description) keeps
            # Next disabled and the dialog stuck on "Saving...": fail fast with the reason so
            # the retry uses the sanitised text instead of burning 10 minutes and leaving a Draft.
            rc, err = _browse("eval", TAB_ID, "--expression",
                              "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return '';"
                              " const m=d.innerText.match(/[^\\n]*(?:aren't allowed|not allowed|isn't allowed|are not allowed|invalid|too long)[^\\n]*/i);"
                              " return m ? m[0].trim().slice(0,120) : ''; })()", timeout=20)
            msg = (err or "").strip().strip('"')
            if msg:
                try:
                    _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
                except Exception:
                    pass
                return fail("form error in the upload dialog: " + msg)
            break
    # 6) visibility — wait for the Visibility step's radio (Private/Unlisted/Public) to
    # render, click it, and confirm it actually became checked. If the click doesn't stick,
    # Studio saves the upload as Private -> the video becomes a Draft instead of Unlisted.
    want = privacy.capitalize()  # Private | Unlisted | Public
    radio_ok = False
    for _ in range(24):
        rc, out = _browse("eval", TAB_ID, "--expression",
                          "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'addlg';"
                          " const rs=[...d.querySelectorAll('[role=radio]')].filter(x=>x.offsetParent!==null);"
                          " const names=rs.map(x=>x.innerText.trim());"
                          " const r=rs.find(x=>x.innerText.trim()===" + json.dumps(want) + ");"
                          " if (!r) return 'wait:' + names.join('|').slice(0,60);"
                          " if (r.getAttribute('aria-checked')!=='true') {"
                          # a plain el.click() updates the DOM radio but not Studio's form model,
                          # so Save silently stores the upload as Private (a Draft). Real mouse
                          # events make the Visibility/Save publish with the chosen visibility.
                          "   r.scrollIntoView({block:'center'}); const rc=r.getBoundingClientRect();"
                          "   const cx=rc.left+rc.width/2, cy=rc.top+rc.height/2;"
                          "   for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) r.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:cx,clientY:cy}));"
                          " }"
                          " return r.getAttribute('aria-checked')==='true' ? 'ok' : 'clicked'; })()", timeout=30)
        txt = (out or "").strip()
        if "ok" in txt and "wait" not in txt and "addlg" not in txt:
            radio_ok = True
            break
        if "addlg" in txt:
            break
        time.sleep(1.0)
    if not radio_ok:
        try:
            _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        except Exception:
            pass
        try:
            tmp_clip.unlink()
        except OSError:
            pass
        return fail("visibility radio '" + want + "' could not be selected")
    time.sleep(0.8)
    # 7) publish (label depends on visibility: Publish / Save / Done).
    # If the button is still disabled the dialog is running "Initial check"/"Saving";
    # retry for up to ~10 minutes. Also detect if the dialog closed on its own (saved).
    clicked = ""
    saving_streak = 0
    for attempt in range(40):
        rc, out = _browse("eval", TAB_ID, "--expression",
                          "(() => { const d=document.querySelector('ytcp-uploads-dialog');"
                          " if (!d) return 'none';"
                          " const bs=[...d.querySelectorAll('button')];"
                          " const b=bs.find(x=>/^(Publish|Save|Done)$/.test(x.innerText.trim()) && x.getAttribute('aria-disabled')!=='true' && x.offsetParent !== null);"
                          " if (b) { b.click(); return 'clicked:' + b.innerText.trim(); }"
                          " const t=d.innerText; if (/Saving[.][.][.]/i.test(t)) return 'saving';"
                          " return /check/i.test(t) ? 'checking' : 'disabled'; })()", timeout=30)
        if "clicked" in (out or ""):
            clicked = out.strip()
            break
        if "none" in (out or ""):
            clicked = "dialog-closed"
            break
        if "saving" in (out or "").lower():
            saving_streak += 1
            if saving_streak == 6 or saving_streak == 12:
                # nudge YouTube's editor: focus + input event + blur re-triggers the save
                _browse("eval", TAB_ID, "--expression",
                        "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'none';"
                        " const box=d.querySelector('#description-textarea #textbox') || d.querySelector('#title-textarea #textbox');"
                        " if (!box) return 'none'; box.focus(); box.dispatchEvent(new InputEvent('input', {bubbles:true}));"
                        " const nx=d.querySelector('button[aria-label=\"Next\"]'); if (nx) { nx.focus(); } box.blur(); return 'nudged'; })()", timeout=20)
        else:
            saving_streak = 0
        time.sleep(4.0 if attempt < 20 else 8.0)
    if not clicked:
        # close the stuck dialog so the next attempt starts from a clean page
        try:
            _browse("eval", TAB_ID, "--expression",
                    "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'none';"
                    " const c=d.querySelector('#close-button, ytcp-icon-button[aria-label=\"Close\"], button[aria-label=\"Close\"]');"
                    " if (c) { c.click(); return 'closed'; } return 'none'; })()", timeout=20)
            time.sleep(1.0)
        except Exception:
            pass
        try:
            _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        except Exception:
            pass
        try:
            tmp_clip.unlink()
        except OSError:
            pass
        return fail("publish button stayed disabled (initial check not finished)")
    time.sleep(4.0)
    # If Studio saved the upload as Private although Unlisted was selected (radio didn't
    # stick), the video lands as a Draft. Surface it instead of reporting success.
    if privacy == "unlisted":
        # Poll for the dialog state: it may still be on "Saving..." when we get here.
        # "Saved as private" means the clip landed as a Private Draft; extract its video
        # link (shorts/<id>) if the dialog already shows it.
        saved_private = False
        draft_vid = ""
        for _ in range(12):
            rc, sv = _browse("eval", TAB_ID, "--expression",
                             "(() => { const d=document.querySelector('ytcp-uploads-dialog'); const t=d ? d.innerText : '';"
                             " const m=t.match(/shorts\\/([A-Za-z0-9_-]{11})/) || t.match(/youtu\\.be\\/([A-Za-z0-9_-]{11})/) || (location.href.match(/shorts\\/([A-Za-z0-9_-]{11})/));"
                             " const id = m ? (m[1] || '') : '';"
                             " const st = /Saved as private/i.test(t) ? 'saved-private' : /Video published/i.test(t) ? 'published' : 'wait';"
                             " return st + ':' + id; })()", timeout=20)
            svt = (sv or "").strip().strip('"')
            if svt.startswith("saved-private"):
                saved_private = True
                if svt.split(":", 1)[1]:
                    draft_vid = svt.split(":", 1)[1]
                break
            if svt.startswith("published"):
                if svt.split(":", 1)[1]:
                    draft_vid = svt.split(":", 1)[1]
                break
            time.sleep(2.0)
        if saved_private:
            # The upload dialog stored the clip as a Private Draft. Repair it on its
            # edit page (Edit draft -> Visibility -> Unlisted -> Save), the same flow
            # that works for drafts.
            if not draft_vid:
                draft_vid = _find_draft_video_id(title)
            rlog: list = []
            if draft_vid and fix_draft_visibility(draft_vid, "Unlisted", rlog):
                url = f"https://www.youtube.com/shorts/{draft_vid}"
                vid = draft_vid
            else:
                # leave no junk behind: remove the Draft row this failed attempt created
                try:
                    if draft_vid:
                        delete_draft_rows([title[:38]])
                except Exception:
                    pass
                rec.update(ok=False, video_id="", url="",
                           error="saved as Private (Draft) although Unlisted was selected — and the Edit-draft repair failed")
                rec["draft_state"] = True
                if draft_vid:
                    rec["draft_video_id"] = draft_vid
                rec["repair_log"] = rlog[-12:]
                _write_for_key(post_key, rec)
                return rec
        else:
            vid = ""
            url = ""
    else:
        vid = ""
        url = ""
    # A publish confirmation modal may appear ("Save this video?" / "Publish").
    # (Some visibility options open one; never leave the dialog half-finished.)
    link_out = ""
    if not vid:
        for _ in range(3):
            rc, conf = _browse("eval", TAB_ID, "--expression",
                               "(() => { const ms=[...document.querySelectorAll('ytcp-confirmation-dialog, tp-yt-paper-dialog, [role=dialog]')];"
                               " for (const m of ms) { const b=[...m.querySelectorAll('button')].find(x=>/^(Publish|Save|Done|OK|Confirm)$/i.test(x.innerText.trim()) && x.getAttribute('aria-disabled')!=='true');"
                               " if (b && b.offsetParent !== null) { b.click(); return 'confirmed:' + b.innerText.trim(); } } return 'none'; })()", timeout=20)
            if "confirmed" not in (conf or ""):
                break
            time.sleep(1.5)
        time.sleep(3.5)
        # 8) read the video link from the dialog (or the videos list)
        rc, link_out = _browse("eval", TAB_ID, "--expression",
                               "(() => { const m=document.body.innerText.match(/https:\\/\\/youtube\\.com\\/shorts\\/[A-Za-z0-9_-]{11}/);"
                               " return m ? m[0] : ''; })()", timeout=30)
        m = re.search(r"https://youtube\.com/shorts/[A-Za-z0-9_-]{11}", link_out or "")
        url = m.group(0) if m else ""
        vid = url.rsplit("/", 1)[-1] if url else ""
    if not vid:
        # dialog closed quickly: look the title up on the Shorts list
        _browse("navigate", CHANNEL_URL + "/videos/short", "--tab", TAB_ID, timeout=60)
        time.sleep(3.0)
        rc, list_out = _browse("eval", TAB_ID, "--expression",
                               "(() => { const r=[...document.querySelectorAll('ytcp-video-row')].find(x=>x.innerText.includes("
                               + json.dumps(title[:40]) + ")); const a=r ? r.querySelector('a[href*="/video/"]') : null; return a ? a.getAttribute('href') : ''; })()", timeout=30)
        mm = re.search(r"/video/([A-Za-z0-9_-]{11})", list_out or "")
        if mm:
            vid = mm.group(1)
            url = f"https://www.youtube.com/shorts/{vid}"
    if not keep_tab:
        _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
    try:
        tmp_clip.unlink()
    except OSError:
        pass
    rec.update(ok=bool(vid), video_id=vid, url=url or (f"https://www.youtube.com/shorts/{vid}" if vid else ""))
    if not vid:
        rec["error"] = "published, but the video id could not be read back from Studio: " + (out or "")[-120:]
        _write_for_key(post_key, rec)
        return rec
    _write_for_key(post_key, rec)
    entry["status"] = "posted"
    entry["posted_at"] = rec["at"]
    entry["youtube_id"] = vid
    entry["youtube_url"] = rec["url"]
    p.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
    return rec


def _write_for_key(key: str, rec: dict) -> None:
    data = uploads()
    data[key] = rec
    _write(UPLOADS, data)
    st = _read(STATE, {}) or {}
    st.update(last_try=rec.get("at"), last_key=key,
              last_result={"ok": rec.get("ok"), "video_id": rec.get("video_id"), "url": rec.get("url"), "error": rec.get("error")})
    if rec.get("video_id"):
        st["last_day"] = time.strftime("%Y-%m-%d")
    _write(STATE, st)


STUDIO_VIDEOS_URL = "https://studio.youtube.com/channel/UCbhNeEEdYvLiIBMaVSmvOZg/videos/short"


_M = "\u200b"  # zero-width marker used to find a title inside the content list


def _click_el(tab: str, js_find: str, timeout: int = 20) -> str:
    """Run a JS finder that returns an element (or null) and click it with real events."""
    expr = ("(() => { const el = (" + js_find + ")();"
            " if (!el) return 'none'; el.scrollIntoView({block:'center'});"
            " const r = el.getBoundingClientRect();"
            " for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) {"
            "   el.dispatchEvent(new MouseEvent(t, {bubbles:true, cancelable:true, view:window, clientX:r.left+r.width/2, clientY:r.top+r.height/2}));"
            " }"
            " return 'clicked'; })()")
    rc, out = _browse("eval", tab, "--expression", expr, timeout=timeout)
    return "clicked" if "clicked" in (out or "") else "none"


def _list_row_by_title(tab: str, title_js: str) -> str:
    """JS finder: first ytcp-video-row whose text includes `title_js` (a JS string expr)."""
    return ("() => [...document.querySelectorAll('ytcp-video-row')].find(r => r.innerText.includes(" + title_js + "))")





def _find_draft_video_id(title: str) -> str:
    """Open the Studio Shorts list, click the Draft row with this title, read udvid."""
    try:
        rc, out = _browse("tabs", "new", "--id", TAB_ID, "--url", STUDIO_VIDEOS_URL, "--keepOpen", timeout=90)
        _browse("navigate", STUDIO_VIDEOS_URL, "--tab", TAB_ID, timeout=60)
        for _ in range(16):
            time.sleep(1.5)
            rc, n = _browse("eval", TAB_ID, "--expression",
                            "(() => document.querySelectorAll('ytcp-video-row').length)()", timeout=20)
            try:
                if int(str(n).strip().strip('"')) > 0:
                    break
            except Exception:
                pass
        needle = title[:36]
        rc, c = _browse("eval", TAB_ID, "--expression",
                        "(() => { const r=[...document.querySelectorAll('ytcp-video-row')].find(x=>x.innerText.includes("
                        + json.dumps(needle) + ") && /\\bDraft\\b/.test(x.innerText));"
                        " if (!r) return 'none'; const t=r.querySelector('#video-title') || r; t.click(); return 'clicked'; })()", timeout=20)
        if "clicked" not in (c or ""):
            return ""
        time.sleep(3.0)
        rc, u = _browse("eval", TAB_ID, "--expression",
                        "(() => (location.href.match(/udvid=([A-Za-z0-9_-]{11})/) || [])[1] || '')()", timeout=20)
        return (u or "").strip().strip('"')
    except Exception:
        return ""

def fix_draft_visibility(video_id: str, want: str = "Unlisted", log: list | None = None) -> bool:
    """Repair a Draft-state upload: open its edit page, Edit draft -> Visibility ->
    <want> -> Save, then verify the video is no longer a Draft and has the visibility.

    Works on video/<id>/edit where the "Edit draft" dialog reliably takes the radio
    (unlike the upload dialog, whose Save can store Private).
    """
    def _lg(msg: str) -> None:
        if log is not None:
            log.append(msg)
    if not video_id:
        _lg("no video id")
        return False
    rc, out = _browse("tabs", "new", "--id", TAB_ID, "--url", "https://studio.youtube.com/video/" + video_id + "/edit", "--keepOpen", timeout=90)
    if rc != 0:
        _lg("tabs new rc=" + str(rc))
        return False
    _browse("navigate", "https://studio.youtube.com/video/" + video_id + "/edit", "--tab", TAB_ID, timeout=60)
    for _ in range(16):
        time.sleep(1.5)
        rc, t = _browse("eval", TAB_ID, "--expression",
                        "(() => { const b=document.body.innerText||''; return /draft state/i.test(b) ? 'draft' : (/Video details|Channel content/.test(b) ? 'ok' : 'wait'); })()", timeout=20)
        tt = (t or "").strip().strip('"')
        if tt == "draft":
            _lg("draft page seen")
            break
        if tt == "ok":
            # already not a draft: verify visibility
            rc, v = _browse("eval", TAB_ID, "--expression",
                            "(() => { const b=document.body.innerText||''; const m=b.match(/\\b(Public|Private|Unlisted)\\b/g)||[]; return m.join(','); })()", timeout=20)
            if want in (v or ""):
                _lg("already " + want)
                _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
                return True
            _lg("not draft but vis=" + str(v)[:60])
            break
    rc, ed = _browse("eval", TAB_ID, "--expression",
                     "(() => { const b=[...document.querySelectorAll('button, ytcp-button')].find(x=>/^Edit draft$/i.test((x.innerText||'').trim()) && x.offsetParent!==null);"
                     " if (!b) return 'no-button'; const r=b.getBoundingClientRect();"
                     " for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) b.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:r.left+r.width/2,clientY:r.top+r.height/2}));"
                     " return 'opened'; })()", timeout=20)
    if "opened" not in (ed or ""):
        _lg("edit draft button: " + str(ed)[:60])
        _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        return False
    time.sleep(4.0)
    cur = ""
    for _step in range(5):
        rc, c = _browse("eval", TAB_ID, "--expression",
                        "(() => { const d=document.querySelector('ytcp-uploads-dialog'); return d ? JSON.stringify([...d.querySelectorAll('[aria-current=true], [aria-selected=true]')].map(x=>(x.innerText||'').trim().slice(0,25))) : 'nodlg'; })()", timeout=20)
        cur = c or ""
        if "Visibility" in cur:
            break
        _browse("eval", TAB_ID, "--expression",
                "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'nodlg'; const b=d.querySelector('button[aria-label=\"Next\"]'); if (b && b.getAttribute('aria-disabled')!=='true' && b.offsetParent!==null) { b.click(); return 'next'; } return 'no-next'; })()", timeout=20)
        time.sleep(2.5)
    if "Visibility" not in cur:
        _lg("never reached Visibility step: " + str(cur)[:100])
        _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        return False
    time.sleep(2.0)   # let the Visibility step settle before touching its radios
    picked = False
    for _ in range(12):
        rc, r = _browse("eval", TAB_ID, "--expression",
                        "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'nodlg';"
                        " const r=[...d.querySelectorAll('[role=radio]')].find(x=>x.offsetParent!==null && x.innerText.trim()===" + json.dumps(want) + ");"
                        " if (!r) return 'wait'; if (r.getAttribute('aria-checked')!=='true') { r.scrollIntoView({block:'center'}); const rc=r.getBoundingClientRect();"
                        "   for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) r.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:rc.left+rc.width/2,clientY:rc.top+rc.height/2})); }"
                        " return r.getAttribute('aria-checked')==='true' ? 'ok' : 'wait'; })()", timeout=20)
        if "ok" in (r or ""):
            picked = True
            break
        time.sleep(1.0)
    if not picked:
        _lg("could not pick radio " + want)
        _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        return False
    time.sleep(1.5)
    ok = False
    stt = ""
    for _attempt in range(3):
        # Save must be clicked with real mouse-event semantics (a bare .click() on the
        # edit-draft dialog leaves Studio's form model on Private → stays a Draft, the
        # same failure the upload dialog has).
        rc, svb = _browse("eval", TAB_ID, "--expression",
                "(() => { const d=document.querySelector('ytcp-uploads-dialog'); if (!d) return 'nodlg';"
                " const b=[...d.querySelectorAll('button')].find(x=>(x.innerText||'').trim()==='Save' && x.getAttribute('aria-disabled')!=='true' && x.offsetParent!==null);"
                " if (!b) return 'no-save'; b.scrollIntoView({block:'center'}); const r=b.getBoundingClientRect();"
                " for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) b.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:r.left+r.width/2,clientY:r.top+r.height/2}));"
                " return 'saved'; })()", timeout=20)
        _lg("save: " + str(svb).strip()[:40])
        time.sleep(3.0)
        for _ in range(9):
            rc, st = _browse("eval", TAB_ID, "--expression",
                             "(() => { const d=document.querySelector('ytcp-uploads-dialog'); let radio=null;"
                             " if (d) { const r=[...d.querySelectorAll('[role=radio]')].find(x=>x.offsetParent!==null && x.innerText.trim()===" + json.dumps(want) + "); radio=!!(r && r.getAttribute('aria-checked')==='true'); }"
                             " const b=document.body.innerText||''; const m=b.match(/\\b(Public|Private|Unlisted)\\b/g)||[];"
                             " return JSON.stringify({d:/draft state/i.test(b), r:radio, p:/Video published/i.test(b), v:m.join(','), h:b.replace(/\\s+/g,' ').slice(0,70)}); })()", timeout=20)
            stt = (st or "").strip().strip('"').replace('\\"', '"')
            if '"d":false' in stt and ('"r":true' in stt or '"p":true' in stt or ('"r":null' in stt and want in stt)):
                ok = True
                break
            time.sleep(2.0)
        if ok:
            break
        _lg("attempt " + str(_attempt + 1) + " verify: " + stt[:110])
    _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
    return ok

def delete_draft_rows(titles: list[str]) -> dict:
    """Delete Draft rows from the Studio Shorts list (failed upload leftovers)."""
    rc, out = _browse("tabs", "new", "--id", TAB_ID, "--url", STUDIO_VIDEOS_URL, "--keepOpen", timeout=90)
    if rc != 0:
        return {"ok": False, "error": "could not open Studio list"}
    _browse("navigate", STUDIO_VIDEOS_URL, "--tab", TAB_ID, timeout=60)
    for _ in range(20):
        time.sleep(1.5)
        rc, n = _browse("eval", TAB_ID, "--expression",
                        "(() => document.querySelectorAll('ytcp-video-row').length)()", timeout=20)
        try:
            if int(str(n).strip().strip('"')) > 0:
                break
        except Exception:
            pass
    picked = []
    for t in titles:
        needle = t[:38]
        rc, chk = _browse("eval", TAB_ID, "--expression",
                          "(() => { const r=[...document.querySelectorAll('ytcp-video-row')].find(x=>x.innerText.includes("
                          + json.dumps(needle) + ") && /\\bDraft\\b/.test(x.innerText));"
                          " if (!r) return 'none'; const cb=r.querySelector('tp-yt-paper-checkbox, [role=checkbox], #checkbox');"
                          " if (!cb) return 'no-checkbox'; const rr=cb.getBoundingClientRect();"
                          " for (const k of ['pointerdown','mousedown','pointerup','mouseup','click']) cb.dispatchEvent(new MouseEvent(k,{bubbles:true,cancelable:true,view:window,clientX:rr.left+6,clientY:rr.top+6}));"
                          " return 'checked'; })()", timeout=20)
        if "checked" in (chk or ""):
            picked.append(t)
        time.sleep(0.5)
    if not picked:
        _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        return {"ok": False, "error": "no draft rows matched", "picked": []}
    time.sleep(1.0)
    rc, r1 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const bar=[...document.querySelectorAll('ytcp-bulk-actions')].find(x=>x.offsetParent!==null && /selected/i.test(x.innerText));"
                     " const b=[...(bar||document).querySelectorAll('button, [role=button]')].find(x=>x.offsetParent!==null && /More actions/i.test((x.innerText||'').trim()));"
                     " if (!b) return 'none'; b.click(); return 'clicked'; })()", timeout=20)
    time.sleep(1.0)
    rc, r2 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const its=[...document.querySelectorAll('tp-yt-paper-item, [role=menuitem], ytcp-text-dropdown-menu-item')].filter(x=>x.offsetParent!==null && /Delete forever/i.test((x.innerText||'').trim()));"
                     " if (!its.length) return 'none'; its[0].click(); return 'clicked'; })()", timeout=20)
    time.sleep(1.5)
    rc, r3 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const d=[...document.querySelectorAll('tp-yt-paper-dialog, ytcp-confirmation-dialog, [role=dialog]')].find(x=>x.offsetParent!==null && /Delete forever/i.test(x.innerText));"
                     " if (!d) return 'no-dialog';"
                     " const chk=d.querySelector('tp-yt-paper-checkbox, [role=checkbox], input[type=checkbox]'); if (chk && chk.getAttribute('aria-checked')!=='true') chk.click();"
                     " const b=[...d.querySelectorAll('button, [role=button]')].find(x=>/^Delete forever$/i.test((x.innerText||'').trim()) && x.getAttribute('aria-disabled')!=='true');"
                     " if (!b) return 'no-confirm'; b.click(); return 'confirmed'; })()", timeout=20)
    time.sleep(3.0)
    _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
    return {"ok": "confirmed" in (r3 or ""), "picked": picked, "steps": [r1, r2, r3]}

def make_public_video_ids(video_ids: list[str]) -> dict:
    """Change visibility of already-uploaded Shorts to Public in YouTube Studio.

    Works on the content list (Shorts tab): each row is found by its title text
    (rows have no stable DOM ids), ticked, then the bulk "Edit → Visibility →
    Public → Update videos → Update videos" flow is applied. Returns
    {'ok', 'done': [ids], 'failed': [{id, error}]}.
    """
    ids = [v for v in dict.fromkeys(video_ids) if v] if isinstance(video_ids, (list, tuple)) else []
    # map video id -> title from upload records / post drafts
    data = uploads()
    titles: dict[str, str] = {}
    for k, rec in data.items():
        if rec.get("video_id"):
            t = str(rec.get("title") or "")
            if not t:
                e = _read(POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', k)}.json", {})
                t = str(e.get("title") or "")
            titles[rec["video_id"]] = t
    done: list[str] = []
    failed: list[dict] = []
    if not ids:
        return {"ok": True, "done": [], "failed": []}
    rc, out = _browse("tabs", "new", "--id", TAB_ID, "--url", STUDIO_VIDEOS_URL, "--keepOpen", timeout=90)
    if rc != 0:
        return {"ok": False, "done": [], "failed": [{"id": i, "error": "could not open Studio videos list"} for i in ids]}
    _browse("navigate", STUDIO_VIDEOS_URL, "--tab", TAB_ID, timeout=60)
    # wait for the rows to render
    for _ in range(20):
        time.sleep(1.5)
        rc, n = _browse("eval", TAB_ID, "--expression",
                        "(() => document.querySelectorAll('ytcp-video-row').length)()", timeout=20)
        try:
            if int(str(n).strip().strip('"')) > 0:
                break
        except Exception:
            pass
    selected: list[str] = []
    for vid in ids:
        title = titles.get(vid, "")
        if not title:
            failed.append({"id": vid, "error": "no title on record to locate the video row"})
            continue
        # use the first ~36 chars of the title (unguessable prefix remains unique)
        needle = title[:36]
        rc, chk = _browse("eval", TAB_ID, "--expression",
                          "(() => { const r=[...document.querySelectorAll('ytcp-video-row')].find(x=>x.innerText.includes("
                          + json.dumps(needle) + ")); if (!r) return 'none';"
                          " const cb=r.querySelector('tp-yt-paper-checkbox, [role=checkbox], #checkbox');"
                          " if (!cb) return 'no-checkbox';"
                          " const rr=cb.getBoundingClientRect();"
                          " for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) cb.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:rr.left+6,clientY:rr.top+6}));"
                          " return 'checked'; })()", timeout=20)
        if "checked" in (chk or ""):
            selected.append(vid)
        else:
            failed.append({"id": vid, "error": "row not found or not selectable: " + str(chk)[:60]})
        time.sleep(0.5)
    if not selected:
        _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
        return {"ok": False, "done": [], "failed": failed}
    time.sleep(1.2)
    # bulk Edit menu (the visible "Edit" toolbar button) → Visibility
    rc, r1 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const bar=[...document.querySelectorAll('ytcp-bulk-actions')].find(x=>x.offsetParent!==null && /selected/i.test(x.innerText));"
                     " const bs=(bar||document).querySelectorAll('button, [role=button]'); const b=[...bs].find(x=>x.offsetParent!==null && /^Edit$/i.test((x.innerText||'').trim()));"
                     " if (!b) return 'none'; b.click(); return 'clicked'; })()", timeout=20)
    time.sleep(1.0)
    # menu items: real HOVER is not needed; clicking the item with text Visibility
    rc, r2 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const its=[...document.querySelectorAll('tp-yt-paper-item, [role=menuitem], [role=option]')].filter(x=>x.offsetParent!==null && /^Visibility$/i.test((x.innerText||'').trim()));"
                     " if (!its.length) return 'none'; its[0].click(); return 'clicked'; })()", timeout=20)
    time.sleep(1.5)
    # the bulk-actions bar now has the visibility editor (currently "Private"); open its dropdown
    rc, r3 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const bar=[...document.querySelectorAll('ytcp-bulk-actions')].find(x=>x.offsetParent!==null && /Visibility/.test(x.innerText));"
                     " if (!bar) return 'no-bar';"
                     " const spans=[...bar.querySelectorAll('ytcp-select span, ytcp-dropdown-trigger')].filter(x=>x.offsetParent!==null && /^(Private|Public|Unlisted)$/.test((x.innerText||'').trim()));"
                     " const el = spans.find(x=>x.tagName==='SPAN') || spans[0]; if (!el) return 'no-select';"
                     " const r=el.getBoundingClientRect();"
                     " for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) el.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:r.left+4,clientY:r.top+4}));"
                     " return 'opened'; })()", timeout=20)
    time.sleep(1.2)
    rc, r4 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const its=[...document.querySelectorAll('tp-yt-paper-item, [role=menuitem], [role=option], ytcp-text-dropdown-menu-item')].filter(x=>x.offsetParent!==null && (x.innerText||'').trim()==='Public');"
                     " if (!its.length) return 'none'; const el=its[0]; const r=el.getBoundingClientRect();"
                     " for (const t of ['pointerdown','mousedown','pointerup','mouseup','click']) el.dispatchEvent(new MouseEvent(t,{bubbles:true,cancelable:true,view:window,clientX:r.left+6,clientY:r.top+6}));"
                     " return 'picked'; })()", timeout=20)
    time.sleep(1.2)
    # Update videos → (confirmation dialog: tick "I understand…" → Update videos)
    rc, u1 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const bar=[...document.querySelectorAll('ytcp-bulk-actions')].find(x=>x.offsetParent!==null);"
                     " if (!bar) return 'no-bar'; const b=[...bar.querySelectorAll('button')].find(x=>/Update videos/i.test(x.innerText)); if (!b) return 'no-button'; b.click(); return 'clicked'; })()", timeout=20)
    time.sleep(1.5)
    rc, u2 = _browse("eval", TAB_ID, "--expression",
                     "(() => { const d=[...document.querySelectorAll('tp-yt-paper-dialog, ytcp-dialog, [role=dialog]')].find(x=>x.offsetParent!==null && /Are you sure/i.test(x.innerText));"
                     " if (!d) return 'no-dialog';"
                     " const chk=d.querySelector('tp-yt-paper-checkbox, [role=checkbox], input[type=checkbox]'); if (chk) chk.click();"
                     " const b=[...d.querySelectorAll('button, [role=button]')].find(x=>/^Update videos$/i.test((x.innerText||'').trim()));"
                     " if (!b) return 'no-confirm'; b.click(); return 'confirmed'; })()", timeout=20)
    time.sleep(4.0)
    if "confirmed" in (u2 or ""):
        done = selected
    else:
        for vid in selected:
            failed.append({"id": vid, "error": "update not confirmed: " + str(u2)[:80]})
    _browse("tabs", "close", "--tab", TAB_ID, timeout=20)
    # persist privacy on the upload records
    data = uploads()
    for k, rec in data.items():
        if rec.get("video_id") in done:
            rec["privacy"] = "public"
            rec["made_public_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    _write(UPLOADS, data)
    for k, rec in data.items():
        if rec.get("video_id") in done:
            p = POSTS / f"{re.sub(r'[^A-Za-z0-9_.-]+', '-', k)}.json"
            e = _read(p, None)
            if isinstance(e, dict):
                e["privacy"] = "public"
                p.write_text(json.dumps(e, indent=2, ensure_ascii=False), encoding="utf-8")
    st = _read(STATE, {}) or {}
    st["made_public"] = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "done": done, "failed": failed}
    _write(STATE, st)
    return {"ok": not failed, "done": done, "failed": failed}


def make_public_all() -> dict:
    """Make every uploaded clip that is not yet Public visible as Public."""
    data = uploads()
    todo = [r.get("video_id") for r in data.values()
            if r.get("video_id") and str(r.get("privacy") or "public") != "public"
            and not r.get("made_public_at")]
    return make_public_video_ids(todo)


def pending_keys() -> list[str]:
    done = uploads()
    today = time.strftime("%Y-%m-%d")
    rows = []
    for f in sorted(POSTS.glob("*.json")):
        e = _read(f, {})
        if not isinstance(e, dict):
            continue
        k = e.get("key") or f.stem
        rec = done.get(k) or {}
        if (e.get("status") == "posted" and not rec.get("removed")) or (rec.get("video_id") and not rec.get("removed")):
            continue
        rows.append((0 if e.get("approved_day") == today else 1, e.get("approved_day") or "9999", k))
    rows.sort()
    return [r[2] for r in rows]


def upload_pending(limit: int = 0, privacy: str | None = None, dry: bool = False, key: str | None = None,
                   keep_tab: bool = False) -> dict:
    keys = [key] if key else pending_keys()
    if limit:
        keys = keys[:limit]
    results = [upload_post(k, privacy=privacy, dry=dry, keep_tab=keep_tab) for k in keys]
    return {"ok": all(r.get("ok") for r in results) or not results, "count": len(results),
            "uploaded": [r for r in results if r.get("ok") and r.get("video_id")],
            "skipped": [r for r in results if r.get("skipped")],
            "errors": [r for r in results if not r.get("ok")],
            "results": results}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Upload approved clips to YouTube Shorts via the signed-in browser")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--privacy", choices=["private", "unlisted", "public"], default=None)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--key", default=None)
    ap.add_argument("--keep-tab", action="store_true")
    args = ap.parse_args(argv)
    if args.check:
        print(json.dumps(auth_status(), indent=2))
        return 0
    res = upload_pending(limit=args.limit, privacy=args.privacy, dry=args.dry_run, key=args.key, keep_tab=args.keep_tab)
    print(json.dumps({k: v for k, v in res.items() if k != "results"}, indent=2, ensure_ascii=False))
    for r in res["results"]:
        if r.get("ok"):
            print(f"  OK {r.get('video_id') or '(dry)'} {r.get('title', '')[:60]} -> {r.get('url', '')}")
        else:
            print(f"  FAIL {r.get('error')}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
