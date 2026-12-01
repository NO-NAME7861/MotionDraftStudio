# One-time setup: double upload capacity + reliable LLM

The channel can upload at most **6 videos/day** on one Google Cloud project:
10,000 quota units/day ÷ 1,600 units per upload = 6. To run **5 long videos
and 5 Shorts every day**, the Shorts pipeline needs its own project token.

Everything is already coded: if the repository secret `SHORTS_TOKEN_JSON`
exists, Shorts use it and track quota in a separate bucket. If it does not,
Shorts fall back to `YOUTUBE_TOKEN_JSON` (current behaviour, shared quota).

---

## Part A - free Gemini API key (fixes generation failures)

1. Open https://aistudio.google.com/apikey and sign in.
2. **Create API key** -> copy it.
3. (Optional) Create more keys - the pipeline accepts a comma-separated list
   and rotates keys + models (`gemini-2.5-flash`, `gemini-2.5-flash-lite`).
4. Add the secret to both repositories (PowerShell):

```powershell
gh secret set GEMINI_API_KEY --repo NO-NAME7861/MotionDraftStudio --body "KEY1,KEY2"
gh secret set GEMINI_API_KEY --repo NO-NAME7861/ahsin-ikhlaq --body "KEY1,KEY2"
```

Verify:

```powershell
gh secret list --repo NO-NAME7861/MotionDraftStudio
```

---

## Part B - second Google project for the Shorts token

Do this once per channel (use the Google account that owns that channel).

1. https://console.cloud.google.com/projectcreate -> create a project,
   e.g. `motiondraft-shorts`.
2. Switch to that project -> **APIs & Services -> Library** ->
   search **YouTube Data API v3** -> **Enable**.
3. **APIs & Services -> OAuth consent screen**:
   - User type: **External**
   - App name: `MotionDraft Shorts`, add your email
   - Save and continue through Scopes/Test users (add your Google account)
   - After it is created: **Publish app** (set to *In production*).
     Important: while the app stays in *Testing*, Google expires refresh
     tokens after 7 days and the automation stops weekly.
4. **APIs & Services -> Credentials -> Create credentials ->
   OAuth client ID -> Desktop app** -> Create -> **Download JSON**.
5. Put the downloaded file somewhere, e.g.
   `C:\Users\Park-Edge\Downloads\client_secret_shorts.json`.
6. In this repository folder run:

```powershell
python oauth_new_token.py "C:\Users\Park-Edge\Downloads\client_secret_shorts.json"
```

A browser window opens. Sign in with the channel's Google account, choose the
right Brand Account channel, and allow access. The script saves
`shorts_token.json` and `shorts_token.json.b64`.

7. Add the secret to the repository that owns this channel:

```powershell
Get-Content shorts_token.json.b64 | gh secret set SHORTS_TOKEN_JSON --repo NO-NAME7861/MotionDraftStudio
```

For the other channel run the flow with its own account/project and set the
secret in `NO-NAME7861/ahsin-ikhlaq`.

8. Verify: dispatch the Shorts workflow and look for
   `shorts: using dedicated project token (double quota)` in the log.

---

## After setup

| Pipeline | Project | Uploads/day |
|---|---|---|
| Long videos (daily + series) | main `YOUTUBE_TOKEN_JSON` | up to 5 |
| Shorts | dedicated `SHORTS_TOKEN_JSON` | up to 5 |

The shared quota ledger (`state/quota_ledger.json`) records every upload, so no
pipeline can silently burn another pipeline's quota. If a slot is not
available the workflow skips generation early instead of failing after hours.
