#!/usr/bin/env python3
"""User-input-driven discovery ("my algorithm"): find more videos to cut from what the
user approved / denied / why.

Signals (all local, no API key):

  * **Source channels the user liked** — channels of approved clips (and their sibling
    uploads), ranked by approval count minus denials.
  * **Topics the user liked** — words in the titles of approved clips + the titles the
    user picked for them, minus words that keep showing up in denied clips/reasons.
  * **Sources the user denied** — the same source video is down-weighted so its other
    moments aren't re-suggested ahead of fresh material.
  * **Why denied** — reason words like "no payoff" / "context" / "cuts off" already
    steer clip selection (clipper.learn_history); here "cuts off"/"context" pushes the
    search toward longer source material (podcasts / story VODs).

It then queries YouTube's public pages (no key) for candidates — channel tabs, channel
search ("<channel>" + topic), and YouTube search results for the top topic phrases —
scores them, skips anything already known, and queues the best few via
`paste_window.enqueue_urls`.

Run:
  python history_discovery.py --dry-run       # show what it would queue
  python history_discovery.py --limit 3       # queue up to 3 new videos
  python history_discovery.py --channels       # also search channels for the top topics
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
APP = HERE / "appdata"
PENDING = APP / "Pending approval"
STATE = APP / "history_discovery.json"
VOD = HERE.parent.parent / "videos"

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
      "Accept-Language": "en-US,en;q=0.9"}

STOP = {
    "the", "a", "an", "and", "or", "but", "to", "of", "in", "on", "at", "for", "is", "it", "he", "she",
    "they", "we", "you", "i", "my", "your", "his", "her", "that", "this", "with", "by", "from", "as", "be",
    "was", "were", "are", "been", "being", "have", "has", "had", "do", "does", "did", "not", "no", "yes",
    "so", "just", "like", "what", "wait", "oh", "well", "okay", "ok", "then", "than", "there", "here",
    "ai", "voice", "clip", "clips", "game", "gaming", "video", "videos", "full", "watch", "part", "live",
    "twitch", "youtube", "stream", "streams", "reddit", "x", "vs", "about", "how", "why", "who",
    "him", "her", "them", "one", "two", "three", "got", "get", "get's", "pov", "day", "days", "guy",
    "dude", "bro", "man", "people", "thing", "things", "way", "really", "very", "much", "some", "any",
    "all", "more", "most", "out", "up", "off", "down", "over", "into", "back", "again", "now", "new",
    "god", "gods", "holy", "wrong", "best", "ever", "never", "still", "even", "only", "own", "same",
    "it's", "don't", "i'm", "that's", "you're", "he's", "she's", "they're", "we're", "can't", "won't",
    "didn't", "doesn't", "isn't", "wasn't", "could", "would", "should", "will", "can", "may", "might",
    "also", "because", "when", "while", "after", "before", "about", "think", "know", "want", "need",
    "see", "seeing", "seen", "look", "looks", "looking", "say", "said", "says", "talk", "talks", "talking",
    "make", "makes", "made", "take", "takes", "took", "give", "goes", "going", "went", "gone", "come",
    "coming", "came", "let's", "lets", "its", "it's", "he's", "you", "your", "you're", "we're", "they're",
    "patch", "notes", "update", "updates", "reacts", "reaction", "react", "review", "reviews", "prt",
    "highlights", "highlight", "moment", "moments", "latest", "official", "trailer", "teaser",
    "vision", "stuff", "things", "skip", "still", "ever", "first", "last", "next", "week", "month",
    "year", "time", "times", "today", "yesterday", "after", "before", "during", "while", "until",
    "more", "less", "most", "least", "very", "much", "many", "better", "worse", "best", "worst",
    "think", "thinks", "thought", "feel", "feels", "felt", "find", "finds", "found", "put", "puts",
    "play", "plays", "played", "playing", "work", "works", "worked", "working", "start", "starts",
    "started", "stop", "stops", "stopped", "try", "tries", "tried", "trying", "call", "calls", "called",
    "tell", "tells", "told", "ask", "asks", "asked", "keep", "keeps", "kept", "leave", "leaves", "left",
    "move", "moves", "moved", "turn", "turns", "turned", "run", "runs", "ran", "running", "walk",
    "happen", "happens", "happened", "happening", "change", "changes", "changed", "real", "really",
}


def _load(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _save(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def tokens(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z']{3,}", str(text or "").lower()) if w not in STOP]


def read_history() -> list[dict]:
    """All clips from pending JSONs with status/decision fields."""
    out: list[dict] = []
    for f in sorted(PENDING.glob("*.json"), key=lambda p: p.stat().st_mtime):
        d = _load(f, {})
        for c in d.get("clips", []):
            c = dict(c)
            c["_file"] = f.name
            c["_override"] = d.get("override") or {}
            out.append(c)
    return out


def entry_signal(clip: dict, meta: dict | None = None) -> dict:
    """Rank a candidate upload against the user's history: 0..1-ish score."""
    meta = meta or {}
    channel = str(meta.get("channel") or clip.get("source_title") or "").lower()
    views = int(clip.get("views") or meta.get("views") or 0)
    title = str(clip.get("title") or meta.get("title") or "")
    return {"channel": channel, "views": views, "title": title}


