#!/usr/bin/env python3
"""Export YouTube cookies for yt-dlp from a copy of the Chrome profile.

yt-dlp can't decrypt this machine's Chrome cookies directly (DPAPI / app-bound
encryption), so instead we let Chromium (Playwright) read them from a COPY of the
profile and write a Netscape cookies.txt that yt_fetch.py passes to yt-dlp.

Usage: python export_cookies.py [--profile "Profile 1"] [--out appdata/cookies.txt]
"""
from __future__ import annotations

import argparse
import shutil
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_OUT = HERE / "appdata" / "cookies.txt"
CHROME_USER_DATA = Path.home() / "AppData/Local/Google/Chrome/User Data"


def netscape_line(c: dict) -> str:
    domain = c.get("domain", "")
    include = "TRUE" if domain.startswith(".") else "FALSE"
    expires = int(c.get("expires") or 0)
    if expires <= 0:
        expires = 0
    secure = "TRUE" if c.get("secure") else "FALSE"
    return "\t".join([domain, include, c.get("path", "/"), secure, str(expires), c.get("name", ""), c.get("value", "")])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export YouTube cookies to cookies.txt for yt-dlp")
    ap.add_argument("--profile", default="Profile 1")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.gettempdir()) / "cq_cookie_profile"
    if not (tmp / args.profile).exists():
        src = CHROME_USER_DATA / args.profile
        if not src.exists():
            print(f"Chrome profile not found: {src}")
            return 1
        tmp.mkdir(parents=True, exist_ok=True)
        for item in src.iterdir():
            if item.name in ("Cache", "Code Cache", "GPUCache", "DawnCache", "ShaderCache", "GrShaderCache", "Service Worker", "Extensions"):
                continue
            try:
                (shutil.copytree(item, tmp / args.profile / item.name, ignore=shutil.ignore_patterns("LOCK", "Singleton*"))
                 if item.is_dir() else shutil.copy2(item, tmp / args.profile / item.name))
            except Exception:
                pass
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(tmp), headless=True,
            viewport={"width": 1280, "height": 800},
            args=["--no-first-run", f"--profile-directory={args.profile}"])
        try:
            cookies = ctx.cookies(["https://www.youtube.com", "https://accounts.google.com"])
        finally:
            ctx.close()
    keep = [c for c in cookies if "youtube" in c.get("domain", "") or "google" in c.get("domain", "")]
    header = "# Netscape HTTP Cookie File\n# Exported by export_cookies.py for yt-dlp\n"
    out.write_text(header + "\n".join(netscape_line(c) for c in keep) + ("\n" if keep else ""), encoding="utf-8")
    print(f"wrote {len(keep)} cookies -> {out}")
    return 0 if keep else 2


if __name__ == "__main__":
    raise SystemExit(main())
