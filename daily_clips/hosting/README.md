# Hosted auto-upload (free)

PC = clipping/rendering (ffmpeg, amf). Host = upload only, via the YouTube Data API.

## Why not fully free cloud rendering?
YouTube `videos.insert` only accepts ~6-100 uploads/day on the default Google Cloud
quota (10,000 units/day shared; each upload costs 1,600 units at roughly ~6/day).
A quota audit (free, request in Cloud console → APIs & Services → Quotas → YouTube
Data API) raises this to 100+/day; a single 2-minute 1080p Short is ~8–20 MB.

## Option A — GitHub Actions (recommended, $0)
1. Create a **private** repo (e.g. `crit-and-quip-pipeline`).
2. Do the one-time YouTube OAuth setup on this PC (from `daily_clips/yt_api_upload.py` docstring):
   enable YouTube Data API v3, OAuth consent (External + test user + **Publish app**),
   Desktop client JSON → `daily_clips/appdata/yt_client_secret.json`, then
   `python daily_clips/yt_api_upload.py --auth` → `daily_clips/appdata/yt_token.json`.
3. Repo → Settings → Secrets and variables → Actions → add `YT_CLIENT_SECRET` and `YT_TOKEN`
   (paste file contents). Never commit the files.
4. Copy `upload.yml` to `.github/workflows/upload.yml` in the repo and push.
5. Approved clips: `daily_clips/appdata/Posts/*.json` reference the rendered mp4s.
   For the hosted job to reach the files, either
   - keep clips inside the repo (private repo = 1 GB free; `git add` the mp4s), or
   - use Cloudflare R2 free tier (10 GB storage + 1M operations/month, no egress fees):
     `rclone copy` each clip to `r2:critquip/inbox/` and have the workflow download it
     before the upload step (`rclone sync r2:critquip/inbox daily_clips/appdata/Posts/..`).
   GitHub Actions gives 2,000 free minutes/month on private repos — ~720 runs at 1 min.

## Option B — any $0 VM
Oracle Always Free / a home PC / a free runner: `pip install -r requirements.txt`,
set `CQ_YT_CLIENT` / `CQ_YT_TOKEN`, then cron:

    0 */3 * * * cd /path/crit-and-quip && python daily_clips/build_uploads.py --all && python daily_clips/yt_api_upload.py --from-manifest daily_clips/appdata/pending_uploads.json

## Checks before anything posts
- `compliance.py` gate: `blocked` clips are never uploaded; `review` (all-rights-reserved
  sources) upload **Unlisted** and need a manual "Make public" (Studio does this).
- `uploads.json` + `clip_id` (sha1 of the mp4) prevent double posting.
- `upload_state.json` daily cap (default 20) is respected by the PC uploader; the
  Actions workflow caps by manifest size + YouTube quota.
- Remember your content rules: no AI dubs by default; original audio only; keep
  excerpts ≤40 s with a source credit in the description (the clearance gate appends it).
