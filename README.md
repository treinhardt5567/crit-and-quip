# Crit & Quip — clip factory

Tools for the **Crit & Quip** YouTube channel (`https://www.youtube.com/@critandquip`):
a high-energy gameplay clipper + a daily-clips queue with an approval window that starts with the PC.

**Privacy Policy:** [`docs/PRIVACY.md`](docs/PRIVACY.md) · **Terms of Service:** [`docs/TERMS.md`](docs/TERMS.md)

**Audio rule:** every clip uses the **original source audio** only, optionally mixed with a real
human voiceover (`--voiceover`). No synthetic/TTS voices are ever generated.
**Rights rule:** only queue footage you own (your OBS recordings) or are allowed to clip/repost.
Clipping streamers' VODs can be claimed/struck by YouTube — approve and post at your own discretion.

```
crit-and-quip/
  clipper.py              the clipper (video -> vertical 1080x1920 Shorts/Reels)
  daily_clips/            queue daemon + paste window + Startup entry
    paste_window.py       local web app (http://127.0.0.1:8765) — the "paste window"
    queue_daemon.py       background worker: queue -> fetch -> render -> Pending approval
    yt_fetch.py           downloads a YouTube video + captions for a queued link
    launch_daily_clips.pyw  what the Startup shortcut runs (starts server + opens the window)
    start_daily_clips.bat   double-click to start manually
    web/index.html        the window's UI
    appdata/              queue/, working/, Pending approval/, Output/, logs/, state.json
  demo/                   synthetic demo recording + captions for testing
  output/                 direct clipper.py runs
```

---

## 1. The clipper (`clipper.py`)

```powershell
# one recording, 3 clips
python crit-and-quip\clipper.py videos\recording.mp4 --game overwatch --clips 3

# whole folder, with captions/transcript for karaoke captions + keyword scoring
python crit-and-quip\clipper.py VODs\ --transcript captions.srt --clips 4

# preview choices without rendering
python crit-and-quip\clipper.py videos\recording.mp4 --transcript caps.json --clips 4 --list

# own hook text instead of the auto-picked one, fast draft render
python crit-and-quip\clipper.py rec.mp4 --hook "WAIT FOR IT..." --quality draft

# real human voiceover mixed in (never AI TTS)
python crit-and-quip\clipper.py rec.mp4 --voiceover my_mic.wav
```

What it does per recording:

1. **Finds real moments, not random windows.** Loudness peaks are centred ~38% into the clip
   (context before, payoff after), so clips don't start on a quiet intro. Transcript keywords
   ("no way", "clutch", "cooked", "it died", "oh my god"…) drive selection when commentary is
   flat; loud-but-empty windows are skipped when a transcript is available. Casual words
   ("what", "wait", "boss") only count as exclamations.
2. **Captions.** Auto-discovers `<video>.srt/.vtt/.json/.captions.json/.transcript.json`
   (or pass `--transcript`). Long/run-on lines (YouTube auto captions) are split into
   spoken-length chunks, balanced so lines don't end up 3 words vs 1. Burned-in captions are
   karaoke-style (`Impact`, white → yellow word sweep) with a slight dark band behind them.
   Mild profanity is softened by default (`--keep-profanity` disables).
3. **Auto hook.** Picks 1–2 punchy caption lines (e.g. `WAIT FOR IT... / DOES THAT MEAN IT'S GOOD`)
   and shows them big and animated at the top for `--hook-seconds` (2.4 s). `--no-hook` or
   `--hook "TEXT"` override it. With no transcript, a hook is only added if you pass `--hook`.
4. **Branding.** `@critandquip` / **CRIT & QUIP** outro card on a frozen final frame
   (`--no-outro` disables), light fades in/out, 9:16 layout (`--layout blur` fills the sides
   with blurred gameplay; `--layout crop` centre-crops).
5. **Audio.** Original audio → gentle compressor ("game punch") → EBU R128 loudness (-14 LUFS,
   -1.5 dBTP) → limiter. `--no-audio-punch` = loudness only.
6. **Outputs** in `output/<video>_<stamp>/`:
   - `clips/NN_name.mp4` (1080x1920, default 60 fps, `--quality high|draft`)
   - `clips/NN_name.srt` (plain caption text, if any)
   - `manifest.json` — per-clip timings, score, keywords, hook, title ideas, description, hashtags
   - `review.md` — a checklist table to watch/keep/delete
   - `uploads.csv` — Title / Description / Tags / Shorts / Made-for-kids / Visibility for
     YouTube Studio bulk upload (drop the clips into the uploader, paste the sheet)

