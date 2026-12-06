"""Delete broken (static/noise) uploads and keep an audit log.

Usage:
    python delete_videos.py VIDEO_ID [VIDEO_ID ...] --yes

Each successful delete is appended to state/deleted_videos.json with the title,
publish date, duration and view count at deletion time.
"""
import argparse
import json
import pathlib
import sys
from datetime import datetime, timezone

sys.stdout.reconfigure(encoding="utf-8")
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

ROOT = pathlib.Path(__file__).parent
LOG = ROOT / "state" / "deleted_videos.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--yes", action="store_true", help="actually delete (dry run otherwise)")
    ap.add_argument("--reason", default="static TV-noise visuals (pre-fix render)")
    a = ap.parse_args()

    creds = Credentials.from_authorized_user_file(
        str(ROOT / "token.json"),
        ["https://www.googleapis.com/auth/youtube.upload",
         "https://www.googleapis.com/auth/youtube"],
    )
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

    log = {"deleted": []}
    if LOG.exists():
        try:
            log = json.loads(LOG.read_text(encoding="utf-8"))
        except Exception:
            pass

    for vid in a.videos:
        try:
            info = yt.videos().list(part="snippet,contentDetails,statistics", id=vid).execute()
        except HttpError as e:
            print(f"{vid}: lookup failed: {e}")
            continue
        if not info.get("items"):
            print(f"{vid}: not found (already deleted?)")
            continue
        item = info["items"][0]
        snip = item["snippet"]
        rec = {
            "id": vid,
            "title": snip["title"],
            "published": snip["publishedAt"],
            "duration": item["contentDetails"]["duration"],
            "views": int(item["statistics"].get("viewCount", 0)),
            "reason": a.reason,
            "deleted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if not a.yes:
            print(f"DRY RUN would delete {vid}: {snip['title'][:70]} ({rec['duration']}, {rec['views']} views)")
            continue
        try:
            yt.videos().delete(id=vid).execute()
        except HttpError as e:
            print(f"{vid}: delete failed: {e}")
            continue
        log["deleted"].append(rec)
        LOG.parent.mkdir(parents=True, exist_ok=True)
        LOG.write_text(json.dumps(log, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"deleted {vid}: {snip['title'][:70]} ({rec['duration']}, {rec['views']} views)")

    if a.yes:
        print(f"total logged deletions: {len(log['deleted'])}")


if __name__ == "__main__":
    main()
