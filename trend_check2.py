#!/usr/bin/env python3
"""trend_check2.py - debug search params + Pakistan/India trending."""
import json
import sys
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

creds = Credentials.from_authorized_user_info(json.load(open("token.json")))
yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
after = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

# A) which param breaks search?
tests = [
    {"q": "anime recap", "order": "date"},
    {"q": "anime recap", "order": "date", "publishedAfter": after},
    {"q": "anime recap", "order": "date", "publishedAfter": after, "videoDuration": "long"},
    {"q": "anime recap", "order": "date", "videoDuration": "long"},
]
for t in tests:
    try:
        yt.search().list(part="snippet", maxResults=3, **t).execute()
        print("OK  :", json.dumps(t))
    except Exception as e:
        print("FAIL:", json.dumps(t), "->", str(e)[:120])

# B) Pakistan + India trending (what OUR audience watches)
for geo in ["PK", "IN"]:
    try:
        r = yt.videos().list(
            part="snippet,statistics", chart="mostPopular",
            regionCode=geo, maxResults=12,
        ).execute()
        print(f"\n=== TRENDING {geo} (all categories) ===")
        for v in r.get("items", []):
            s = v["snippet"]
            st = v.get("statistics", {})
            print(f"{int(st.get('viewCount',0)):>13,} | {s['publishedAt'][:10]} | {s['title'][:90]}")
    except Exception as e:
        print(geo, "failed:", str(e)[:150])
