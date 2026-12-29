"""
edge_tts_shim.py - drop-in replacement for `python -m edge_tts ...`.

Calls edge_tts as a subprocess first; on failure (or on garbage output),
falls back to gTTS (Google built-in).

Voice safety: en-IN-NeerjaExpressiveNeural cannot read Devanagari. If the
script is Hindi/Urdu we automatically switch to a matching edge voice
(hi-IN-SwaraNeural / ur-PK-UzmaNeural) instead of falling back to gTTS.

gTTS is heavily rate-limited by Google, so the fallback rotates TLDs,
backs off exponentially, and caches each finished chunk on disk.

Args (matches edge_tts API):
  --file FILE          text file to read
  --write-media PATH   mp3 output
  --write-subtitles P  srt output (optional)
  --voice VOICE        edge_tts voice name (auto-switched for Hindi/Urdu)
  --rate RATE          like -12% (ignored by gTTS fallback)
  --pitch PITCH        like -25Hz deepens the voice (ignored by gTTS fallback)
"""
import sys
import os
import subprocess
import argparse
import pathlib
import hashlib
import time

MIN_SEC_PER_WORD = 0.20  # faster than ~5 words/sec = not real speech
EDGE_RETRIES = int(os.environ.get("EDGE_TTS_RETRIES", "4"))
GTTS_RETRIES = int(os.environ.get("GTTS_RETRIES", "8"))  # was 4: chunk 32/56 died mid-run under Google rate-limit
GTTS_TLDS = [t.strip() for t in os.environ.get(
    "GTTS_TLDS", "co.in,com,co.uk,com.au,ca,ie").split(",") if t.strip()]