def profile(history: list[dict]) -> dict:
    """Aggregate the user's decisions into discovery signals."""
    approved: list[dict] = []
    denied: list[dict] = []
    for c in history:
        st = c.get("status", "pending")
        if st == "approved":
            approved.append(c)
        elif st == "denied":
            denied.append(c)
    liked_words: dict[str, float] = {}
    for c in approved:
        w = set(tokens(c.get("title")) + tokens(c.get("source_title") or ""))
        w |= set(tokens(c.get("hook") or ""))
        picked = tokens(c.get("title") or "")
        for t in w:
            liked_words[t] = liked_words.get(t, 0.0) + 1.0
        for t in set(picked):
            liked_words[t] = liked_words.get(t, 0.0) + 2.0     # words in the title the user chose
    denied_words: dict[str, float] = {}
    for c in denied:
        w = set(tokens(c.get("title")) + tokens(c.get("source_title") or ""))
        w |= set(tokens(c.get("hook") or ""))
        for t in w:
            denied_words[t] = denied_words.get(t, 0.0) + 1.0
        for t in set(tokens(c.get("deny_reason") or "")):
            denied_words[t] = denied_words.get(t, 0.0) + 1.0
    # channels & sources
    # Channels: a channel channel gets credit when its videos are approved; a denial
    # alone only counts if the user's reason is about the *source* ("boring", "not
    # interested", "dumb", "skip") — clip-level reasons ("no payoff", "cuts off") are
    # about the cut, not the channel.
    ch_like: dict[str, float] = {}
    for c in approved:
        ch = source_channel(c)
        if ch:
            ch_like[ch] = ch_like.get(ch, 0.0) + 2.0
    for c in denied:
        reason = str(c.get("deny_reason") or "").lower()
        if any(k in reason for k in ("boring", "not interested", "don't like", "dont like", "skip", "dumb", "hate", "bad source", "why this")):
            ch = source_channel(c)
            if ch:
                ch_like[ch] = ch_like.get(ch, 0.0) - 1.5
    # why-denied words (which structural fix the user wants next)
    reasons = " ".join(str(c.get("deny_reason") or "").lower() for c in denied)
    wants_longer = any(k in reasons for k in ("cuts off", "context", "no payoff", "cut off", "doesn't hold", "too short", "short", "no idea"))
    denied_sources = {str(c.get("source") or "") for c in denied if c.get("source")}
    approved_sources = {str(c.get("source") or "") for c in approved if c.get("source")}
    # channels the user's roster covers (search queries are scoped there)
    roster: list[str] = []
    saved = _load(APP / "channels.json", None)
    if isinstance(saved, list):
        for x in saved:
            nm = str(x.get("name") or "").split(" (")[0].strip()
            if nm and x.get("enabled", True):
                roster.append(nm)
    return {
        "approved": len(approved), "denied": len(denied),
        "n_sources": len({c.get("source") for c in approved + denied if c.get("source")}),
        "liked_words": liked_words, "denied_words": denied_words,
        "channels": ch_like, "wants_longer": wants_longer, "roster": roster,
        "denied_sources": denied_sources, "approved_sources": approved_sources,
    }


_META_CACHE: dict[str, dict] = {}


def source_meta(clip: dict) -> dict:
    """The source video's meta (videos/<id>.meta.json): title/channel/description/views."""
    vid = str(clip.get("source") or "")
    m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", str(clip.get("source_url") or ""))
    if m:
        vid = m.group(1)
    if not vid:
        return {}
    if vid in _META_CACHE:
        return _META_CACHE[vid]
    meta: dict = {}
    for base in (VOD,):
        p = base / f"{vid}.meta.json"
        if p.exists():
            try:
                meta = json.loads(p.read_text(encoding="utf-8")) or {}
            except Exception:
                meta = {}
    _META_CACHE[vid] = meta
    return meta


