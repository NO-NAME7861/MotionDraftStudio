import pathlib
import sys

sys.stdout.reconfigure(encoding="utf-8")
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

ROOT = pathlib.Path(__file__).parent
creds = Credentials.from_authorized_user_file(
    str(ROOT / "token.json"),
    ["https://www.googleapis.com/auth/youtube.upload",
     "https://www.googleapis.com/auth/youtube"],
)
yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

ch = yt.channels().list(part="contentDetails", mine=True).execute()["items"][0]
uploads = ch["contentDetails"]["relatedPlaylists"]["uploads"]

vids = []
resp = yt.playlistItems().list(part="snippet", playlistId=uploads, maxResults=30).execute()
for it in resp["items"]:
    vids.append((it["snippet"]["resourceId"]["videoId"], it["snippet"]["title"],
                 it["snippet"]["publishedAt"]))

details = {}
ids = [v[0] for v in vids]
for i in range(0, len(ids), 25):
    d = yt.videos().list(part="contentDetails,statistics", id=",".join(ids[i:i + 25])).execute()
    for item in d["items"]:
        details[item["id"]] = item

print(f"{'video':12} {'published':17} {'dur':>9} {'views':>7}  title")
for vid, title, pub in vids:
    d = details.get(vid, {})
    dur = d.get("contentDetails", {}).get("duration", "?")
    views = d.get("statistics", {}).get("viewCount", "?")
    print(f"{vid:12} {pub[:16]:17} {dur:>9} {views:>7}  {title[:70]}")