Useful flags: `--game overwatch|runescape|gtav|minecraft|gaming`, `--clips`, `--clip-length`,
`--min-clip-length`, `--min-gap`, `--fps`, `--font`, `--encoder auto|amf|x264`,
`--no-captions`, `--no-caption-bar`, `--auto-transcribe` (tries local faster-whisper if installed).

---

## 2. Daily clips — queue + paste window + approvals

### How it runs

Two pieces, both started at logon by the Startup shortcut **Crit and Quip - Daily Clips**:

- `paste_window.py` — the local window at **http://127.0.0.1:8765** (opens in your browser).
  It also watches the daemon and restarts it if it died.
- `queue_daemon.py` — the worker. Sleeps until something is in the queue.

Shortcuts installed:
- `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Crit and Quip - Daily Clips.lnk` (starts at logon, runs hidden)
- Desktop `Crit and Quip Daily Clips.lnk` (open the window any time)
- `daily_clips\start_daily_clips.bat` (same thing from a command line)

Logs: `daily_clips\appdata\logs\daemon.log`, `server.log`, `paste_window.log`.

### The paste window

- **Add to queue** — paste one or many YouTube links (one per line) or press
  *Queue a local recording…* for an OBS capture. Pick game / clips per video / clip length /
  layout first; those settings travel with the job. Optional hook override.
- Queue list shows what is queued / rendering / waiting out a retry; queued items can be removed.
- **Pending approval** — every rendered clip appears here with a 9:16 thumbnail (click to play),
  auto title (editable, plus alternative ideas), description/hashtags, hook preview.
  - **✓ Approve** — the clip becomes ready to post. The first approval of the day claims
    **today's clip** (shown at the top) and becomes **evergreen** (it can be reused on a day
    with nothing new approved). A second approval the same day is scheduled for the next free
    day automatically.
  - **✕ Deny** — discard.
  - **Open folder** — opens the clip's output folder.
- **Daily schedule** lists upcoming days with their primary clip + backups.

### Work from anywhere (free)

The board server binds to `127.0.0.1` by default. Two free ways to reach it away from the PC:

1. **Cloudflare quick tunnel (no account)** — run `daily_clips\tunnel.bat` (or
   `cloudflared tunnel --url http://127.0.0.1:8765`). It prints a public
   `https://<random>.trycloudflare.com` URL; add `?token=<your token>` (the same token the
   Desktop shortcut uses, stored in `appdata\access.json`). The URL changes every run.
   The token is still required, so a leaked URL alone can't approve/deny anything.
2. **Stable free hostname** — create a free Cloudflare account, then
   `cloudflared tunnel --hostname board.example.com --url http://127.0.0.1:8765` with a
   named tunnel; the URL stops changing.

Either way the PC must stay on (it does the clipping/rendering); uploads can already run
in the cloud via the GitHub Actions runner (see *Auto-upload*). LAN-only alternative:
start the server with `--host 0.0.0.0` and use the PC's LAN IP from your phone.

### Queue folder conventions (`appdata\queue\`)

Anything you drop there is picked up within ~5 seconds:

| File | Meaning |
|---|---|
| `something.url` / `something.txt` | YouTube link(s), one per line (`#` comments ok) |
| `something.path` | one line: path to a local video (the window writes this) |
| `something.mp4` (etc.) | a copied local video |
| `something.json` | optional settings sidecar for the job: `{"game":"overwatch","clips":4,"clip_length":28,"layout":"blur","quality":"high","hook":null,"transcript":"C:\\path\\caps.json"}` |

YouTube links are fetched with `yt_fetch.py` (yt-dlp + node runtime; captions from the human
`en-US` track if present, else the auto `en` track). Downloads live in `..\videos\<id>.mp4`
with `<id>.captions.json` and `<id>.meta.json`. If YouTube throttles the IP (429 / "confirm
you're not a bot") the job goes back to the queue and retries with backoff (7 min, 14 min, …
up to 6 h).

Finished jobs: `appdata\Pending approval\<job>_<stamp>.json` (clip list the window shows) and
`appdata\Output\<job>_<stamp>\_fetch\<video>_<stamp>\...` (the clipper output: clips, manifest,
review.md, uploads.csv).

### Posting (manual, by design)

1. Open the window → approve the clip you want for today.
2. Click **Open folder** → upload `clips\NN_*.mp4` to YouTube Shorts (vertical, <3 min) and
   the same file to Facebook Reels.
3. Copy title + description from the card or from `uploads.csv` (bulk uploader).
4. Keep the same handle `@critandquip` everywhere.

