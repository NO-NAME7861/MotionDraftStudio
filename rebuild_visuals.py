"""Rebuild the visuals of an already-uploaded video, keeping its narration.

YouTube does not allow replacing the video file of an upload, so the only way
to fix a video whose frames were static/noise is to render it again and upload
it as a new video. Re-running the whole pipeline would take 5-6 hours (LLM +
TTS + images); this script downloads the audio track of the live video and
re-renders only the visuals, which takes 20-60 minutes.

Usage:
    python rebuild_visuals.py VIDEO_ID [VIDEO_ID ...]        # rebuild + upload + delete old
    python rebuild_visuals.py VIDEO_ID --no-upload           # render locally only
    python rebuild_visuals.py VIDEO_ID --keep-old            # upload but keep the old video

Every rebuild is logged in state/rebuilt_videos.json.
"""
import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import build_explainer as bx  # noqa: E402  (shared image + render helpers)

from google.oauth2.credentials import Credentials  # noqa: E402
from googleapiclient.discovery import build  # noqa: E402
from googleapiclient.http import MediaFileUpload  # noqa: E402

WORK_ROOT = ROOT / "rebuild-work"
OUT = ROOT / "rebuild-out"
OUT.mkdir(exist_ok=True)
LOG_FILE = ROOT / "state" / "rebuilt_videos.json"

W, H = bx.W, bx.H
SCORE_LIMIT = 20.0

SHOTS = [
    "wide establishing shot of the capital city at dusk, banners and spires",
    "extreme close-up of the lead character's eyes, faint power glow",
    "the protagonist standing alone in a ruined throne room, dust in the light",
    "low-angle hero shot, cape and hair moving in the wind",
    "two rivals facing each other across a rain-soaked stone courtyard",
    "a crowded royal court, nobles whispering behind fans, gold and shadow",
    "night battlefield, embers rising, silhouettes of an army",
    "a hidden underground vault lit by lanterns, stacks of gold and scrolls",
    "the villain on a high balcony, looking down at the city",
    "a quiet kitchen scene, warm lamp light, a humble meal, bittersweet mood",
    "flashback: a burning family estate, smoke and orange firelight",
    "the hero kneeling in the rain, broken sword in hand",
    "a vast library of ancient scrolls, one glowing forbidden book",
    "market street at dawn, merchants, debt ledgers, hidden danger",
    "dramatic duel, blade trails and shattered stone",
    "final wide shot: a lone figure walking away from a burning palace",
]


def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def youtube():
    creds = Credentials.from_authorized_user_file(
        str(bx.TOKEN_PATH),
        ["https://www.googleapis.com/auth/youtube.upload",
         "https://www.googleapis.com/auth/youtube"],
    )
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def art_style(title):
    t = title.lower()
    if any(k in t for k in ("chinese", "cultivat", "xianxia", "sect", "pill", "dao",
                            "monarch", "heaven", "immortal", "warlord", "emperor")):
        return ("chinese animation, xianxia fantasy, cinematic cel art, "
                "dark dramatic tone, highly detailed")
    return "japanese 2D anime style, cinematic cel shading, dark dramatic tone, highly detailed"


def thumb_series(title):
    t = title.lower()
    if "god-level" in t or "god level" in t:
        return "GOD-LEVEL SYSTEM", "#FFB347"
    if "pills" in t:
        return "100 PILLS", "#FFD166"
    if "solo leveling" in t:
        return "SOLO LEVELING", "#8AB4FF"
    if "re:zero" in t:
        return "RE:ZERO", "#7FB3FF"
    if "betrayal" in t or "transmigration" in t:
        return "BETRAYAL", "#FF6B6B"
    if "gen-z" in t or "dandadan" in t or "turbo granny" in t:
        return "GEN-Z ANIME", "#B388FF"
    return "ANIME RECAP", "#FFD166"


