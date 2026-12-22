#!/usr/bin/env python3
"""audience_check.py - when are our viewers active? (YouTube Analytics: views by hour, last 28 days)"""
import json
import sys
from datetime import datetime, timedelta, timezone

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

creds = Credentials.from_authorized_user_info(json.load(open("token.json")))

# --- A) views by hour (last 28 days) - proxy for when audience watches ---
try:
    an = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
    end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    start = (datetime.now(timezone.utc) - timedelta(days=28)).strftime("%Y-%m-%d")
    r = an.reports().query(
        ids="channel==MINE", startDate=start, endDate=end,
        metrics="views", dimensions="hour", sort="-views").execute()
    rows = r.get("rows", [])
    print("=== VIEWS BY HOUR (last 28d, channel tz) ===")
    total = sum(x[1] for x in rows) or 1
    for hour, views in sorted(rows, key=lambda x: int(x[0])):
        bar = "#" * int(40 * views / max(total for _ in [0]) * 24 / 1)
        print(f"{int(hour):>2}:00 | {views:>7,} ({views/total*100:4.1f}%) | {'#' * int(views / max(v for _, v in rows) * 30)}")
except HttpError as e:
    print("hourly query failed:", str(e)[:300])
    rows = []

# --- B) views by day of week ---
try:
    r2 = an.reports().query(
        ids="channel==MINE", startDate=start, endDate=end,
        metrics="views", dimensions="dayOfWeek", sort="dayOfWeek").execute()
    print("\n=== VIEWS BY DAY OF WEEK (0=Sunday) ===")
    for dow, views in r2.get("rows", []):
        print(f"day {dow}: {views:,}")
except HttpError as e:
    print("dow query failed:", str(e)[:200])

# --- C) top countries (audience geo) ---
try:
    r3 = an.reports().query(
        ids="channel==MINE", startDate=start, endDate=end,
        metrics="views", dimensions="country", sort="-views").execute()
    print("\n=== TOP COUNTRIES ===")
    for country, views in r3.get("rows", [])[:6]:
        print(f"{country}: {views:,}")
except HttpError as e:
    print("country query failed:", str(e)[:200])
