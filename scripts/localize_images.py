#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["requests"]
# ///
"""
localize_images.py - host the pictures a post links to from other sites on your own Cloudinary.

Posts written in the CMS sometimes end up with pictures that still point at another
website (for example a Flickr link pasted into the editor). This script finds those
pictures in the post text, asks Cloudinary to fetch each one, stores it in your
account, and swaps the post's link for the Cloudinary one. The site then serves your
own copy, and the first picture becomes the post's cover tile.

How it behaves:
- Looks at the text of each post (Markdown images and <img> tags). The front matter is
  never touched. Pictures already on Cloudinary, and non-web links, are left alone.
- Each picture is stored as <folder>/<post date>-<12 characters of a hash of its address>.
  Uploads use overwrite=false, so running it again never duplicates or replaces anything.
- A picture that can't be fetched keeps its original link and is listed under ERRORS.
- One failing picture or post never stops the run.
- Writes results-log-{timestamp}.txt in the current folder on every run, and prints its path.

Setup: set CLOUDINARY_URL=cloudinary://<api_key>:<api_secret>@<cloud_name> in the
environment (never commit it). In GitHub Actions it comes from a repository secret.

Usage:
    uv run scripts/localize_images.py --dry-run
    uv run scripts/localize_images.py
    uv run scripts/localize_images.py --files glosse-me/_posts/2026-12-02-my-post.md
    uv run scripts/localize_images.py --site glosse-me --folder tumblr/posts
"""

import argparse
import hashlib
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import requests

USER_AGENT = "localize-images/1.0 (personal blog)"
MD_IMAGE = re.compile(r'!\[[^\]]*\]\(\s*<?(https?://[^)\s>]+)>?(?:\s+"[^"]*")?\s*\)')
HTML_IMAGE = re.compile(r'<img\b[^>]*?\bsrc\s*=\s*["\'](https?://[^"\']+)["\']', re.I)
DATE_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})-")


def split_post(text: str) -> tuple[str, str]:
    """(front matter block including its --- lines, body). No front matter -> ('', text)."""
    m = re.match(r"(---\s*\n.*?\n---[ \t]*\n?)", text, re.S)
    return (m.group(1), text[m.end():]) if m else ("", text)


def outside_images(body: str, cloud: str) -> list[str]:
    """Picture addresses in the body that are not already on this Cloudinary account."""
    found = []
    for rx in (MD_IMAGE, HTML_IMAGE):
        for url in rx.findall(body):
            host = urlparse(url).netloc.lower()
            if host == "res.cloudinary.com" and f"/{cloud}/" in url:
                continue
            if url not in found:
                found.append(url)
    return found


def parse_cloudinary_url(url: str):
    p = urlparse(url)
    if p.scheme != "cloudinary" or not (p.username and p.password and p.hostname):
        raise ValueError("CLOUDINARY_URL must look like cloudinary://key:secret@cloud_name")
    return p.username, p.password, p.hostname


def upload(remote_url: str, public_id: str, folder: str, creds) -> dict:
    import hashlib as _h
    key, secret, cloud = creds
    params = {
        "asset_folder": folder,
        "overwrite": "false",
        "public_id": public_id,
        "timestamp": str(int(time.time())),
    }
    to_sign = "&".join(f"{k}={params[k]}" for k in sorted(params))
    sig = _h.sha1((to_sign + secret).encode()).hexdigest()
    data = {**params, "api_key": key, "signature": sig, "file": remote_url}
    resp = None
    for attempt in range(4):
        resp = requests.post(
            f"https://api.cloudinary.com/v1_1/{cloud}/image/upload", data=data,
            headers={"User-Agent": USER_AGENT}, timeout=90,
        )
        if resp.status_code in (429, 500, 502, 503, 504):
            time.sleep(4 * (2 ** attempt))
            data["timestamp"] = str(int(time.time()))  # re-sign with a fresh timestamp
            params["timestamp"] = data["timestamp"]
            to_sign = "&".join(f"{k}={params[k]}" for k in sorted(params))
            data["signature"] = _h.sha1((to_sign + secret).encode()).hexdigest()
            continue
        break
    if resp.status_code != 200:
        try:
            msg = resp.json().get("error", {}).get("message", resp.text[:200])
        except ValueError:
            msg = resp.text[:200]
        raise RuntimeError(f"Cloudinary {resp.status_code}: {msg}")
    return resp.json()


def items(rows):
    return "  (none)" if not rows else "\n".join(f"  {a}\n      {b}" for a, b in rows)


