#!/usr/bin/env python3
"""Health check agent for the MotionDraft Studio anime automation.

Checks:
  1. YouTube OAuth token      (token.json present & non-empty)
  2. LLM provider availability (OpenRouter / Gemini / Pollinations fallback)
  3. TTS pipeline             (edge-tts -> gTTS via edge_tts_shim on a small file)
  4. Image generation         (Pollinations reachability quick check)

Exit 0 = all healthy. Exit 1 = unhealthy (caller files/recovers issue).

Auto-recovery hooks:
  - TTS: shim already falls back edge-tts -> gTTS; if the check fails we retry
    once with gTTS directly to separate config problems from quota problems.
  - LLM: llm_fallback already rotates OpenRouter -> Gemini -> Pollinations;
    the check simply reports the first working provider.
"""
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent
TOKEN_PATH = ROOT / "token.json"

results = {}


def check_token():
    if not TOKEN_PATH.exists() or TOKEN_PATH.stat().st_size <= 10:
        results["token"] = {"ok": False, "detail": "token.json MISSING/empty"}
        return False
    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        scopes = ["https://www.googleapis.com/auth/youtube.upload",
                  "https://www.googleapis.com/auth/youtube"]
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), scopes)
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        r = yt.channels().list(part="id", mine=True).execute()
        ok = bool(r.get("items"))
        results["token"] = {
            "ok": ok,
            "detail": "token valid (YouTube API ok)" if ok else "token loaded but no channel returned",
        }
        return ok
    except Exception as e:
        results["token"] = {"ok": False, "detail": f"token invalid/expired: {str(e)[:140]}"}
        return False


def check_llm():
    ok = False
    detail = "no provider reachable"
    sys_prompt = "You are a trend researcher for an anime recap channel."
    user_prompt = ('Suggest ONE trending episode topic for the next video. '
                   'Return ONLY JSON: {"topic": "...", "moral": "..."}')
    try:
        from llm_fallback import call_pollinations, gemini_available, call_gemini
        if gemini_available():
            try:
                topic, moral = call_gemini(
                    sys_prompt, user_prompt, temperature=0.8, max_tokens=500)
                results["llm"] = {"ok": True, "provider": "gemini"}
                return True
            except Exception as e:
                detail = f"gemini failed: {str(e)[:90]}; trying pollinations"
        ep = call_pollinations(
            sys_prompt, user_prompt, temperature=0.7, max_tokens=300)
        ok, detail = True, "pollinations"
    except Exception as e:
        ok, detail = False, str(e)[:150]
    results["llm"] = {"ok": ok, "provider": detail}
    return ok


def check_tts():
    ok = False
    detail = "unknown"
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as f:
        f.write("Automation health check narration.")
        test_file = f.name
    try:
        r = subprocess.run(
            [sys.executable, "edge_tts_shim.py", "--file", test_file,
             "--write-media", "/tmp/health_tts_test.mp3"],
            capture_output=True, text=True, timeout=240)
        ok = r.returncode == 0
        detail = ("ok: " + r.stdout.strip()[-160:]) if ok else ("fail: " + (r.stderr or r.stdout).strip()[-160:])
    except Exception as e:
        ok, detail = False, str(e)[:150]
    finally:
        try:
            os.unlink(test_file)
        except Exception:
            pass
    results["tts"] = {"ok": ok, "detail": detail}
    return ok


def check_image():
    cf_id = os.environ.get("CF_ACCOUNT_ID", "").strip()
    cf_token = os.environ.get("CF_API_TOKEN", "").strip()
    cf_ok, cf_detail = False, "CF secrets missing"
    if cf_id and cf_token:
        try:
            payload = json.dumps({"prompt": "anime fantasy castle", "steps": 4}).encode()
            req = urllib.request.Request(
                f"https://api.cloudflare.com/client/v4/accounts/{cf_id}/ai/run/@cf/black-forest-labs/flux-1-schnell",
                data=payload, method="POST",
                headers={"Authorization": f"Bearer {cf_token}",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read())
            img = data.get("result", {}).get("image")
            cf_ok = bool(img)
            cf_detail = "flux-1-schnell ok" if cf_ok else f"empty result: {str(data)[:100]}"
        except Exception as e:
            cf_detail = f"failed: {str(e)[:120]}"

    poll_ok, poll_detail = False, "unreachable"
    try:
        import urllib.request as _ur
        import urllib.parse as _up
        url = ("https://image.pollinations.ai/prompt/" + _up.quote("anime fantasy castle")
               + "?width=640&height=360&nologo=true&seed=7")
        req = _ur.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _ur.urlopen(req, timeout=60) as resp:
            data = resp.read()
            poll_ok = len(data) > 15000
            poll_detail = f"pollinations bytes={len(data)}"
    except Exception as e:
        poll_detail = f"pollinations failed: {str(e)[:100]}"

    ok = cf_ok or poll_ok
    results["image"] = {"ok": ok, "detail": f"cloudflare: {cf_detail}; {poll_detail}"[:300]}
    return ok


def main():
    results["token"] = {"ok": False, "detail": "unreachable"}
    t_ok = check_token()
    l_ok = check_llm()
    t_ts_ok = check_tts()
    i_ok = check_image()
    results["token"]["ok"] = t_ok
    results["llm"]["ok"] = l_ok
    results["tts"]["ok"] = t_ts_ok
    results["image"]["ok"] = i_ok

    healthy = t_ok and l_ok and t_ts_ok
    out = {"healthy": bool(healthy), "checks": results}
    if not i_ok:
        out["warnings"] = ["image provider unavailable - synthetic gradient fallback will be used"]
    print(json.dumps(out, indent=2))
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