### Pause / stop

- **Pause queue** in the window stops new jobs from starting (current job finishes).
- Fully stop: `appdata\state.json` → set `"stop_requested": true` (the daemon exits on its next
  loop) and close the window process; remove that key before starting again.

## Crit & Quip Studio (standalone hub)

`studio/studio_server.py` serves **http://127.0.0.1:8770/** — the channel's own studio
(separate from the Space RS Dev Office). Launch it from the **Crit and Quip Studio**
desktop shortcut (or `pythonw studio/launch_studio.pyw`); the server also starts the
approval board headless if it isn't running.

- **Find** — paste links / pick a local recording, set game, clip count, length, layout; queue it.
- **Refine** — the clip desk on the floor plan opens the approval board (8765). Clips are
  shown one at a time, ranked by your approval history; Approve/Deny dismisses the card and
  autoplays the next suggestion. Deny opens a **Why?** box; the reason is stored on the clip
  and trains future ranking/detection (`appdata/logs/deny_reasons.jsonl`).
- **Publish** — today's clip, the daily schedule (first approval of the day = today +
  evergreen, later approvals roll to the next free day), recent renders, copy buttons
  and upload folder.
- Clips are cut to **one idea**: starts snap to the sentence leading into the payoff and end
  shortly after that sentence lands. Renders use the fastest working hardware H.264 encoder
  (NVENC / AMF / QSV, probed once and cached in `.encoder_cache.json`).

### Discovery (no API key needed)

`daily_clips/playlist_scan.py` finds new source videos for the queue:

- **Playlist** (optional): paste any playlist URL in Studio → it is scanned once a day and
  whenever the queue is empty; new videos get queued automatically.
- **Creator roster** (gaming niche): xQc, MoistCr1TiKaL (penguinz0), Asmongold, Jerma985,
  DSPGaming. Each channel's public YouTube RSS feed is polled (channel ids live in
  `appdata/channels.json`), filtered by minimum views, capped per day, and queued.
- For longform picks the description is saved to `videos/<id>.meta.json` and passed to
  the clipper, which summarizes it into on-topic title ideas.

### Titles (accurate, auto-generated)

