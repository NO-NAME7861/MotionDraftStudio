import os
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build

SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube"]
creds = Credentials.from_authorized_user_file(
    r'C:\Users\Park-Edge\Documents\Default Project\youtube-automation\token.json', SCOPES)
yt = build('youtube', 'v3', credentials=creds, cache_discovery=False)

def list_playlists():
    resp = yt.playlists().list(part='snippet', mine=True, maxResults=50).execute()
    return resp.get('items') or []

def create_playlist(title, desc):
    p = yt.playlists().insert(part='snippet,status',
        body={"snippet": {"title": title, "description": desc, "defaultLanguage": "en"},
              "status": {"privacyStatus": "public"}}).execute()
    return p['id']

def add_video(pid, vid):
    try:
        yt.playlistItems().insert(part='snippet',
            body={"snippet": {"playlistId": pid, "resourceId": {"kind": "youtube#video", "videoId": vid}}}).execute()
        print(f"added: {vid}")
        return True
    except Exception as e:
        print(f"add failed {vid}: {e}")
        return False

god_title = "God Level System: Supreme Martial"
genz_title = "GEN-Z Anime Series"

# --- God Level playlist ---
g_pl = None
for p in list_playlists():
    if p['snippet']['title'] == god_title:
        g_pl = p['id']; break
if not g_pl:
    g_pl = create_playlist(god_title, "God Level System: Supreme Martial - anime explainer series. AI-generated visuals and voiceover. One moral in every episode.")
    print("created god playlist:", g_pl)

god_vids = ["hEPrdHiYA0U","Jpl9nIi5dAA","4npoiLyD_z8","zA5rt_5N9j8","y7VCnSXbONw","PB0ptk2B-Po","o8MVxnmVxKc","gRewt-ijAgI"]
for v in god_vids:
    add_video(g_pl, v)

# --- GEN-Z playlist ---
z_pl = None
for p in list_playlists():
    if p['snippet']['title'] == genz_title:
        z_pl = p['id']; break
if not z_pl:
    z_pl = create_playlist(genz_title, "GEN-Z anime series - AI generated anime shorts and long form. Minimum 3 hour long episodes.")
    print("created genz playlist:", z_pl)

print("GOD_PLAYLIST_ID:", g_pl)
print("GENZ_PLAYLIST_ID:", z_pl)
