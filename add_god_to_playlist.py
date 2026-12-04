import sys
sys.stdout.reconfigure(encoding='utf-8')
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube"]
creds = Credentials.from_authorized_user_file(
    r'C:\Users\Park-Edge\Documents\Default Project\youtube-automation\token.json', SCOPES)
yt = build('youtube', 'v3', credentials=creds, cache_discovery=False)

god_pl = 'PLX_9I8rzZeIw'

ch = yt.channels().list(part='contentDetails', mine=True).execute()['items'][0]
uploads = ch['contentDetails']['relatedPlaylists']['uploads']
items = yt.playlistItems().list(part='snippet', playlistId=uploads, maxResults=100).execute()
videos = []
for it in items.get('items') or []:
    vid = it['snippet']['resourceId']['videoId']
    vresp = yt.videos().list(part='snippet,contentDetails,status', id=vid).execute()
    v = (vresp.get('items') or [{}])[0]
    title = (v.get('snippet') or {}).get('title') or it['snippet'].get('title') or '?'
    dur = (v.get('contentDetails') or {}).get('duration', '?')
    priv = (v.get('status') or {}).get('privacyStatus', '?')
    videos.append((vid, title, dur, priv))
    print(f"{vid} | {dur} | {priv} | {title}")

# Add God-Level related videos to the god playlist
god_keywords = ['God Level', 'God-Level', 'Supreme Martial', 'God level', 'God\'s', 'Ascension', 'Free Ascension']
added, skipped = [], []
for vid, title, dur, priv in videos:
    t = title or ''
    if any(k.lower() in t.lower() for k in god_keywords):
        try:
            yt.playlistItems().insert(part='snippet',
                body={"snippet": {"playlistId": god_pl, "resourceId": {"kind": "youtube#video", "videoId": vid}}}).execute()
            added.append((vid, t))
            print("ADDED:", vid, "|", t)
        except Exception as e:
            print("SKIP/FAIL:", vid, "|", t, "|", str(e)[:80])
            skipped.append((vid, t))

print("ADDED_COUNT:", len(added))
print("SKIPPED:", len(skipped))
