#!/usr/bin/env python3
"""oauth_new_token.py - mint a second YouTube upload token (new Google project).

Why: one Google Cloud project gets 10,000 quota units/day and every upload
costs 1,600 units, so a single project can only do 6 uploads/day. Giving the
Shorts pipeline its own project token doubles the channel's daily capacity
(5 Shorts on project B + 5 long videos on project A).

Usage:
    python oauth_new_token.py path\\to\\client_secret.json

It opens the Google consent page, captures the callback on localhost:8090,
and prints a base64 blob. Add that blob as the repository secret
SHORTS_TOKEN_JSON (Settings -> Secrets and variables -> Actions).

Console steps to get client_secret.json:
    1. https://console.cloud.google.com/projectcreate  -> new project
    2. APIs & Services -> Library -> enable "YouTube Data API v3"
    3. OAuth consent screen -> External -> fill app name + your email
       -> add your Google account as a Test user
    4. Credentials -> Create credentials -> OAuth client ID
       -> Application type: Desktop app -> Download JSON
"""
import base64
import json
import sys
from pathlib import Path

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]
PORT = 8090


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    secret = Path(sys.argv[1])
    if not secret.exists():
        sys.exit(f"client_secret file not found: {secret}")

    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    creds = flow.run_local_server(
        port=PORT,
        access_type="offline",
        prompt="consent",
        authorization_prompt_message="Open this URL to authorize the channel:\n{url}",
        success_message="Authorized. You can close this tab and return to the terminal.",
    )
    if not creds.refresh_token:
        sys.exit("No refresh_token returned. Revoke the app's access and retry.")

    payload = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": creds.scopes,
        # Expired marker: forces a refresh from the stored refresh_token on
        # first use, instead of relying on a stale access token.
        "expiry": "2000-01-01T00:00:00Z",
    }
    raw = json.dumps(payload, indent=2).encode()
    blob = base64.b64encode(raw).decode()
    out = Path(__file__).parent / "shorts_token.json"
    out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("\nSaved:", out)
    print("\nAdd as the repository secret SHORTS_TOKEN_JSON:")
    b64 = Path(str(out) + ".b64")
    b64.write_text(blob, encoding="utf-8")
    print(f'  Get-Content "{b64}" | gh secret set SHORTS_TOKEN_JSON --repo NO-NAME7861/MotionDraftStudio')
    print(f'  Get-Content "{b64}" | gh secret set SHORTS_TOKEN_JSON --repo NO-NAME7861/ahsin-ikhlaq')


if __name__ == "__main__":
    main()