`clipper.title_ideas()` builds titles from what is actually **said** in the clip:
the clipper passes the clip's real transcript sentences (`clip_transcript_lines`,
de-overlapped rolling captions, only complete sentences) plus the source video title and
its cleaned description. The lead idea is `"<real line> — <source video title>"` (so it
always says which video it's from), then variations, then the plain source title, then a
one-line summary from the description. Generic "Wait for it... / POV:" hooks, random
keyword lists ("· about: word, word") and zero-width caption junk are no longer used.

- `python refresh_titles.py` — dry run; `--apply` rewrites titles + `title_ideas` on all
  pending clips (keeps titles you typed: `title_source == "user"`, `--include-approved`
  also refreshes approved ones). Leave the board/daemon running; it rereads the JSONs.
- `refresh_titles.py` fields added per clip: `title_ideas`, `prev_title`, `re_titled_at`,
  `title_source: "auto"`.

If YouTube blocks downloads ("Sign in to confirm you're not a bot"), yt-dlp needs
browser cookies (`yt_fetch.py` already tries Chrome/Edge profiles) or you can run
`python export_cookies.py` after exporting cookies to `appdata/cookies.txt`.

**Private playlists** (e.g. the "Lolcows" playlist) can only be listed by a signed-in
account: anonymous yt-dlp says "playlist does not exist", and this machine's browser
cookie DB can't be decrypted by yt-dlp (DPAPI). Export YouTube cookies from a signed-in
Edge/Chrome (e.g. the "Get cookies.txt LOCALLY" extension) to `appdata\cookies.txt`
(needs the `SID`/`__Secure-*PSID` cookies), then re-enable that playlist entry in
`appdata\playlist.json` (`"enabled": true`).

**Social posts**: approved clips get per-platform captions (YouTube, TikTok, X, Instagram,
Facebook) under `appdata\Posts\`; the Studio's Social media panel shows the drafts and
copies them per platform. Marking a post as posted only updates the draft status —
auto-posting to Facebook still needs a Meta app/token.

## Auto-upload (headless, hostable)

Two uploaders share the same draft queue (`daily_clips/appdata/Posts`) and the same
`uploads.json` / `upload_state.json` records:

1. **Browser uploader** — `daily_clips/yt_upload.py` (default). Drives the signed-in
   Edge window via the `browse` relay; needs no Google Cloud setup. Good for this PC.
2. **YouTube Data API uploader** — `daily_clips/yt_api_upload.py` (headless). Uses an
   OAuth refresh token + `videos.insert`; no browser needed, so it can run on a free
   host or a scheduled GitHub Actions job. One-time setup:
   - Google Cloud console → enable **YouTube Data API v3**
   - OAuth consent screen → External → add your Google account as a test user →
     **Publish app** (or keep Internal on a Workspace org — otherwise refresh
     tokens expire after 7 days)
   - Credentials → OAuth client ID → **Desktop app** → download the JSON to
     `daily_clips/appdata/yt_client_secret.json`
   - `python daily_clips/yt_api_upload.py --auth` (opens a browser once; saves
     `daily_clips/appdata/yt_token.json` with the refresh token — never commit it)
   - `python daily_clips/yt_api_upload.py --status` / `--next 3` / `--all-pending`
     / `--dry` / `--list` / `--from-manifest daily_clips/appdata/pending_uploads.json`

When configured, the daemon (`upload_tick`) and Studio's **Upload** button prefer
the API uploader and fall back to the browser uploader otherwise. `upload_state.json`
holds the daily counter (default 20/day, `CQ_UPLOAD_PER_DAY` overrides) and the
`last_error` / `last_result` of the last attempt.

**Prep step**: `python daily_clips/build_uploads.py [--all]` scans the draft queue and
writes `daily_clips/appdata/pending_uploads.json` — a self-contained manifest (title,
description, tags, privacy, original clip path, clearance status, content-hash
`clip_id`) that any host can upload from without the draft folder. `--due` (default)
includes posts due today or earlier; `--all` includes future-scheduled ones.

**Free hosting option** (see `daily_clips/hosting/` for a ready-to-use workflow):
GitHub Actions cron job every few hours on a private repo runs the HTML-free
`yt_api_upload.py --from-manifest`, with the clips + `yt_client_secret.json` +
`yt_token.json` supplied as encrypted repo secrets. Rendering still happens on
this PC (ffmpeg); only the upload is offloaded. A YouTube API project's default
quota allows ~6 uploads/day without an audit; request a quota audit in the Cloud
console for more.

## Recent updates (Dec 2026)

### Captions (subtitles) — concise, de-rolled pages
`clipper.py` builds caption pages from YouTube auto-captions, which roll (each cue repeats
part of the previous one) and overlap. `_caption_words()` now de-rolls by matching the
longest leading run of a cue against the recently emitted words (anywhere in the last
~12 words, not only the tail) so repeated phrases are never restated; purely filler cues
(`oh`, `uh`, `um`, ...) are dropped; stutter repeats collapse. `caption_cues()` treats
each de-rolled segment as one phrase page, splits only phrases longer than the cap
(5 words / 26 chars) at a natural break, and merges orphan single words. Karaoke word
timings still highlight as spoken. Typical page: 2–4 words.

### YouTube uploader — visibility radio bug (fixed)
Studio's upload dialog saves the upload as a **Private Draft** unless the Visibility
radio is selected with real mouse events (`pointerdown`…`click`) **and** the angular
model picks it up: a plain `el.click()` sets `aria-checked` on the DOM but the Save
button still stores Private. `yt_upload.upload_post()` now:
- waits for the Visibility step radios, clicks the wanted visibility with mouse events,
  and verifies `aria-checked === "true"`;
- after Save, checks the dialog for "Saved as private" and, if present, re-runs the
  Private → Unlisted → Save dance (with pauses between steps) up to 3 times;
- fails the record (`ok: false`, `draft_state: true`) instead of claiming success.
`yt_upload.delete_draft_rows(titles)` bulk-deletes leftover Draft rows from the Studio
Shorts list (used to clean failed-upload leftovers).

### Titles
- `clipper._clean_source_title` / `title_ideas` reject internal recut stems
  (`recut-<id>-<stamp>`) and bare 11-char ids as titles.
- `queue_daemon` sanitises `eff_title` (recut stem / bare id → fallback to meta title).
- `yt_upload._post_title` strips `<`/`>` and appends `#Shorts` (≤100 chars);
  `_post_desc` strips `<`/`>` (Studio rejects "Angled brackets aren't allowed", which
  used to leave the dialog stuck "Saving..." and the upload as a Draft).

### Queue daemon
- Pause gate at the top of the main loop: while `state.json` has `paused: true`, no
  tick runs (jobs, uploads, auto-publish, recut, discovery); previously the ticks before
  `tick()` kept running while paused.
- `upload_tick` skips records with `removed: true` or an existing live `video_id`.
- `facebook_tick` (every 420 s) mirrors due clips to Facebook Reels via
  `daily_clips/fb_upload.py` once `fb_config.json` holds a Page token
  (`python daily_clips/fb_upload.py --set-token <page_id> <token>`); otherwise it's idle.
- `auto_publish_tick` (every 900 s) promotes unlisted uploads to Public after the
  clearance hold (`signals.load_auto_cfg`, default 2.0 h) via `make_public_video_ids`.
- `removed` records (deleted on the channel) are terminal and never re-uploaded.

### Facebook Reels mirror
`daily_clips/fb_upload.py` — Graph API `video_reels` (start → upload → finish) for due
posts not yet on Facebook; limits 25/day; `--status`, `--next N`, `--dry`, `--browser`,
`--set-token PAGE_ID PAGE_TOKEN`, `--set-privacy public|draft`. Studio's Uploads overview
shows a Facebook card with counts and setup hint (`/api/facebook` on the Studio server).

### Brand kit (`assets/`, `make_brand.py`)
Pixel-art kit — **not yet applied to the YouTube channel** (awaiting approval):
`logo_800.png` / `logo_256.png` (profile), `banner_2560x1440.png` +
`banner_1546x423.png` (channel banner), `watermark_logo.png` (video brand bug, used on
new renders), `wordmark.png` (`@critandquip`).

### Brand renders (Blender) and pipeline hardening — Dec 22

- `_blender/yinyang.py` — Cycles render of the neon pink/green yin-yang (pure-emission tubes,
  white-hot core via LayerWeight ramp, tilted 14° in-plane, dark glass plaque, halo ring) on a
  hand-jittered leaded stained-glass wall with a rose-window medallion. Outputs in `_blender/out/`:
  `yy_profile_800.png` (profile picture), `yy_banner_2560x1440.png` and its centered
  `yy_banner_1546x423.png` safe-area crop (channel banner). Run:
  `blender -b -P _blender/yinyang.py -- [banner|profile] [samples] [scale%]`.
- Rendering is hardware accelerated: Cycles picks AMD HIP (`cycles GPU: HIP ['AMD Radeon RX 7600', ...]`)
  with CUDA/oneAPI fallbacks; `Standard` view transform keeps the neon saturated.
  Light objects have glossy/camera/transmission visibility off so the softboxes don't reflect
  in the glass as bright bars.
- Clip encoding already uses hardware H.264 (`h264_amf` on this machine, cached in `.encoder_cache.json`,
  auto-detected by `clipper.detect_encoder()`).
- `yt_upload._browse()` now uses a `Popen` + temp-file capture with `taskkill /T` on timeout — the old
  `subprocess.run(capture_output=True, timeout=...)` could hang forever joining pipe-reader threads
  when the browse CLI's descendant held the pipe open (this stalled the daemon for 15+ min inside
  `fix_draft_visibility`).

