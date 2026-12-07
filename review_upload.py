"""review_upload.py - unified bot: rate a completed video, then upload it.

Flow:
    1. RATE   - LLM (Gemini via llm_fallback, fallback Pollinations) scores the
               completed video 0-10 (hook strength, story clarity, emotional
               impact, payoff).
    2. REVIEW - if score < REVIEW_MIN_SCORE (env, default 6) -> HELD, not uploaded.
    3. UPLOAD - if score >= REVIEW_MIN_SCORE -> upload to YouTube via the
               matching pipeline's uploader:
                 shorts -> make_gradient_shorts.upload_short
                 longs  -> generate_episode.youtube_upload

Usage:
    python review_upload.py --kind shorts --video shorts-out/GEN123.mp4 --meta shorts-out/GEN123.json
    python review_upload.py --kind longs  --video work/episode_R001.mp4 --meta work/episode_R001.json
"""
import argparse
import json
import os
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
PENDING_DIR = ROOT / "pending_review"
REVIEW_MIN_SCORE = float(os.environ.get("REVIEW_MIN_SCORE", "6"))


def _llm_rate(video_path, meta, kind):
    from llm_fallback import call_gemini, call_pollinations, gemini_available

    title = str(meta.get("title") or meta.get("episode_title") or "Untitled")[:100]
    nar = str(meta.get("narration") or meta.get("text") or "")[:1200]
    sys_p = (
        "You are an experienced YouTube retention editor. Rate this video strictly.\n"
        "Score 0-10 across: hook strength, story clarity, emotional impact, payoff.\n"
        "Return ONLY JSON: {\"score\": <int 0-10>, \"reason\": \"<short reason>\"}"
    )
    usr_p = (
        f"Kind: {kind}\nTitle: {title}\nDuration hint: unknown\n"
        f"Narration: {nar}\nVideo file: {video_path}"
    )
    if gemini_available():
        return call_gemini(sys_p, usr_p, temperature=0.6, max_tokens=600, expect_json=True)
    return call_pollinations(sys_p, usr_p, temperature=0.6, max_tokens=900, expect_json=True)


def rate_and_upload(video_path, meta, kind):
    rating = _llm_rate(video_path, meta, kind) or {}
    try:
        score = float((rating or {}).get("score") or 0)
    except Exception:
        score = 0.0
    print(f"[rate] kind={kind} file={Path(video_path).name} score={score:.1f} reason={str(rating.get('reason') or '')[:120]}")
    if score < REVIEW_MIN_SCORE:
        print(f"[hold] score {score} < {REVIEW_MIN_SCORE} - video held, NOT uploaded")
        return None
    if kind == "shorts":
        import make_gradient_shorts as mgs
        short = {
            "id": str(meta.get("id") or "REVIEW"),
            "title": str(meta.get("title") or "Untitled")[:100],
            "text": str(meta.get("text") or ""),
        }
        return mgs.upload_short(str(video_path), short)
    if kind == "longs":
        import generate_episode as ge
        ep = dict(meta)
        ep.setdefault("id", "REVIEW")
        thumb = PENDING_DIR / f"{ep.get('id') or 'review'}_thumb.png"
        if not thumb.exists():
            thumb = ROOT / "work" / f"episode_{(ep.get('id') or 'review')}.mp4"
        return ge.youtube_upload(ep, str(video_path), str(thumb))
    raise SystemExit("kind must be shorts or longs")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kind", required=True, choices=["shorts", "longs"])
    ap.add_argument("--video", required=True)
    ap.add_argument("--meta", required=True)
    args = ap.parse_args()
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8"))
    vid = rate_and_upload(args.video, meta, args.kind)
    print("[done]", vid or "held")


if __name__ == "__main__":
    main()