def write_log(path, started, finished, args, total, b):
    lines = [
        "localize_images results log",
        "=" * 60,
        f"Run started : {started.strftime('%Y-%m-%d %H:%M:%S')}",
        f"Run finished: {finished.strftime('%Y-%m-%d %H:%M:%S')}  (duration {str(finished - started).split('.')[0]})",
        f"Input       : {'posts given with --files' if args.files else Path(args.site).resolve() / '_posts'}"
        + (" (dry run)" if args.dry_run else ""),
        f"Output      : same post files (pictures stored under {args.folder} on Cloudinary)",
        "",
        "SUMMARY",
        "-" * 60,
        f"  Total posts looked at   : {total}",
        f"  Done this run           : {len(b['written'])}",
        f"  Already done (skipped)  : {len(b['already'])}",
        f"  Skipped on purpose      : {len(b['skipped'])}",
        f"  Errors                  : {len(b['errors'])}",
        "",
        f"SUCCESSFUL: WRITTEN ({len(b['written'])})", items(b["written"]), "",
        f"SUCCESSFUL: SKIPPED, NOTHING TO HOST ({len(b['already'])})", items(b["already"]), "",
        f"SKIPPED ON PURPOSE: NOT A POST FILE ({len(b['skipped'])})", items(b["skipped"]), "",
        f"ERRORS ({len(b['errors'])})", items(b["errors"]), "",
        f"WARNINGS ({len(b['warnings'])})", items(b["warnings"]), "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description="Host pictures that posts link to from other sites on Cloudinary.")
    ap.add_argument("--site", default="glosse-me", help="Jekyll site folder (default glosse-me)")
    ap.add_argument("--files", nargs="*", help="only these post files (default: every post)")
    ap.add_argument("--folder", default="tumblr/posts", help="Cloudinary folder for the copies")
    ap.add_argument("--dry-run", action="store_true", help="list what would be uploaded; change nothing")
    args = ap.parse_args()

    started = datetime.now()
    log_path = Path(f"results-log-{started.strftime('%Y-%m-%d_%H%M%S')}.txt")
    b = {"written": [], "already": [], "skipped": [], "errors": [], "warnings": []}
    total = 0
    try:
        creds = None
        cloud = ""
        cu = os.environ.get("CLOUDINARY_URL", "")
        if cu:
            creds = parse_cloudinary_url(cu)
            cloud = creds[2]
        elif not args.dry_run:
            raise SystemExit("Set CLOUDINARY_URL=cloudinary://key:secret@cloud_name, or use --dry-run.")

        posts_dir = Path(args.site) / "_posts"
        files = [Path(f) for f in args.files] if args.files else sorted(posts_dir.glob("*.md"))
        for path in files:
            if path.suffix != ".md" or not path.is_file():
                b["skipped"].append((str(path), "not an existing .md file"))
                continue
            total += 1
            try:
                text = path.read_text(encoding="utf-8")
                front, body = split_post(text)
                urls = outside_images(body, cloud)
                if not urls:
                    b["already"].append((str(path), "no pictures hosted elsewhere"))
                    continue
                m = DATE_PREFIX.match(path.name)
                stamp = m.group(1) if m else datetime.now().strftime("%Y-%m-%d")
                done = 0
                new_body = body
                for url in urls:
                    pid = f"{args.folder}/{stamp}-{hashlib.sha1(url.encode()).hexdigest()[:12]}"
                    if args.dry_run:
                        b["warnings"].append((str(path), f"dry run: would upload {url} as {pid}"))
                        continue
                    try:
                        res = upload(url, pid, args.folder, creds)
                        new_body = new_body.replace(url, res["secure_url"])
                        done += 1
                    except Exception as e:  # noqa: BLE001 - keep the original link, report it
                        b["errors"].append((f"{path}: {url}", f"{type(e).__name__}: {e}"))
                if done:
                    path.write_text(front + new_body, encoding="utf-8")
                    b["written"].append((str(path), f"{done} of {len(urls)} picture(s) now on Cloudinary"))
            except Exception as e:  # noqa: BLE001 - one bad post never stops the run
                b["errors"].append((str(path), f"{type(e).__name__}: {e}"))
    except SystemExit as e:
        b["errors"].append(("startup", str(e)))
    except Exception as e:  # noqa: BLE001
        b["errors"].append(("unexpected", f"{type(e).__name__}: {e}"))
    finally:
        write_log(log_path, started, datetime.now(), args, total, b)
        print(f"Results log: {log_path.resolve()}")
        print(f"Posts changed {len(b['written'])}, nothing to do {len(b['already'])}, errors {len(b['errors'])}")
    sys.exit(1 if b["errors"] else 0)


if __name__ == "__main__":
    main()
