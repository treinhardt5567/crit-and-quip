#!/usr/bin/env python3
"""Scan the channel's source playlist once a day and queue any new videos.

Config lives in appdata/playlist.json:
    {"url": "https://www.youtube.com/playlist?list=PL...",
     "enabled": true,
     "options": {"game": "gaming", "clips": 4, "clip_length": 26, "layout": "blur"}}

The queue daemon calls `scan()` on every loop; it only hits YouTube when the
playlist hasn't been scanned yet today. `--force` scans immediately.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "appdata"
CFG = APP / "playlist.json"
STATE = APP / "playlist_state.json"
SEEN = APP / "seen.json"
DEFAULT_CFG = {
    "url": "", "enabled": True,
    "options": {"game": "gaming", "clips": 4, "clip_length": 26, "layout": "blur", "quality": "high"},
}
CHANNELS_FILE = APP / "channels.json"
# Gaming niche roster (handle -> channel id). Feeds are read from YouTube's public
# per-channel RSS, so discovery needs no API key and survives bot checks.
DEFAULT_CHANNELS = [
    {"name": "xQc", "handle": "@xQc", "channel_id": "UCAcqWLNfTmEDetgGQ9h3TXA", "enabled": True},
    {"name": "MoistCr1TiKaL (penguinz0)", "handle": "@penguinz0", "channel_id": "UCq6VFHwMzcMXbuKyG7SQYIg", "enabled": True},
    {"name": "Asmongold", "handle": "@AsmongoldTV", "channel_id": "", "enabled": True},
    {"name": "Jerma985", "handle": "@jerma985", "channel_id": "UCK3kaNXbB57CLcyhtccV_yw", "enabled": True},
    {"name": "DSPGaming", "handle": "@DSPGaming", "channel_id": "UCGAQFQoZNIFUnQQuA-Llu9A", "enabled": True},
]
MIN_VIEWS_DEFAULT = 15000      # niche creators vary a lot; skip tiny uploads
MAX_PER_DAY_DEFAULT = 3        # don't flood the approval queue
LONGFORM_SECONDS = 600        # summary mode only for real longform


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")


def playlist_id(url: str) -> str:
    m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", str(url or ""))
    return m.group(1) if m else ""


def load_cfg() -> dict:
    cfg = dict(DEFAULT_CFG)
    raw = load_json(CFG, {}) or {}
    cfg.update(raw)
    opts = dict(DEFAULT_CFG["options"])
    opts.update(cfg.get("options") or {})
    cfg["options"] = opts
    cfg.setdefault("channels_enabled", True)
    cfg.setdefault("min_views", MIN_VIEWS_DEFAULT)
    cfg.setdefault("max_per_day", MAX_PER_DAY_DEFAULT)
    cfg.setdefault("playlist_max_new", 3)
    cfg.setdefault("summary_mode", True)
    # Normalise the playlist sources: legacy single `url` plus any `playlists` list.
    sources = [s for s in (cfg.get("playlists") or []) if isinstance(s, dict) and s.get("url")]
    if not sources and cfg.get("url"):
        sources = [{"url": cfg["url"], "enabled": True}]
    seen_urls = set()
    clean = []
    for s in sources:
        u = str(s.get("url") or "").strip()
        if not u or u in seen_urls:
            continue
        seen_urls.add(u)
        clean.append({"url": u, "enabled": bool(s.get("enabled", True)), "options": s.get("options") or {}})
    cfg["playlists"] = clean
    cfg["url"] = clean[0]["url"] if clean else ""
    return cfg


def save_playlists(urls: list[str]) -> dict:
    cfg = load_cfg()
    old = {s["url"]: s for s in cfg.get("playlists") or []}
    cfg["playlists"] = [{"url": u.strip(), "enabled": True, "options": (old.get(u.strip()) or {}).get("options") or {}}
                        for u in urls if str(u).strip()]
    cfg["url"] = cfg["playlists"][0]["url"] if cfg["playlists"] else ""
    save_json(CFG, {k: v for k, v in cfg.items() if k not in ("options",)} | {"options": cfg["options"]})
    return cfg


def load_channels() -> list[dict]:
    data = load_json(CHANNELS_FILE, None)
    if not isinstance(data, list) or not data:
        return [dict(c) for c in DEFAULT_CHANNELS]
    return data


def save_channels(channels: list[dict]) -> None:
    save_json(CHANNELS_FILE, channels)


def discover_channel_id(handle: str) -> str:
    """Resolve a @handle to its UC… channel id from the public channel page."""
    import urllib.request
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
          "Accept-Language": "en-US,en;q=0.9"}
    h = handle if handle.startswith("@") else "@" + handle
    html = urllib.request.urlopen(urllib.request.Request(f"https://www.youtube.com/{h}/videos", headers=ua), timeout=25).read().decode("utf-8", "ignore")
    m = re.search(r'"externalId":"(UC[A-Za-z0-9_-]{20,})"', html) or re.search(r'"channelId":"(UC[A-Za-z0-9_-]{20,})"', html)
    return m.group(1) if m else ""


def channel_feed(channel_id: str, limit: int = 15) -> list[dict]:
    """Recent uploads from the public RSS feed: id, title, views, published, description."""
    import urllib.request
    import xml.etree.ElementTree as ET
    ua = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36"}
    xml = urllib.request.urlopen(urllib.request.Request(
        f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", headers=ua), timeout=25).read()
    root = ET.fromstring(xml)
    ns = {"a": "http://www.w3.org/2005/Atom", "yt": "http://www.youtube.com/xml/schemas/2015", "media": "http://search.yahoo.com/mrss/"}
    out = []
    for e in root.findall("a:entry", ns)[:limit]:
        vid = e.findtext("yt:videoId", default="", namespaces=ns)
        title = e.findtext("a:title", default="", namespaces=ns)
        published = e.findtext("a:published", default="", namespaces=ns)
        views = 0
        stats = e.find("media:group/media:community/media:statistics", ns)
        if stats is not None:
            try:
                views = int(stats.get("views") or 0)
            except ValueError:
                views = 0
        desc = e.findtext("media:group/media:description", default="", namespaces=ns)
        if vid:
            out.append({"id": vid, "title": title, "views": views,
                        "url": f"https://www.youtube.com/watch?v={vid}",
                        "published": published, "description": " ".join(desc.split())[:600]})
    return out


def save_cfg(url: str | None = None, options: dict | None = None, enabled: bool | None = None) -> dict:
    cfg = load_cfg()
    if url is not None:
        cfg["url"] = str(url).strip()
    if options:
        cfg["options"].update({k: v for k, v in options.items() if v is not None})
    if enabled is not None:
        cfg["enabled"] = bool(enabled)
    save_json(CFG, cfg)
    return cfg


def list_playlist(url: str) -> list[dict]:
    """Return playlist entries in playlist order: [{'id', 'title', 'url'}]."""
    sys.path.insert(0, str(HERE))
    import yt_fetch  # noqa: WPS433 (local import keeps normal clipping numpy-free)
    # Cookies only matter for playlists YouTube requires a sign-in for: an exported
    # cookies.txt, or a browser profile. On this machine yt-dlp can't decrypt the
    # browser cookie DB (DPAPI), so those attempts are skipped once they fail, and
    # the error stays readable instead of a raw DPAPI traceback.
    has_cookie_file = False
    try:
        names = set()
        for line in yt_fetch.COOKIES_FILE.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.strip() and not line.startswith("#") and "\t" in line:
                names.add(line.split("\t")[-2] if len(line.split("\t")) >= 7 else "")
        # Signed-in YouTube cookies have a login session (SID/HSID/SSID/SAPISID or
        # __Secure-*PSID). Anonymous visitor cookies yt-dlp writes by themselves
        # don't unlock private playlists.
        has_cookie_file = any(n in names for n in ("SID", "HSID", "SSID", "SAPISID", "__Secure-1PSID", "__Secure-3PSID"))
    except OSError:
        pass
    # (clients, cookies, label). Anonymous clients first; a cookies.txt beats the
    # browser DB because yt-dlp can't decrypt it on this machine (DPAPI).
    attempts: list[tuple[list[str] | None, str | None, str]] = [
        (["web"], None, "anonymous"),
        (["web_safari", "ios", "web"], None, "anonymous"),
    ]
    if has_cookie_file:
        attempts += [(None, "file", "cookies.txt"), (["web"], "file", "cookies.txt")]
    elif not yt_fetch.COOKIES_FILE.exists():
        # No cookies.txt at all (a cookies.txt with only anonymous cookies is not
        # a login and is already picked up by ytdlp_base).
        attempts += [(None, "chrome:Profile 1", "Chrome"), (None, "chrome", "Chrome")]
    last = ""
    cookies_broken = False
    cookie_err = ""
    for clients, cookies, label in attempts:
        if cookies and cookies_broken:
            continue
        cmd = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--flat-playlist", "--dump-single-json",
               "--retries", "3", "--socket-timeout", "30", "--js-runtimes", "node"]
        if clients:
            cmd += ["--extractor-args", "youtube:player_client=" + ",".join(clients)]
        if cookies == "file":
            cmd += ["--cookies", str(yt_fetch.COOKIES_FILE)]
        elif cookies:
            cmd += ["--cookies-from-browser", cookies]
        cmd += [url]
        p = yt_fetch.run(cmd, timeout=240)
        if p.returncode != 0:
            out = p.stdout or ""
            lines = [ln for ln in out.strip().splitlines() if ln.strip()]
            # yt-dlp prints "ERROR: ..." first and a bare "null" line last; keep the error.
            last = next((ln for ln in lines if ln.startswith("ERROR")), lines[0] if lines else f"exit {p.returncode}")
            if "DPAPI" in out or "could not copy" in out.lower():
                cookies_broken = True
                cookie_err = f"browser cookies unreadable ({label})"
                continue
            if ("does not exist" in out.lower() or "private" in out.lower() or "members" in out.lower()) and cookies:
                cookie_err = (f"cookies.txt was rejected — re-export it while signed in" if cookies == "file"
                              else f"{label} cookies were rejected (not signed in?)")
                continue
            if "does not exist" in out.lower():
                last = "the playlist is private or removed"
            continue
        try:
            start = p.stdout.find("{")
            data = json.loads(p.stdout[start:])
        except Exception as exc:
            last = f"parse error: {exc}"
            continue
        entries = []
        for e in data.get("entries") or []:
            vid = str(e.get("id") or "").strip()
            if not vid:
                continue
            entries.append({"id": vid, "title": str(e.get("title") or ""),
                            "url": str(e.get("url") or f"https://www.youtube.com/watch?v={vid}")})
        return entries
    if ("does not exist" in last.lower() or "private" in last.lower()):
        hint = cookie_err or "signed-in cookies unavailable"
        raise RuntimeError(f"the playlist is private or removed, and anonymous access is refused ({hint}) — "
                           f"export cookies.txt to appdata/cookies.txt to scan it")
    raise RuntimeError(last or "playlist scan failed")


def known_video_ids() -> set[str]:
    """Ids already seen anywhere in the pipeline (pending, output, queue, seen list)."""
    ids = set(load_json(SEEN, {}).get("ids", []))
    try:
        import paste_window as pw  # local import: only needed when scanning
        for p in pw.read_pending():
            src = str(p.get("source") or "")
            m = re.search(r"[A-Za-z0-9_-]{11}", src)
            if m:
                ids.add(m.group(0))
    except Exception:
        pass
    try:
        for d in (APP / "Pending approval").glob("*.json"):
            data = load_json(d, {})
            for c in data.get("clips", []):
                m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", str(c.get("source_url") or ""))
                if m:
                    ids.add(m.group(1))
    except Exception:
        pass
    return ids


def save_source_meta(vid: str, title: str, channel: str, description: str, views: int = 0, url: str = "") -> None:
    """Stash title/channel/description so the daemon can pass a brief to the clipper."""
    entry = {"id": vid, "title": title, "channel": channel, "description": description,
             "views": views, "url": url or f"https://www.youtube.com/watch?v={vid}",
             "found_at": time.strftime("%Y-%m-%d %H:%M:%S")}
    mf = APP.parent.parent / "videos" / f"{vid}.meta.json"   # crit-and-quip/../videos
    try:
        old = load_json(mf, {}) or {}
        old.update(entry)
        save_json(mf, old)
        return
    except Exception:
        pass
    db = load_json(APP / "source_meta.json", {}) or {}
    db[vid] = entry
    save_json(APP / "source_meta.json", db)


def scan_channels(cfg: dict, seen: set[str]) -> tuple[list[str], list[dict], list[str]]:
    """Discover recent, popular uploads from the enabled creator roster."""
    queued_ids: list[str] = []
    picks: list[dict] = []
    errors: list[str] = []
    cap = max(0, int(cfg.get("max_per_day") or MAX_PER_DAY_DEFAULT))
    min_views = int(cfg.get("min_views") or MIN_VIEWS_DEFAULT)
    today = time.strftime("%Y-%m-%d")
    state = load_json(STATE, {})
    per_day = state.get("channel_picks", {}) if state.get("channel_picks", {}).get("day") == today else {"day": today, "ids": []}
    budget = max(0, cap - len(per_day.get("ids", [])))
    if budget <= 0:
        return [], [], []
    for ch in load_channels():
        if not ch.get("enabled", True) or budget <= 0:
            continue
        cid = str(ch.get("channel_id") or "").strip()
        if not cid:
            errors.append(f"{ch.get('name')}: no channel id (set it in Studio > Channels)")
            continue
        try:
            feed = channel_feed(cid)
        except Exception as exc:
            errors.append(f"{ch.get('name')}: feed failed ({str(exc)[:80]})")
            continue
        for e in feed:
            if budget <= 0:
                break
            if e["id"] in seen or e["id"] in per_day.get("ids", []):
                continue
            if e["views"] < min_views:
                continue
            seen.add(e["id"])
            per_day.setdefault("ids", []).append(e["id"])
            picks.append({**e, "channel_name": ch.get("name", "")})
            queued_ids.append(e["id"])
            budget -= 1
    state["channel_picks"] = per_day
    save_json(STATE, state)
    return queued_ids, picks, errors


def scan(force: bool = False) -> dict:
    cfg = load_cfg()
    state = load_json(STATE, {})
    url = str(cfg.get("url") or "").strip()
    today = time.strftime("%Y-%m-%d")
    if not cfg.get("enabled", True):
        return {"ok": True, "skipped": True, "reason": "playlist scanning is off", "url": url,
                "last_scan": state.get("last_scan"), "new": 0, "queued": []}
    already = state.get("last_scan") == today and not state.get("last_error")
    if not url and not cfg.get("channels_enabled", True):
        return {"ok": False, "error": "no playlist URL or channels configured yet", "url": "",
                "last_scan": state.get("last_scan"), "new": 0, "queued": []}
    if not force and already and not url:
        return {"ok": True, "skipped": True, "reason": "already scanned today", "url": url,
                "last_scan": state.get("last_scan"), "new": 0, "queued": [], "count": state.get("last_count")}
    entries: list[dict] = []
    errors: list[str] = []
    per_list: list[tuple[dict, list[dict]]] = []
    cap_new = int(cfg.get("playlist_max_new") or 3)
    seen = known_video_ids()
    if not (not force and already):
        for src in cfg.get("playlists") or []:
            if not src.get("enabled", True):
                continue
            try:
                ents = list_playlist(src["url"])
            except Exception as exc:
                errors.append(f"playlist {playlist_id(src['url']) or src['url']}: {str(exc)[:120]}")
                continue
            fresh = [e for e in ents if e["id"] not in seen]
            take = fresh[:max(0, cap_new)]
            for e in take:
                seen.add(e["id"])
            per_list.append((src, take))
            entries += ents
    new = [e for _, take in per_list for e in take]
    channel_ids, channel_picks, channel_errors = ([], [], [])
    if cfg.get("channels_enabled", True):
        channel_ids, channel_picks, channel_errors = scan_channels(cfg, seen)
    errors += channel_errors
    queued: list[str] = []
    messages: list[str] = []
    try:
        import paste_window as pw
        for src, take in per_list:
            if take:
                opts = {**(cfg.get("options") or {}), **(src.get("options") or {})}
                messages.append(pw.enqueue_urls([e["url"] for e in take], opts))
        if channel_ids:
            messages.append(pw.enqueue_urls([f"https://www.youtube.com/watch?v={v}" for v in channel_ids], cfg.get("options") or {}))
    except Exception as exc:
        errors.append(f"enqueue failed: {exc}")
    for p in channel_picks:
        save_source_meta(p["id"], p["title"], p.get("channel_name", ""), p.get("description", ""), p.get("views", 0), p.get("url", ""))
        queued.append(p["id"])
    queued += [e["id"] for e in new]
    save_json(SEEN, {"ids": sorted(seen | {e["id"] for e in entries})})
    state.update({"last_scan": today, "last_try": time.strftime("%Y-%m-%d %H:%M:%S"),
                  "last_error": "; ".join(errors)[:400], "last_count": len(entries) + len(channel_picks),
                  "last_new": len(new) + len(channel_ids), "url": url,
                  "new_titles": ([e["title"] for e in new] + [p["title"] for p in channel_picks])[:10]})
    save_json(STATE, state)
    return {"ok": not errors, "url": url, "count": state["last_count"], "new": state["last_new"],
            "queued": queued, "new_titles": state["new_titles"], "last_scan": today,
            "message": " · ".join(messages), "errors": errors}


def status() -> dict:
    cfg = load_cfg()
    state = load_json(STATE, {})
    return {"url": cfg.get("url") or "", "enabled": bool(cfg.get("enabled", True)),
            "playlists": [s["url"] for s in cfg.get("playlists") or []],
            "playlist_id": playlist_id(cfg.get("url") or ""), "options": cfg.get("options"),
            "last_scan": state.get("last_scan"), "last_try": state.get("last_try"),
            "last_error": state.get("last_error") or "", "last_count": state.get("last_count"),
            "last_new": state.get("last_new"), "new_titles": state.get("new_titles") or [],
            "channels_enabled": bool(cfg.get("channels_enabled", True)),
            "channels": load_channels(), "min_views": cfg.get("min_views"), "max_per_day": cfg.get("max_per_day"),
            "summary_mode": bool(cfg.get("summary_mode", True))}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Scan the daily source playlist and queue new videos")
    ap.add_argument("--force", action="store_true", help="scan even if already scanned today")
    ap.add_argument("--url", help="set the playlist URL and save it to playlist.json")
    ap.add_argument("--off", action="store_true", help="disable daily scanning")
    ap.add_argument("--on", action="store_true", help="enable daily scanning")
    ap.add_argument("--channels", help="one creator per line: Name|@handle|UC... (replaces the roster)")
    ap.add_argument("--channels-off", action="store_true", help="stop discovering from the creator roster")
    ap.add_argument("--channels-on", action="store_true", help="discover from the creator roster")
    ap.add_argument("--min-views", type=int, help="only auto-queue creator uploads with at least this many views")
    ap.add_argument("--max-per-day", type=int, help="max creator videos auto-queued per day")
    args = ap.parse_args(argv)
    if args.channels:
        rows = []
        for line in args.channels.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|")]
            handle = parts[1] if len(parts) > 1 else ""
            cid = parts[2] if len(parts) > 2 else ""
            if not cid and handle:
                try:
                    cid = discover_channel_id(handle)
                except Exception:
                    cid = ""
            rows.append({"name": parts[0], "handle": handle, "channel_id": cid, "enabled": True})
        save_channels(rows)
        print(f"saved {len(rows)} channel(s)")
    if args.channels_off:
        save_cfg(enabled=None)
        cfg = load_cfg(); cfg["channels_enabled"] = False; save_json(CFG, cfg); print("channel discovery off")
    if args.channels_on:
        cfg = load_cfg(); cfg["channels_enabled"] = True; save_json(CFG, cfg); print("channel discovery on")
    if args.min_views is not None or args.max_per_day is not None:
        cfg = load_cfg()
        if args.min_views is not None: cfg["min_views"] = args.min_views
        if args.max_per_day is not None: cfg["max_per_day"] = args.max_per_day
        save_json(CFG, cfg); print("saved discovery limits")
    if args.url is not None:
        urls = [u.strip() for u in str(args.url).replace(",", "\n").splitlines() if u.strip()]
        save_playlists(urls)
        print(f"saved {len(urls)} playlist(s)")
    if args.off:
        save_cfg(enabled=False)
        print("playlist scanning off")
    if args.on:
        save_cfg(enabled=True)
        print("playlist scanning on")
    if args.url is None and not args.off and not args.on or args.force:
        res = scan(force=args.force)
        print(json.dumps(res, indent=2, ensure_ascii=False)[:1200])
        return 0 if res.get("ok") or res.get("skipped") else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