DEFAULT_VOICE = "en-IN-PrabhatNeural"  # deep male narrator (was Neerja female)
# Offline fallback: edge-tts blocks runner IPs and gTTS 429s after ~30 chunks;
# Piper runs locally with no rate limit (ryan-medium RTF ~0.17 = 3.5h audio in ~40 min).
PIPER_VOICE_URL = os.environ.get(
    "PIPER_VOICE_URL",
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/en/en_US/ryan/medium/en_US-ryan-medium.onnx")


def media_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def edge_attempt(args, voice):
    cmd = [sys.executable, "-m", "edge_tts",
           "--file", args.file,
           "--write-media", args.write_media]
    if args.write_subtitles:
        cmd += ["--write-subtitles", args.write_subtitles]
    cmd += ["--voice", voice]
    if args.rate:
        cmd += [f"--rate={args.rate}"]
    if args.pitch:
        cmd += [f"--pitch={args.pitch}"]
    return subprocess.run(cmd, capture_output=True, text=True)


def script_lang(text):
    dev = sum(1 for c in text if '\u0900' <= c <= '\u097f')
    urd = sum(1 for c in text if '\u0600' <= c <= '\u06ff')
    if dev > len(text) * 0.05:
        return "hi"
    if urd > len(text) * 0.05:
        return "ur"
    return "en"


def pick_voice(text, requested):
    lang = script_lang(text)
    requested = (requested or DEFAULT_VOICE).strip()
    if lang == "hi" and requested.startswith("en-"):
        return "hi-IN-MadhurNeural"  # male narrator (Swara was female)
    if lang == "ur" and requested.startswith("en-"):
        return "ur-PK-UzmaNeural"  # no male Urdu edge voice exists
    return requested


def gtts_fallback(args, lang):
    from gtts import gTTS
    from io import BytesIO
    slow = os.environ.get("GTTS_SLOW", "0") == "1"
    text = pathlib.Path(args.file).read_text(encoding="utf-8")
    print(f"gTTS fallback: lang={lang} slow={slow}", flush=True)
    words = text.split()
    chunks = []
    cur, cur_len = [], 0
    for w in words:
        if cur_len + len(w) + 1 > 3000:
            chunks.append(" ".join(cur)); cur, cur_len = [], 0
        cur.append(w); cur_len += len(w) + 1
    if cur:
        chunks.append(" ".join(cur))
    if not chunks:
        chunks = [text]

    key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    cache = pathlib.Path(str(args.write_media) + f".parts-{key}")
    cache.mkdir(parents=True, exist_ok=True)
    out_parts = []
    for i, chunk in enumerate(chunks):
        part = cache / f"chunk_{i:03d}.mp3"
        if part.exists() and part.stat().st_size > 1000:
            print(f"gtts chunk {i+1}/{len(chunks)} cached", flush=True)
            out_parts.append(part)
            continue
        print(f"gtts chunk {i+1}/{len(chunks)} ({len(chunk)} chars)", flush=True)
        data = None
        for rnd in range(3):  # Google 429 persists ~15+ min after ~30 chunks: cool down and fight again
            for attempt in range(GTTS_RETRIES):
                tld = GTTS_TLDS[attempt % len(GTTS_TLDS)]
                try:
                    tts = gTTS(text=chunk, lang=lang, slow=slow, tld=tld)
                    buf = BytesIO(); tts.write_to_fp(buf)
                    data = buf.getvalue()
                    if len(data) < 1000 or b"<html" in data[:300].lower():
                        raise RuntimeError("bad audio response")
                    break
                except Exception as e:
                    wait = min(60, 5 * (2 ** attempt))
                    print(f"  attempt {attempt+1}/{GTTS_RETRIES} tld={tld} fail: "
                          f"{str(e)[:90]} (wait {wait}s)", flush=True)
                    if attempt + 1 < GTTS_RETRIES:
                        time.sleep(wait)
            if data is not None:
                break
            if rnd < 2:
                print(f"  chunk {i+1}: all {GTTS_RETRIES} attempts failed - "
                      f"cooling down 600s (Google rate-limit)", flush=True)
                time.sleep(600)
        if data is None:
            raise RuntimeError(f"gTTS chunk {i+1}/{len(chunks)} failed after "
                               f"{GTTS_RETRIES}x3 attempts")
        part.write_bytes(data)
        out_parts.append(part)
        time.sleep(0.6)

    mp3_path = pathlib.Path(args.write_media)
    mp3_path.write_bytes(b"".join(p.read_bytes() for p in out_parts))
    print(f"wrote {mp3_path} ({mp3_path.stat().st_size} bytes)", flush=True)

    if args.write_subtitles:
        _write_srt(chunks, media_duration(mp3_path), args.write_subtitles)


def _hms(s):
    h, r = divmod(int(s), 3600); m, sec = divmod(r, 60); ms = int((s - int(s)) * 1000)
    return f"{h:02d}:{m:02d}:{sec:02d},{ms:03d}"


def _srt_cues(text, maxlen=100):
    """Short readable subtitle cues (~100 chars, sentence/word boundaries).

    Chunk-level cues (2000-char paragraphs) burned a wall of text over the
    whole frame - the render QA flagged it as noise and blocked upload
    (2026-12-29: score 46.6 vs limit 20).
    """
    import re
    parts = re.split(r"(?<=[.!?…])\s+", re.sub(r"\s+", " ", text).strip())
    cues, cur = [], ""
    for p in parts:
        while len(p) > maxlen:
            cut = p.rfind(" ", 0, maxlen)
            if cut < 40:
                cut = maxlen
            if cur:
                cues.append(cur); cur = ""
            cues.append(p[:cut].strip()); p = p[cut:].strip()
        if not cur:
            cur = p
        elif len(cur) + 1 + len(p) <= maxlen:
            cur += " " + p
        else:
            cues.append(cur); cur = p
    if cur:
        cues.append(cur)
    return [c for c in cues if c]


def _write_srt(chunks, dur_total, srt_path):
    cues = []
    for chunk in chunks:
        cues.extend(_srt_cues(chunk))
    if not cues:
        return
    total_chars = sum(len(c) for c in cues) or 1
    lines, t = [], 0.0
    for i, cue in enumerate(cues):
        dur = (dur_total * len(cue) / total_chars) if dur_total > 0 else 6.0
        lines.append(f"{i+1}\n{_hms(t)} --> {_hms(t + dur)}\n{cue}\n\n")
        t += dur
    pathlib.Path(srt_path).write_text("".join(lines), encoding="utf-8")


def piper_fallback(args):
    """Offline neural TTS - immune to edge-tts IP blocks and gTTS 429s."""
    import tempfile
    import urllib.request
    import wave as wave_mod
    from piper_tts import PiperVoice, SynthesisConfig

    text = pathlib.Path(args.file).read_text(encoding="utf-8")
    print("piper offline fallback (male narrator, no rate limit)", flush=True)

    vdir = pathlib.Path(os.environ.get("PIPER_VOICE_DIR") or
                        pathlib.Path(tempfile.gettempdir()) / "piper-voice")
    vdir.mkdir(parents=True, exist_ok=True)
    onnx = vdir / pathlib.Path(PIPER_VOICE_URL).name
    json_url = PIPER_VOICE_URL + ".json"
    for url, dest in ((PIPER_VOICE_URL, onnx), (json_url, pathlib.Path(str(onnx) + ".json"))):
        if dest.exists() and dest.stat().st_size > 1000:
            continue
        print(f"downloading piper voice: {url}", flush=True)
        tmp = pathlib.Path(str(dest) + ".part")
        urllib.request.urlretrieve(url, tmp)
        tmp.replace(dest)
    voice = PiperVoice.load(str(onnx))
    # pace to clear the 210-min gate: measured on real Roman-Urdu narration,
    # LS 1.25 -> 0.376 s/word -> 35k words ~ 220 min (~4h at 38.5k words)
    syn_cfg = SynthesisConfig(
        length_scale=float(os.environ.get("PIPER_LENGTH_SCALE", "1.25")))

    # ~2000-char chunks at word boundaries (same shape as gTTS chunks)
    chunks, cur, cur_len = [], [], 0
    for w in text.split():
        if cur_len + len(w) + 1 > 2000:
            chunks.append(" ".join(cur)); cur, cur_len = [], 0
        cur.append(w); cur_len += len(w) + 1
    if cur:
        chunks.append(" ".join(cur))
    if not chunks:
        chunks = [text]

    key = hashlib.sha1(text.encode("utf-8")).hexdigest()[:12]
    cache = pathlib.Path(str(args.write_media) + f".piper-{key}")
    cache.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, chunk in enumerate(chunks):
        part = cache / f"chunk_{i:03d}.wav"
        if part.exists() and part.stat().st_size > 1000:
            print(f"piper chunk {i+1}/{len(chunks)} cached", flush=True)
            parts.append(part)
            continue
        print(f"piper chunk {i+1}/{len(chunks)} ({len(chunk)} chars)", flush=True)
        with wave_mod.open(str(part), "wb") as wf:
            voice.synthesize_wav(chunk, wf, syn_config=syn_cfg)
        parts.append(part)

    mp3_path = pathlib.Path(args.write_media)
    concat_list = cache / "concat.txt"
    concat_list.write_text(
        "\n".join(f"file '{p.as_posix()}'" for p in parts) + "\n", encoding="utf-8")
    r = subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list),
         "-codec:a", "libmp3lame", "-qscale:a", "4", str(mp3_path)],
        capture_output=True, text=True)
    if r.returncode != 0 or not mp3_path.exists():
        raise RuntimeError(f"ffmpeg concat failed: {r.stderr[-200:]}")
    print(f"wrote {mp3_path} ({mp3_path.stat().st_size} bytes)", flush=True)

    if args.write_subtitles:
        _write_srt(chunks, media_duration(mp3_path), args.write_subtitles)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--file", required=True)
    p.add_argument("--write-media", required=True)
    p.add_argument("--write-subtitles", default="")
    p.add_argument("--voice", default="")
    p.add_argument("--rate", default="")
    p.add_argument("--pitch", default="")
    args = p.parse_args()

    text = pathlib.Path(args.file).read_text(encoding="utf-8")
    lang = script_lang(text)
    voice = pick_voice(text, args.voice)
    if voice != (args.voice or DEFAULT_VOICE):
        print(f"voice switch: {args.voice or '(default)'} -> {voice} "
              f"(script={lang})", flush=True)

    if os.environ.get("TTS_SKIP_EDGE", "0") == "1":
        print("TTS_SKIP_EDGE=1 - direct offline Piper (edge-tts IP-blocked on CI)", flush=True)
        try:
            piper_fallback(args)
            return
        except Exception as e:
            print(f"piper fallback failed: {str(e)[:200]} - trying gTTS", flush=True)
        gtts_fallback(args, lang)
        return

    for attempt in range(1, EDGE_RETRIES + 1):
        for leftover in (args.write_media, args.write_subtitles):
            if leftover:
                try:
                    pathlib.Path(leftover).unlink()
                except FileNotFoundError:
                    pass
        r = edge_attempt(args, voice)
        print(f"edge-TTS attempt {attempt}/{EDGE_RETRIES} exit: {r.returncode} "
              f"{r.stderr[-150:] if r.stderr else ''}", flush=True)
        if r.returncode == 0 and pathlib.Path(args.write_media).exists():
            words = len(text.split())
            dur = media_duration(args.write_media)
            spm = (dur / words) if words else 0
            print(f"edge-TTS output: {dur:.1f}s for {words} words "
                  f"({spm:.3f}s/word)", flush=True)
            if dur > 0 and spm >= MIN_SEC_PER_WORD:
                return
            print(f"WARNING: edge-TTS pacing unrealistic (< {MIN_SEC_PER_WORD}s/word) "
                  f"- treating as garbage, falling back to gTTS", flush=True)
            break
        if attempt < EDGE_RETRIES:
            wait = min(90, 15 * (2 ** (attempt - 1)))
            print(f"edge-TTS retry in {wait}s ...", flush=True)
            time.sleep(wait)

    print("edge-TTS failed - falling back to offline Piper", flush=True)
    time.sleep(15)  # give edge a 429 room to cool down
    try:
        piper_fallback(args)
        return
    except Exception as e:
        print(f"piper fallback failed: {str(e)[:200]} - trying gTTS", flush=True)
    gtts_fallback(args, lang)


if __name__ == "__main__":
    main()