### Cloud / free compute (run when the PC is off)
The pipeline can run unattended on free GitHub Actions (2,000 min/month on private
repos, unlimited on public) via `.github/workflows/cq_cloud.yml`. Each run flips
due Unlisted uploads to Public, uploads approved clips through the YouTube Data API,
and — when nothing is due — clips the next unseen playlist video.

One-time setup:
1. **GitHub**: `gh auth login` (or create a PAT with `repo` + `workflow`), then
   `gh repo create crit-and-quip --public --source=. --push` from this folder.
2. **Google Cloud (free)**: create a project, enable YouTube Data API v3, OAuth
   consent screen (External, add your own account as a test user), then an OAuth
   client ID (Desktop app). Download the JSON to
   `daily_clips/appdata/yt_client_secret.json`.
3. `python daily_clips/yt_api_upload.py --auth` (one browser sign-in) writes
   `daily_clips/appdata/yt_token.json`.
4. Add repo secrets: `CQ_YT_CLIENT_JSON` (contents of client JSON) and
   `CQ_YT_TOKEN_JSON` (contents of yt_token.json). The workflow writes them back
   to the files on each run, and commits the updated state JSON.
5. (Optional) set repo variable `CQ_MAX_UPLOADS_PER_RUN` (default 1; the Data API
   default quota is ~10,000 units/day ≈ 6 uploads/day — request a quota bump in
   Google Cloud if you need more).

The local PC keeps its board + browser uploader; the cloud runner shares the same
appdata JSON so the board stays in sync after `git pull`. For a real 24/7 VPS
(Edge + browse relay), Kamatera's 30-day trial signup link from the tool search is
the recommended VPS option; Oracle Cloud Always Free (ARM) is the free alternative
(requires a card on file).