def source_channel(clip: dict) -> str:
    """The channel behind a clip (from its source video meta)."""
    meta = source_meta(clip)
    ch = str(meta.get("channel") or meta.get("uploader") or "")
    if ch:
        return ch.strip()
    # fall back to the source title's creator for creator-upload titles
    saved = _load(APP / "channels.json", None)
    names = []
    if isinstance(saved, list):
        names = [str(x.get("name") or "") for x in saved]
    st = str(clip.get("source_title") or "")
    for nm in names:
        key = nm.split(" (")[0].lower()
        if key and key in st.lower():
            return nm.split(" (")[0]
    return ""


def _fetch(url: str, timeout: int = 25) -> str:
    return urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout).read().decode("utf-8", "ignore")


def _yt_initial(html: str) -> dict:
    m = re.search(r"var ytInitialData\s*=\s*(\{.*?\});</script>", html, re.S)
    if not m:
        return {}
    try:
        return json.loads(m.group(1))
    except Exception:
        return {}


def _walk(node, key):
    """Yield every dict value under a key anywhere in a nested JSON."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from _walk(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v, key)


def parse_videos(json_data: dict, limit: int = 40) -> list[dict]:
    """Pull video renderers out of a YouTube page/search response."""
    out: list[dict] = []
    seen: set[str] = set()
    for r in _walk(json_data, "videoRenderer"):
        if not isinstance(r, dict):
            continue
        try:
            vid = r["videoId"]
        except Exception:
            continue
        if vid in seen:
            continue
        seen.add(vid)
        title = ""
        for run in (r.get("title") or {}).get("runs") or []:
            title += run.get("text", "")
        if not title:
            title = str((r.get("title") or {}).get("simpleText") or "")
        ch = ""
        for run in ((r.get("ownerText") or {}).get("runs") or [])[:1]:
            ch = run.get("text", "")
        if not ch:
            ch = str((r.get("longBylineText") or {}).get("simpleText") or "")
        views = 0
        vct = r.get("viewCountText") or {}
        vtxt = str(vct.get("simpleText") or "")
        if not vtxt:
            vtxt = " ".join(x.get("text", "") for x in (vct.get("runs") or []))
        m = re.search(r"([\d.,]+[KMB]?)\s*views?", vtxt, re.I)
        if m:
            num = m.group(1).replace(",", "").upper()
            mult = {"K": 1_000, "M": 1_000_000, "B": 1_000_000_000}.get(num[-1], None)
            try:
                views = int(float(num[:-1] if mult else num) * (mult or 1))
            except ValueError:
                views = 0
        age = str((r.get("publishedTimeText") or {}).get("simpleText") or "")
        out.append({"id": vid, "title": title, "channel": ch, "views": views, "age": age,
                    "url": f"https://www.youtube.com/watch?v={vid}"})
        if len(out) >= limit:
            break
    return out


def search_youtube(query: str, limit: int = 30) -> list[dict]:
    url = "https://www.youtube.com/results?search_query=" + urllib.parse.quote_plus(query) + "&sp=EgIQAQ%3D%3D"
    try:
        data = _yt_initial(_fetch(url))
    except Exception:
        return []
    return parse_videos(data, limit)


def channel_search(handle_or_id: str, query: str, limit: int = 30) -> list[dict]:
    base = handle_or_id if handle_or_id.startswith("@") else f"https://www.youtube.com/channel/{handle_or_id}"
    if not base.startswith("http"):
        base = f"https://www.youtube.com/{base.removeprefix('@') if False else handle_or_id}"
    url = base.rstrip("/") + "/search?query=" + urllib.parse.quote_plus(query)
    try:
        data = _yt_initial(_fetch(url))
    except Exception:
        return []
    return parse_videos(data, limit)


def channel_videos(handle: str, limit: int = 30) -> list[dict]:
    h = str(handle or "").strip()
    if not h:
        return []
    if h.startswith("UC") and len(h) >= 20:
        url = f"https://www.youtube.com/channel/{h}/videos"
    else:
        url = f"https://www.youtube.com/{h.lstrip('@')}/videos"
    try:
        data = _yt_initial(_fetch(url))
    except Exception:
        return []
    return parse_videos(data, limit)


def build_queries(prof: dict) -> list[str]:
    like = prof["liked_words"]
    dislike = prof["denied_words"]
    ranked = sorted(like.items(), key=lambda kv: (kv[1] - 1.5 * dislike.get(kv[0], 0.0), kv[1]), reverse=True)
    words = [w for w, s in ranked if s > 0 and len(w) >= 4][:12]
    # only words that survive as *exclusive* to approvals (not in many denials)
    words = [w for w in words if dislike.get(w, 0.0) < like.get(w, 0.0) * 0.5]
    phrases = [" ".join(words[i:i + 2]) for i in range(0, len(words) - 1, 2)]
    qs: list[str] = []
    for p in phrases[:2]:
        qs.append(p)
    for w in words[:4]:
        qs.append(w)
    seen, out = set(), []
    for q in qs:
        if q.lower() not in seen:
            seen.add(q.lower())
            out.append(q)
    return out


def known_ids() -> set[str]:
    ids: set[str] = set()
    try:
        from playlist_scan import known_video_ids
        ids |= set(known_video_ids())
    except Exception:
        pass
    st = _load(STATE, {})
    ids |= set(st.get("queued", []))
    return ids


def score_candidate(c: dict, prof: dict) -> tuple[float, list[str]]:
    t = tokens(c.get("title"))
    like = prof["liked_words"]
    dislike = prof["denied_words"]
    hits = [w for w in set(t) if like.get(w, 0) > 0]
    bad = [w for w in set(t) if dislike.get(w, 0) > 0 and like.get(w, 0) == 0]
    ch = str(c.get("channel") or "").lower()
    ch_bonus = prof["channels"].get(ch, 0.0)
    roster_hit = any(r.lower() in ch for r in prof.get("roster", []))
    # creator clip/highlight channels count as roster: they mirror a tracked creator
    chl_hit = any(k in ch for k in ("clips", "highlights", "moments", "rewind", "2ndjerma", "jermoments",
                                    "asmongold", "penguinz0", "xqc", "jerma", "dsp"))
    views = int(c.get("views") or 0)
    s = 1.0 * min(len(hits), 4) * 0.35 + ch_bonus * 0.3 + (0.5 if (roster_hit or chl_hit) else -0.4)
    s += min(views, 500000) / 500000.0 * 0.5
    s -= 0.5 * min(len(bad), 4)
    if views < 2000:
        s -= 0.6
    if c.get("id") in prof["denied_sources"]:
        s -= 1.0
    return s, hits


def discover(limit: int = 3, use_channels: bool = True, dry: bool = False) -> dict:
    hist = read_history()
    prof = profile(hist)
    seen = known_ids()
    queries = build_queries(prof)
    cands: list[dict] = []
    # 1) Proven creators: channel tabs + their own clip/highlight mirrors.
    pos_channels = sorted([(c, s) for c, s in prof["channels"].items() if s > 0], key=lambda kv: -kv[1])
    roster = prof.get("roster") or []
    if use_channels:
        for ch, weight in pos_channels[:5]:
            for v in channel_videos(ch, limit=20):
                v["via"] = f"channel {ch}"
                cands.append(v)
        # the creators we track, even without approvals yet
        for nm in roster:
            if any(nm.lower() == ch.lower() for ch, _ in pos_channels):
                continue
            for v in channel_videos(nm, limit=12):
                v["via"] = f"channel {nm}"
                cands.append(v)
    # 2) Topic leads from the user's history, scoped to the roster + proven
    #    creators' clip channels ("xQc Clips", "Jermoments", "Asmongold Clips"...).
    creators = [c for c, _ in pos_channels][:4] + [r for r in roster if r not in {c for c, _ in pos_channels}][:4]
    clip_channels = sorted({str(c.get("channel") or "") for c in hist
                            if any(k in str(c.get("channel") or "").lower()
                                   for k in ("clips", "highlights", "moments", "2ndjerma", "jermoments"))
                            and c.get("status") == "approved"})
    clip_channels = [c for c in clip_channels if c]
    for creator in creators[:5]:
        ck = re.sub(r"[^a-z0-9]", "", creator.lower())[:10]
        for q in queries[:3]:
            if creator.lower() in q.lower():
                continue
            for v in search_youtube(f"{creator} {q}", limit=10):
                # keep results from the creator themself (or their clip channels)
                if ck and ck not in re.sub(r"[^a-z0-9]", "", str(v.get("channel") or "").lower()) \
                        and not any(k in str(v.get("channel") or "").lower() for k in ("clips", "highlights", "moments", "2ndjerma", "jermoments")):
                    continue
                v["via"] = f"search:{creator} {q}"
                cands.append(v)
    for creator in clip_channels[:4]:
        ck = re.sub(r"[^a-z0-9]", "", creator.lower())[:10]
        for q in queries[:2]:
            for v in search_youtube(f"{creator} {q}", limit=6):
                if ck and ck not in re.sub(r"[^a-z0-9]", "", str(v.get("channel") or "").lower()):
                    continue
                v["via"] = f"search:{creator} {q}"
                cands.append(v)
    # 3) Hot uploads from the proven creators' own clip channels (their tabs).
    for ch in clip_channels[:4]:
        for v in channel_videos(ch, limit=15):
            v["via"] = f"channel {ch}"
            cands.append(v)
    # dedupe
    uniq: dict[str, dict] = {}
    for c in cands:
        if c["id"] in seen:
            continue
        uniq.setdefault(c["id"], c)
    # Only a proven creator (or their own clip/highlight channel) counts as "on brand":
    # a random uploader who happens to use the word "slacker" in a title is not.
    roster_l = [r.lower() for r in roster]
    proven = {c.lower() for c, s in pos_channels}
    clip_keys = ("clips", "highlights", "moments", "2ndjerma", "jermoments")
    good = {}
    # clip/highlight channels only count when they mirror a proven creator, not any "X Clips".
    clip_owner_keys: set[str] = {re.sub(r"[^a-z0-9]", "", p)[:8] for p in proven}
    for vid, c in uniq.items():
        ch = str(c.get("channel") or "").lower()
        chnorm = re.sub(r"[^a-z0-9]", "", ch)
        ok = any(rn and rn in ch for rn in roster_l) or any(re.sub(r"[^a-z0-9]", "", p) in chnorm for p in proven)
        if not ok and any(k in ch for k in clip_keys):
            # channel name must carry one of the proven creator names ("Jermoments", "xQc Clips")
            ok = any(k[:5] and k[:5] in chnorm for k in clip_owner_keys)
        if ok:
            good[vid] = c
    uniq = good
    scored = []
    for c in uniq.values():
        s, hits = score_candidate(c, prof)
        if s <= 0:
            continue
        scored.append((s, c, hits))
    scored.sort(key=lambda x: -x[0])
    # do not queue more than one video per channel per run
    picked: list[dict] = []
    used_ch: set[str] = set()
    for _, c, _ in scored:
        ch = str(c.get("channel") or "").lower()
        if ch in used_ch:
            continue
        used_ch.add(ch)
        picked.append(c)
        if len(picked) >= limit:
            break
    out = {"profile": {k: (sorted(v) if isinstance(v, set) else v) for k, v in prof.items()
                       if k != "liked_words" and k != "denied_words"},
           "top_liked": sorted(prof["liked_words"].items(), key=lambda kv: -kv[1])[:12],
           "top_denied": sorted(prof["denied_words"].items(), key=lambda kv: -kv[1])[:12],
           "top_channels": sorted(prof["channels"].items(), key=lambda kv: -kv[1])[:8],
           "queries": queries[:6], "candidates": len(uniq), "picked": picked}
    if dry:
        return out
    import paste_window as pw
    if picked:
        opts = {"game": "gaming", "clips": 4, "clip_length": 26, "layout": "blur", "quality": "high"}
        msg = pw.enqueue_urls([c["url"] for c in picked], opts)
        out["enqueued"] = msg
        st = _load(STATE, {})
        st["queued"] = sorted(set(st.get("queued", [])) | {c["id"] for c in picked})
        st["last_run"] = time.strftime("%Y-%m-%d %H:%M:%S")
        st["last_picked"] = [{"id": c["id"], "title": c["title"], "via": c.get("via")} for c in picked]
        _save(STATE, st)
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Discover videos from the user's own approval history")
    ap.add_argument("--limit", type=int, default=3)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-channels", action="store_true")
    args = ap.parse_args(argv)
    res = discover(limit=args.limit, use_channels=not args.no_channels, dry=args.dry_run)
    print("profile:", json.dumps(res["profile"], ensure_ascii=False))
    print("top liked words:", res["top_liked"])
    print("top denied words:", res["top_denied"])
    print("queries:", res["queries"])
    print(f"candidates: {res['candidates']}")
    for c in res["picked"]:
        print(f"  PICK [{c.get('via')}] {c['title'][:70]} — {c.get('channel')} ({c.get('views')} views)")
    if res.get("enqueued"):
        print(res["enqueued"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
