@echo off
rem Crit & Quip — free "work from anywhere" access to the approval board.
rem
rem Starts a free Cloudflare quick tunnel (no account needed) in front of the
rem local board server and prints the public URL. The board still requires its
rem access token, so the public URL alone can't approve/deny anything.
rem
rem NOTE: quick-tunnel URLs are random and change every time this runs. For a
rem stable free hostname, sign up for a free Cloudflare account and run:
rem   cloudflared tunnel --url http://127.0.0.1:8765   (named tunnel, see README)
rem
rem The board server must already be running (the Desktop launcher starts it).

setlocal
set CF="C:\Program Files (x86)\cloudflared\cloudflared.exe"
if not exist %CF% (
  echo cloudflared not found at %CF% — install it with: winget install Cloudflare.cloudflared
  pause
  exit /b 1
)

echo Starting free Cloudflare tunnel to http://127.0.0.1:8765 ...
echo The public URL appears below (trycloudflare.com). Copy it into your phone/browser.
echo Keep this window open while you want remote access. Ctrl+C to stop.
echo.
%CF% tunnel --no-autoupdate --url http://127.0.0.1:8765 2>&1 | findstr /i "trycloudflare.com"

endlocal
pause