def download_audio(vid, work):
    """Download the narration track of the live video with yt-dlp."""
    work.mkdir(parents=True, exist_ok=True)
    mp3 = work / "narration.mp3"
    if mp3.exists() and mp3.stat().st_size > 200_000:
        log("audio already present")
        return mp3
    raw = work / "audio.%(ext)s"
    subprocess.run([sys.executable, "-m", "yt_dlp", "--no-warnings", "-q",
                    "-f", "bestaudio/best", "-o", str(raw),
                    f"https://youtu.be/{vid}"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    src = next(iter(work.glob("audio.*")), None)
    if not src:
        raise RuntimeError("yt-dlp produced no audio file")
    subprocess.run(["ffmpeg", "-y", "-i", str(src), "-vn", "-ar", "48000",
                    "-ac", "2", "-b:a", "192k", str(mp3)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log(f"audio: {bx.media_duration(mp3) / 60:.1f} min")
    return mp3


def fetch_images(work, title, n_images):
    style = art_style(title)
    topic = re.sub(r"\s*[|\-–—]\s*(chinese|japanese|hindi|complete|full).*$", "",
                   title, flags=re.I).strip()[:150]
    seed0 = 1000 + (hash(title) % 900000)
    paths = []
    for i in range(n_images):
        dest = work / f"img_{i:02d}.png"
        if dest.exists() and bx._valid_image(dest):
            paths.append(dest)
            continue
        prompt = f"{topic}. {SHOTS[i % len(SHOTS)]}. {style}, no text, no watermark"
        ok = bx.cf_image(prompt, dest, seed0 + i)
        if ok:
            paths.append(dest)
        log(f"image {i + 1}/{n_images} {'ok' if ok else 'FAILED'}")
    return paths


def render(work, audio, images, out_mp4):
    total = bx.media_duration(audio)
    per = total / len(images)
    # Rebuilt videos render at 1920x1080 (instead of 1280x720) + a slower x264
    # preset for visibly better quality.
    bx.W, bx.H = 1920, 1080
    W, H = 1920, 1080
    segs = []
    for i, img in enumerate(images):
        seg = work / f"seg_{i:02d}.mp4"
        if not (seg.exists() and seg.stat().st_size > 50_000):
            bx.make_segment(img, seg, per, zoom_in=(i % 2 == 0))
        segs.append(seg)
        log(f"segment {i + 1}/{len(images)} ({per:.1f}s)")

    list_file = work / "concat.txt"
    list_file.write_text("\n".join(f"file '{s.as_posix()}'" for s in segs))
    concat = work / "concat.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                    "-c", "copy", str(concat)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    from make_teasers import make_streak, make_ring, make_chevrons
    mg = work / "mg_assets"
    mg.mkdir(exist_ok=True)
    streak, ring, chev = mg / "streak.png", mg / "ring.png", mg / "chevrons.png"
    for path, fn in ((streak, make_streak), (ring, make_ring), (chev, make_chevrons)):
        if not path.exists():
            fn(path)

    fc = (f"[0:v]drawbox=x=0:y=0:w={W}:h=44:color=black:t=fill,"
          f"drawbox=x=0:y={H - 40}:w={W}:h=40:color=black:t=fill[lb];"
          f"[1:v]scale=1140:-1[streak];"
          f"[lb][streak]overlay=x='mod(t*150,1620)-270':y='132+48*sin(t*0.8)':format=auto[s1];"
          f"[2:v]scale=255:255[ring];"
          f"[s1][ring]overlay=x='{W // 2 - 127.5}+87*sin(t*1.15)':y='648-127.5+77*cos(t*0.95)':format=auto[s2];"
          f"[3:v]split=2[ch1][ch2];[ch1]scale=210:210[chevA];[ch2]scale=210:210[chevB];"
          f"[s2][chevA]overlay=x='51+39*sin(t*0.75)':y='{H}-mod(t*150,{H + 780})':format=auto[s3];"
          f"[s3][chevB]overlay=x='{W - 261}-39*sin(t*0.75)':y='{H}-mod(t*150+480,{H + 780})':format=auto[s4];"
          f"[s4]format=yuv420p,noise=alls=1:allf=t,vignette=PI/4.6,format=yuv420p[vout];"
          f"[4:a]loudnorm[aout]")
    subprocess.run(["ffmpeg", "-y", "-i", str(concat),
                    "-stream_loop", "-1", "-i", str(streak),
                    "-stream_loop", "-1", "-i", str(ring),
                    "-stream_loop", "-1", "-i", str(chev),
                    "-i", str(audio),
                    "-filter_complex", fc, "-map", "[vout]", "-map", "[aout]",
                    "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                    "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k",
                    "-ar", "48000", "-shortest", str(out_mp4)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return out_mp4


def qa(out_mp4, work):
    dur = bx.media_duration(out_mp4)
    scores = []
    for frac in (0.15, 0.4, 0.65, 0.9):
        p = work / f"qa_{int(frac * 100)}.png"
        subprocess.run(["ffmpeg", "-y", "-ss", f"{dur * frac:.2f}", "-i", str(out_mp4),
                        "-frames:v", "1", str(p)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        scores.append(round(bx.frame_noise_score(p), 1))
    log(f"QA noise scores: {scores}")
    if max(scores) > SCORE_LIMIT:
        raise SystemExit(f"QA failed: static/noise frames {scores} > {SCORE_LIMIT}")
    return scores


def _short(text, limit):
    """Trim at a word boundary, never mid-word."""
    text = text.strip(" .,:;|-–—")
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:") + "..."


def thumb_lines(title):
    """Title -> (big line, accent line). Pick the punchiest clause, never mid-word."""
    clean = re.sub(r"\s*[|\-–—]\s*(chinese|japanese|hindi|complete|full).*$", "",
                   title, flags=re.I)
    clean = re.sub(r"\s*(chinese|japanese)\s+(2d\s+)?anime\s+(animation\s+)?recap.*$", "",
                   clean, flags=re.I)
    clean = re.sub(r"\s*\(.*?\)\s*$", "", clean).strip(" .,:;|-–—")

    hook = ""
    for pat in (r"\s+until\s+", r":\s*", r"!\s*", r"\s+[–—]\s+", r"\s+-\s+"):
        parts = re.split(pat, clean, maxsplit=1, flags=re.I)
        if len(parts) == 2 and 10 <= len(parts[1].strip()) <= 38:
            hook = parts[1].strip()
            break
    if not hook:
        hook = _short(clean, 42)

    series, _ = thumb_series(title)
    if series != "ANIME RECAP":
        return series, _short(hook, 38)
    return hook.upper(), ""


def make_thumb(work, title, yt):
    """Thumbnail: a strong character frame from the render (watermark cropped) + text."""
    from PIL import Image
    bg = None
    for name in ("img_01.png", "img_04.png", "img_00.png"):
        cand = work / name
        if cand.exists() and bx._valid_image(cand):
            img = Image.open(cand).convert("RGB")
            # Pollinations stamps a watermark in the bottom-right corner; crop it
            # off before the thumbnail cover-crop.
            img = img.crop((0, 0, img.width, int(img.height * 0.93)))
            bg = img
            break
    series, accent = thumb_series(title)
    l1, l2 = thumb_lines(title)
    dest = work / "thumb.jpg"
    try:
        from make_thumbnail import create_thumbnail
        create_thumbnail(dest, bg=bg, line1=l1, line2=l2,
                         line3="HINDI RECAP - FULL STORY", accent=accent)
        return dest
    except Exception as exc:
        log("thumbnail overlay failed:", str(exc)[:120])
        return None


def upload(yt, work, out_mp4, meta, thumb):
    snippet = meta["snippet"]
    desc = snippet.get("description", "")
    if "tag=motiondraft-20" not in desc:
        desc += ("\n\nRecommended reads (affiliate):\n"
                 "  * https://www.amazon.com/?tag=motiondraft-20\n")
    if "AI-generated" not in desc and "AI generated" not in desc:
        desc = "NOTE: This video features AI-generated visuals and AI narration.\n\n" + desc
    body = {
        "snippet": {
            "title": snippet["title"][:100],
            "description": desc[:4900],
            "tags": snippet.get("tags", [])[:30],
            "categoryId": snippet.get("categoryId", "24"),
            "defaultLanguage": snippet.get("defaultLanguage", "hi"),
        },
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(out_mp4), chunksize=16 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        status, resp = req.next_chunk()
        if status:
            log(f"upload {int(status.progress() * 100)}%")
    vid = resp["id"]
    log(f"uploaded: https://youtu.be/{vid}")
    try:
        import quota_ledger
        quota_ledger.record_upload()
        log("quota: " + quota_ledger.summary())
    except Exception as exc:
        log("quota ledger skipped:", exc)
    if thumb:
        try:
            yt.thumbnails().set(videoId=vid,
                                media_body=MediaFileUpload(str(thumb))).execute()
            log("thumbnail set")
        except Exception as exc:
            log("thumbnail skipped:", str(exc)[:120])
    return vid


def rebuild(yt, vid, do_upload=True, keep_old=False):
    res = yt.videos().list(part="snippet,contentDetails,status", id=vid).execute()
    if not res.get("items"):
        log(f"{vid}: not found - skipping")
        return None
    meta = res["items"][0]
    title = meta["snippet"]["title"]
    dur_s = bx.media_duration  # keep name short below
    log(f"rebuilding {vid}: {title[:70]}")

    work = WORK_ROOT / vid
    audio = download_audio(vid, work)
    minutes = dur_s(audio) / 60
    n_images = max(16, min(90, round(minutes / 2.5)))
    log(f"duration {minutes:.1f} min -> {n_images} images")

    images = fetch_images(work, title, n_images)
    if len(images) < max(8, n_images // 3):
        raise RuntimeError(f"only {len(images)} images - aborting (would look broken)")

    out_mp4 = OUT / f"rebuild_{vid}.mp4"
    if not (out_mp4.exists() and out_mp4.stat().st_size > 10_000_000):
        render(work, audio, images, out_mp4)
    log("video ready:", out_mp4)
    scores = qa(out_mp4, work)

    if not do_upload:
        log("--no-upload: stopping after QA")
        return {"old": vid, "new": None, "qa": scores}

    import quota_ledger
    if not quota_ledger.can_upload(1):
        raise SystemExit("quota exhausted for today - upload after 08:00 UTC")

    thumb = make_thumb(work, title, yt)
    new_id = upload(yt, work, out_mp4, meta, thumb)

    if not keep_old:
        try:
            yt.videos().delete(id=vid).execute()
            log(f"old video deleted: {vid}")
        except Exception as exc:
            log(f"old video delete failed ({vid}): {str(exc)[:120]}")

    entry = {
        "old_id": vid,
        "new_id": new_id,
        "title": title,
        "duration": meta["contentDetails"]["duration"],
        "qa": scores,
        "rebuilt_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    data = {"rebuilt": []}
    if LOG_FILE.exists():
        try:
            data = json.loads(LOG_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    data.setdefault("rebuilt", []).append(entry)
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    LOG_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    return entry


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("videos", nargs="+")
    ap.add_argument("--no-upload", action="store_true")
    ap.add_argument("--keep-old", action="store_true")
    a = ap.parse_args()
    yt = youtube()
    for vid in a.videos:
        try:
            rebuild(yt, vid.strip(), do_upload=not a.no_upload, keep_old=a.keep_old)
        except SystemExit:
            raise
        except Exception as exc:
            log(f"{vid} FAILED: {type(exc).__name__}: {str(exc)[:200]}")


if __name__ == "__main__":
    main()
