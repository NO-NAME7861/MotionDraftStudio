#!/usr/bin/env python3
"""trend_check.py - pull real YouTube trend data for the anime niche."""
import json
import sys
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

creds = Credentials.from_authorized_user_info(json.load(open("token.json")))
yt = build("youtube", "v3", credentials=creds, cache_discovery=False)


def show(label, items, key="title"):
    print(f"=== {label} ===")
    for v in items:
        s = v.get("snippet", v)
        st = v.get("statistics", {})
        views = int(st.get("viewCount", 0) or 0)
        when = s.get("publishedAt", s.get("publishedAt", ""))[:10]
        title = s.get("title", "")[:95]
        print(f"{views:>13,} | {when} | {title}")
    print()


# 1) Trending anime videos (US)
try:
    r = yt.videos().list(
        part="snippet,statistics", chart="mostPopular",
        videoCategoryId="24", regionCode="US", maxResults=15,
    ).execute()
    show("TRENDING ANIME (US mostPopular cat24)", r.get("items", []))
except Exception as e:
    print("trending failed:", e)

# 2) Recent viral LONG anime videos (last 10 days)
after = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
def recent_viral(q, duration="long", n=8):
    """order=date (allowed), then rank client-side by views."""
    r2 = yt.search().list(
        part="snippet", q=q, order="date", publishedAfter=after,
        videoDuration=duration, maxResults=n,
    ).execute()
    ids = [v["id"]["videoId"] for v in r2.get("items", []) if v["id"].get("videoId")]
    if not ids:
        return []
    d = yt.videos().list(part="snippet,statistics", id=",".join(ids)).execute()
    items = d.get("items", [])
    items.sort(key=lambda v: int(v.get("statistics", {}).get("viewCount", 0) or 0), reverse=True)
    return items


for q in ["anime recap full story", "anime explained hindi", "manhwa story animated"]:
    try:
        show(f"RECENT VIRAL LONG ({q}, last 10d)", recent_viral(q, "long"))
    except Exception as e:
        print("search failed:", q, e)

# 3) Recent viral SHORTS anime (last 10 days)
try:
    show("RECENT VIRAL SHORTS (anime, last 10d)", recent_viral("anime shorts story", "short"))
except Exception as e:
    print("shorts search failed:", e)

# 4) Our own channel: what actually got views
try:
    r4 = yt.search().list(
        part="snippet", forMine=True, order="viewCount", maxResults=20,
        type="video",
    ).execute()
    items = []
    ids = [v["id"]["videoId"] for v in r4.get("items", [])]
    if ids:
        d = yt.videos().list(part="snippet,statistics", id=",".join(ids)).execute()
        items = d.get("items", [])
    show("OUR CHANNEL (best first)", items)
except Exception as e:
    print("channel pull failed:", e)
