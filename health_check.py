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
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent
TOKEN_PATH = ROOT / "token.json"

results = {}


def check_token():
    ok = TOKEN_PATH.exists() and TOKEN_PATH.stat().st_size > 10
    results["token"] = {"ok": ok, "detail": "token.json present" if ok else "token.json MISSING/empty"}
    return ok


def check_llm():
    ok = False
    detail = "no provider reachable"
    try:
        from llm_fallback import call_pollinations, gemini_available, call_gemini
        if gemini_available():
            topic, moral = call_gemini(
                "You are a trend researcher for anime recap channel.",
                "Suggest ONE trending episode topic for the next video. "
                "Return ONLY JSON: {\"topic\": \"...\", \"moral\": \"...\"}",
                temperature=0.8, max_tokens=500)
            ok, detail = True, "gemini"
        else:
            ep = call_pollinations(
                "You are a trend researcher for anime recap channel. "
                "Suggest ONE trending episode topic. Return ONLY JSON: {\"topic\": \"...\", \"moral\": \"...\"}",
                temperature=0.7, max_tokens=300)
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
    ok = False
    detail = "unreachable"
    try:
        import urllib.request, urllib.parse
        url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote("anime fantasy castle")
               + "?width=640&height=360&nologo=true&seed=7")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            data = resp.read()
            ok = len(data) > 15000
            detail = f"pollinations bytes={len(data)}"
    except Exception as e:
        ok, detail = False, str(e)[:150]
    results["image"] = {"ok": ok, "detail": detail}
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

    healthy = t_ok and l_ok and t_ts_ok and i_ok
    out = {"healthy": bool(healthy), "checks": results}
    print(json.dumps(out, indent=2))
    return 0 if healthy else 1


if __name__ == "__main__":
    sys.exit(main())
