#!/usr/bin/env python3
"""trend_check3.py - recent viral long-form anime content (no videoDuration param)."""
import json
import sys
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

creds = Credentials.from_authorized_user_info(json.load(open("token.json")))
yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
after = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")

QUERIES = [
    "anime full story recap",
    "anime recap explained",
    "solo leveling anime recap",
    "manhwa story recap",
    "anime lore explained",
    "re zero anime recap",
]

seen = {}
for q in QUERIES:
    try:
        r = yt.search().list(part="snippet", q=q, order="date", publishedAfter=after, maxResults=10).execute()
        ids = [v["id"]["videoId"] for v in r.get("items", []) if v.get("id", {}).get("videoId")]
        if not ids:
            continue
        d = yt.videos().list(part="snippet,statistics,contentDetails", id=",".join(ids)).execute()
        for v in d.get("items", []):
            seen[v["id"]] = v
    except Exception as e:
        print("fail", q, str(e)[:100])

# keep only long videos (>10 min), rank by views
def mins(iso):
    import re
    m = re.search(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso or "")
    if not m:
        return 0
    return int(m.group(1) or 0) * 60 + int(m.group(2) or 0)

longs = [v for v in seen.values() if mins((v.get("contentDetails") or {}).get("duration")) >= 10]
longs.sort(key=lambda v: int(v["statistics"].get("viewCount", 0) or 0), reverse=True)
print(f"=== RECENT VIRAL LONG ANIME VIDEOS (14d, {len(longs)} found) ===")
for v in longs[:25]:
    s = v["snippet"]
    st = v["statistics"]
    print(f"{int(st.get('viewCount',0)):>12,} | {s['publishedAt'][:10]} | {s['title'][:100]}")
