"""set_thumbnail.py - attach a custom thumbnail to an uploaded video.

Requires token.json (same OAuth token used for uploads) in the repo root and
the ``youtube`` scope, which the upload token already has.

Usage:
    python set_thumbnail.py --video VIDEO_ID --image path/to/thumb.jpg
    python set_thumbnail.py --video https://youtu.be/VIDEO_ID --image ...
"""
import argparse
import pathlib
import re
import sys

sys.stdout.reconfigure(encoding="utf-8")

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

ROOT = pathlib.Path(__file__).parent
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]


def video_id(value):
    value = value.strip()
    if "youtu.be/" in value:
        return value.split("youtu.be/")[1].split("?")[0]
    if "v=" in value:
        return re.search(r"[?&]v=([\w-]+)", value).group(1)
    return value


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--video", required=True, help="video ID or URL")
    ap.add_argument("--image", required=True, help="thumbnail image path")
    ap.add_argument("--token", default=str(ROOT / "token.json"))
    a = ap.parse_args()

    vid = video_id(a.video)
    img = pathlib.Path(a.image)
    if not img.exists():
        sys.exit(f"image not found: {img}")
    if img.stat().st_size > 2 * 1024 * 1024:
        sys.exit(f"thumbnail too large ({img.stat().st_size} bytes); YouTube max is 2 MB")

    creds = Credentials.from_authorized_user_file(a.token, SCOPES)
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    try:
        yt.thumbnails().set(
            videoId=vid,
            media_body=MediaFileUpload(str(img), mimetype="image/jpeg"),
        ).execute()
    except HttpError as e:
        sys.exit(f"thumbnail set failed: {e}")

    info = yt.videos().list(part="snippet", id=vid).execute()
    title = info["items"][0]["snippet"]["title"] if info.get("items") else "(unknown)"
    print(f"thumbnail set for {vid}: {title}")


if __name__ == "__main__":
    main()
