"""
build_explainer.py - Anime novel EXPLAINER episodes.

Targets ~2-hour episodes for the Re:Zero / Solo Leveling series.
Each episode = 4 parts, each part ~4,500 words (Roman Hindi + English mix),
all concatenated into one full-length explainer video.

Run: EPISODE_ID=R001 python build_explainer.py
CI:  in mega_explainer.yml (daily 00:30 UTC via GitHub Actions)
"""
import os, sys, json, subprocess, random, time, urllib.request, urllib.parse, re
from pathlib import Path

from llm_fallback import call_gemini, gemini_available, pollinations_long

ROOT = Path(__file__).parent
WORK = ROOT / "explainer-work"
WORK.mkdir(exist_ok=True)
OUT  = ROOT / "explainer-out"
OUT.mkdir(exist_ok=True)

W, H, FPS = 1280, 720, 25
N_IMAGES   = int(os.environ.get("N_IMAGES", "32"))
SERIES        = os.environ.get("EXPLAINER_SERIES", "RE:ZERO")
SKIP_LLM      = os.environ.get("EXPLAINER_SKIP_LLM", "0") == "1"
SALVAGE_FILE  = os.environ.get("EXPLAINER_SALVAGE_FILE", "").strip()
CUSTOM_TITLE  = os.environ.get("EXPLAINER_TITLE", "").strip()
TARGET_PARTS = int(os.environ.get("EXPLAINER_PARTS", "6"))
APPROX_WORDS_PER_PART = int(os.environ.get("WORDS_PER_PART", "5000"))
VOICE = os.environ.get("TTS_VOICE", "en-IN-NeerjaExpressiveNeural")
RATE  = os.environ.get("TTS_RATE", "+22%")  # valid edge-tts rate format (+22% English / +0% Romanized Hindi-Urdu); was '150%' -> INVALID -> gTTS fallback -> robot voice
EPISODE_ID = os.environ.get("EPISODE_ID", "R001")
EPISODES_CSV = os.environ.get("EPISODES_CSV", "episodes_rezero.csv")

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL   = os.environ.get("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")
FALLBACK_MODELS    = [m for m in [
    "nvidia/nemotron-3.5-lightning:free",
    "nvidia/nemotron-3.5-super-vl:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "google/gemma-4-26b-a4b-it:free",
    "google/gemma-4-31b-it:free",
    "baidu/ernie-5.5-flash-preview:free",
    "particle-ai/particle-1:free",
]]
CF_ID    = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_TOKEN = os.environ.get("CF_API_TOKEN", "").strip()
TOKEN_PATH = ROOT / "token.json"

BGM = ROOT / "assets" / "music" / f"{os.environ.get('BGM_TRACK', 'epic_ambient')}.mp3"

from mega_variants import VARIANTS  # reusing the variant prompt helpers not mandatory


def log(*a):
    print(f"[{__import__('datetime').datetime.now():%H:%M:%S}]", *a, flush=True)

def load_episode():
    import csv
    if not EPISODE_ID:
        log("no episode id left in this series - nothing to build")
        return None
    state_guess = Path("state") / (Path(EPISODES_CSV).stem + ".json")
    if state_guess.exists():
        try:
            st = json.loads(state_guess.read_text(encoding="utf-8"))
            if EPISODE_ID in st.get("done", []):
                log(f"{EPISODE_ID} already uploaded (in {state_guess}) - skipping duplicate")
                return None
        except Exception as e:
            log(f"state guard skipped: {str(e)[:80]}")
    for row in csv.DictReader(open(EPISODES_CSV, encoding="utf-8")):
        if row["id"] == EPISODE_ID:
            return row
    log(f"EPISODE_ID {EPISODE_ID} not found in {EPISODES_CSV} - series complete?")
    return None

def _call_llm_once(model, system_prompt, user_prompt):
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": system_prompt},
                     {"role": "user", "content": user_prompt}],
        "temperature": 0.9,
        "max_tokens": 11000,
        "reasoning": {"enabled": False},
    }).encode()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=payload, method="POST",
        headers={"Authorization": f"Bearer {OPENROUTER_API_KEY}",
                 "Content-Type": "application/json",
                 "HTTP-Referer": "https://github.com/NO-NAME7861/youtube-automation",
                 "X-Title": "YouTube Automation"})
    with urllib.request.urlopen(req, timeout=300) as r:
        resp = json.loads(r.read())
    content = resp["choices"][0]["message"]["content"].strip()
    start, end = content.find("{"), content.rfind("}")
    return json.loads(content[start:end + 1])

POLLINATIONS_IMAGE_MODELS = [m.strip() for m in os.environ.get(
    "POLLINATIONS_IMAGE_MODELS", "flux,openai-fast,stable-diffusion").split(",") if m.strip()]

# Pollinations' free tier is 1 image / 45s per IP. The no-model endpoint is
# free; the named models return HTTP 402 unless an API key is configured.
POLLINATIONS_IMAGE_INTERVAL = float(os.environ.get("POLLINATIONS_IMAGE_INTERVAL", "46"))
_POLL_LAST = 0.0

# Once a provider answers a permanent 401/402/403 there is no point retrying it
# for every image. A FREE_LIMIT 402 is temporary and is retried instead.
_DEAD_IMAGE_SOURCES = set()


def _disable_source(name, err):
    code = getattr(err, "code", None)
    if code in (401, 402, 403):
        _DEAD_IMAGE_SOURCES.add(name)
        log(f"{name} disabled for this run (HTTP {code})")


def _poll_wait():
    global _POLL_LAST
    wait = POLLINATIONS_IMAGE_INTERVAL - (time.time() - _POLL_LAST)
    if wait > 0:
        time.sleep(wait)
    _POLL_LAST = time.time()


def _free_limit_wait(err):
    """Return seconds to wait for a Pollinations FREE_LIMIT 402, else None."""
    if getattr(err, "code", None) != 402:
        return None
    try:
        body = err.read().decode("utf-8", "ignore")
    except Exception:
        return None
    if "FREE_LIMIT" not in body:
        return None
    m = re.search(r"Retry after (\d+)s", body)
    return (int(m.group(1)) + 3) if m else int(POLLINATIONS_IMAGE_INTERVAL)


def _valid_image(path):
    """True when the bytes are a real, decodable image (not an HTML error page)."""
    try:
        from PIL import Image
        with Image.open(path) as im:
            return im.width >= 512 and im.height >= 288
    except Exception:
        return False


def pollinations_image(prompt, dest, seed, model=""):
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
           + f"?width={W}&height={H}&nologo=true&seed={seed}")
    if model:
        url += f"&model={model}"
    for _attempt in range(3):
        _poll_wait()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=180) as r:
                data = r.read()
            if len(data) < 15000:
                raise RuntimeError(f"tiny image ({len(data)} bytes)")
            Path(dest).write_bytes(data)
            if not _valid_image(dest):
                Path(dest).unlink(missing_ok=True)
                raise RuntimeError("downloaded file is not a decodable image")
            log(f"[ok-p:{model or 'free'}] image {Path(dest).name}")
            return True
        except Exception as e:
            wait = _free_limit_wait(e)
            if wait is not None:
                log(f"pollinations free limit - waiting {wait}s")
                time.sleep(wait)
                continue
            code = getattr(e, "code", None)
            if code and 500 <= int(code) < 600:
                wait = 12
                try:
                    body = e.read().decode("utf-8", "ignore")
                    m = re.search(r"Retry after (\d+)s", body)
                    if m:
                        wait = int(m.group(1)) + 3
                except Exception:
                    pass
                log(f"pollinations transient HTTP {code} - waiting {wait}s")
                time.sleep(wait)
                continue
            log(f"pollinations {model or 'free'} fail: {str(e)[:70]}")
            _disable_source(model or "pollinations", e)
            return False
    return False


def cf_image(prompt, dest, seed):
    """CF FLUX -> Pollinations free (no model) -> named models -> synthetic."""
    if CF_ID and CF_TOKEN and "cf" not in _DEAD_IMAGE_SOURCES:
        try:
            payload = json.dumps({"prompt": prompt}).encode()
            req = urllib.request.Request(
                f"https://api.cloudflare.com/client/v4/accounts/{CF_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell",
                data=payload, method="POST",
                headers={"Authorization": f"Bearer {CF_TOKEN}",
                         "Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=120) as r:
                resp = json.loads(r.read())
            img = resp.get("result", {}).get("image")
            if img:
                import base64
                Path(dest).write_bytes(base64.b64decode(img))
                if _valid_image(dest):
                    log(f"[ok] image {Path(dest).name}")
                    return True
                Path(dest).unlink(missing_ok=True)
                log("cf returned an undecodable image")
        except Exception as e:
            log(f"cf fail: {str(e)[:60]}")
            _disable_source("cf", e)
    if "pollinations" not in _DEAD_IMAGE_SOURCES:
        if pollinations_image(prompt, dest, seed):
            return True
    for _m in POLLINATIONS_IMAGE_MODELS:
        if _m in _DEAD_IMAGE_SOURCES:
            continue
        if pollinations_image(prompt, dest, seed, _m):
            return True
    return False

def make_synthetic_image(dest, idx):
    # Smooth cinematic gradient backdrop. DO NOT add the ffmpeg ``noise``
    # filter here: gradients are rendered in 16-bit and a strength of 10 turns
    # the whole frame into TV static (which is exactly how broken frames got
    # into earlier uploads).
    palettes = [("0x0d1b2a", "0x1a3a5c", "0x7f004f"), ("0x1b140c", "0x3b4a0b", "0xd4a500"),
                ("0x2c001e", "0x5a0a3d", "0xbc005a"), ("0x0f2027", "0x1e3a5f", "0x4d9656"),
                ("0x0d1117", "0x2d1b4e", "0x8ca6a0"), ("0x141e30", "0x273b4e", "0x4d9656"),
                ("0x001f3a", "0x0095d5", "0xf4cece"), ("0x14153c", "0x263e66", "0x8fbc9f"),
                ("0x3a404d", "0x5a5a6e", "0xc5c5c5"), ("0x2d3436", "0x4f4f56", "0xdddddd"),
                ("0x264653", "0x2a9d8f", "0xe9c46a"), ("0xf4a261", "0xe76f51", "0xffad4a")]
    c0, c1, c2 = palettes[idx % len(palettes)]
    vf = (f"gradients=s={W}x{H}:nb_colors=3:c0={c0}:c1={c1}:c2={c2}:speed=0.05,"
          f"format=rgb24,vignette=PI/3.5")
    r = subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", vf,
                        "-frames:v", "1", "-q:v", "1", str(dest)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return r.returncode == 0 and Path(dest).exists() and Path(dest).stat().st_size > 5000


def frame_noise_score(path):
    """High-frequency energy of a frame. Static/noise scores 40+, anime art <10."""
    try:
        from PIL import Image, ImageFilter
        im = Image.open(path).convert("L")
        if im.width > 480:
            im = im.resize((480, max(1, int(480 * im.height / im.width))))
        edges = im.filter(ImageFilter.Kernel(
            (3, 3), [0, -1, 0, -1, 4, -1, 0, -1, 0], scale=1, offset=128))
        data = list(edges.getdata())
        return sum(abs(v - 128) for v in data) / max(1, len(data))
    except Exception as exc:
        log(f"frame QA skipped: {str(exc)[:80]}")
        return 0.0

def call_part(part_idx: int, total_parts: int, row: dict) -> str:
    sys_prompt = (
        "You are a veteran YouTube scriptwriter in the style of Deniz / Shey Anime recaps, targeting Indian audiences. "
        f"You write {SERIES} deep-arc explainers in Roman Hindi (Latin script) + English mix. Every sentence pulls the viewer forward. "
        "You never copyright-quote scenes verbatim; you explain, dramatize, and analyse. "
        "Write ONLY JSON line with key 'narration'. No markdown, no extra commentary."
    )
    approx_hours = round(APPROX_WORDS_PER_PART * total_parts * 0.427 / 3600, 1)
    user_prompt = f"""Write PART {part_idx} of {total_parts} of a roughly {approx_hours}-hour long explanation of "{row['topic']}".

Structure of remaining video:
  Part 1: Hook — the curling facts about the arc. Skip nothing. Add suspense AND stakes.
  Part 2: The cast — every named character, their role, their wound.
  Part 3-{total_parts - 1}: Beat-by-beat retelling of the arc's chronology with commentary. In-between lines that break the fourth wall.
  Part {total_parts}: The author's message & a grin-worthy conclusion. End with the moral, explicitly and clearly.

Requirements:
- ~{APPROX_WORDS_PER_PART} words. ABSOLUTE MINIMUM {int(APPROX_WORDS_PER_PART * 0.85)} words. Do not write less.
- Roman Hindi (Latin script) + English technical words (like 'death loop', 'witch', 'temporal freeze', 'decision-fatigued'). Do NOT use Devanagari script.
- No double quotes or backslashes inside text — use Hindi quotes “ ” or single quotes.
- Keep building the story; reference Part 1's hook but do NOT repeat content from previous parts.
- Natural spoken pace: long monologues by the narrator, with line-break-separated "commentary".
- End with a specific cliffhanger line unless this is the final part (then end with the moral).
- Reply with ONLY JSON: {{"narration": "..."}}
"""
    models = [OPENROUTER_MODEL] + [m for m in FALLBACK_MODELS if m != OPENROUTER_MODEL]
    floor = int(APPROX_WORDS_PER_PART * 0.5)
    best_nar = ""
    # Fast pass: one attempt per free model. A 429 means the free tier is capped,
    # so waiting 60s per model only burns the job timeout.
    for model in models:
        try:
            ep = _call_llm_once(model, sys_prompt, user_prompt)
            nar = ep.get("narration", "")
            wc = len(nar.split())
            log(f"  part {part_idx} via {model}: {wc} words")
            if wc >= floor:
                return nar
            if wc > len(best_nar.split()):
                best_nar = nar
            log("  too short, trying next provider")
        except Exception as e:
            log(f"  part {part_idx} {model} fail: {str(e)[:80]}")
    if gemini_available():
        for attempt in range(2):
            try:
                ep = call_gemini(sys_prompt, user_prompt, temperature=0.9, max_tokens=12000)
                nar = ep.get("narration", "")
                wc = len(nar.split())
                log(f"  part {part_idx} via Gemini (att {attempt + 1}): {wc} words")
                if wc >= floor:
                    return nar
                if wc > len(best_nar.split()):
                    best_nar = nar
                log("  too short, retrying Gemini")
            except Exception as e:
                log(f"  part {part_idx} Gemini att {attempt + 1} fail: {str(e)[:120]}")
                if attempt == 0:
                    time.sleep(20)
    else:
        log("  Gemini fallback unavailable (GEMINI_API_KEY not set)")

    # A near-floor draft is cheaper to extend than to regenerate from scratch.
    have = len(best_nar.split())
    if best_nar and have >= floor * 0.4:
        need = max(300, APPROX_WORDS_PER_PART - have)
        tail = best_nar[-1800:]
        cont_prompt = (
            f"{user_prompt}\n\n"
            f"The part so far ends with:\n...{tail}\n\n"
            f"CONTINUE the same part from that exact point. Write the next ~{need} words. "
            "Do NOT restart, do NOT repeat, do NOT summarise. "
            "Return ONLY JSON: {\"narration\": \"...\"} containing ONLY the new continuation text."
        )
        for model in models:
            try:
                ep = _call_llm_once(model, sys_prompt, cont_prompt)
                extra = (ep.get("narration") or "").strip()
                wc_extra = len(extra.split())
                log(f"  part {part_idx} continuation via {model}: {wc_extra} words")
                if wc_extra >= need * 0.4:
                    narration = best_nar.rstrip() + "\n\n" + extra
                    wc = len(narration.split())
                    log(f"  part {part_idx} extended to {wc} words (OpenRouter)")
                    if wc >= floor:
                        return narration
            except Exception as e:
                log(f"  part {part_idx} continuation {model} fail: {str(e)[:80]}")

        try:
            log(f"  part {part_idx}: extending best draft ({have} words) via Pollinations")
            extra = pollinations_long(
                user_prompt, target_words=need, chunk_words=850, log=log,
                prefix_text=best_nar,
            )
            narration = best_nar.rstrip() + "\n\n" + extra.strip()
            wc = len(narration.split())
            log(f"  part {part_idx} extended to {wc} words (Pollinations)")
            if wc >= floor:
                return narration
        except Exception as e:
            log(f"  part {part_idx} extension failed: {str(e)[:160]}")

    # No-key fallback: Pollinations chunked long-form (1 reply / 45s per IP).
    # A 6000-word part needs ~8 chunks, roughly 7 minutes per part.
    log(f"  part {part_idx}: trying Pollinations chunked fallback")
    try:
        narration = pollinations_long(
            user_prompt,
            target_words=APPROX_WORDS_PER_PART,
            chunk_words=850,
            log=log,
        )
        wc = len(narration.split())
        log(f"  part {part_idx} via Pollinations: {wc} words")
        if wc < floor:
            log(f"  pollinations short ({wc} < {floor}); extending")
            extra = pollinations_long(
                user_prompt + f"\n\nContinue part {part_idx} from where it stopped and finish it.",
                target_words=floor + 400 - wc,
                chunk_words=850,
                log=log,
            )
            narration = narration.rstrip() + "\n\n" + extra
            log(f"  part {part_idx} extended to {len(narration.split())} words")
        return narration
    except Exception as e:
        log(f"  part {part_idx} Pollinations fallback failed: {str(e)[:160]}")

    sys.exit(f"part {part_idx} failed across all providers")

def media_duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True).stdout.strip()
    return float(out)

KZ_IN  = "z='min(zoom+0.0011,1.18)'"
KZ_OUT = "z='if(eq(on,1),1.18,max(1.001,zoom-0.0016))'"

def make_segment(img, seg, d, zoom_in):
    frames = max(int(d * FPS), FPS)
    z = KZ_IN if zoom_in else KZ_OUT
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
          f"zoompan={z}:d={frames}:s={W}x{H}:fps={FPS},format=yuv420p")
    subprocess.run(["ffmpeg", "-y", "-loop", "1", "-i", str(img), "-t", f"{d:.3f}",
                    "-vf", vf, "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
                    "-crf", "18", str(seg)],  # high quality
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def mix_bgm(audio, bgm_name="epic_ambient"):
    bgm = ROOT / "assets" / "music" / f"{bgm_name}.mp3"
    if not bgm.exists():
        log(f"BGM missing ({bgm_name}) - plain narration")
        return audio
    dur = media_duration(audio)
    mixed = WORK / "narration_mix.mp3"
    fade_end = max(0.1, dur - 8)
    subprocess.run([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(bgm), "-i", str(audio),
        "-filter_complex",
        f"[1:a]volume=1.0[n];[0:a]volume=0.42,"
        f"afade=t=in:st=0:d=8,afade=t=out:st={fade_end:.2f}:d=8[m];"
        f"[n][m]amix=inputs=2:duration=first:dropout_transition=2,loudnorm[a]",
        "-map", "[a]", "-c:a", "libmp3lame", "-q:a", "3", str(mixed)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log("BGM mixed + loudnorm")
    return mixed


def main():
    row = load_episode()
    if row is None:
        return 0
    try:
        import quota_ledger
        if not quota_ledger.can_upload(1):
            log("YouTube quota ledger: " + quota_ledger.summary())
            log("quota exhausted for today - generation skipped, will retry next run "
                "(upload costs 1600 units of the 10k/day project quota)")
            return 0
    except Exception as e:
        log("quota pre-check skipped:", e)
    total = TARGET_PARTS
    txt = WORK / "narration.txt"
    resume = os.environ.get("EXPLAINER_RESUME", "0") == "1"
    narration = ""
    if resume and txt.exists():
        candidate = txt.read_text(encoding="utf-8")
        if len(candidate.split()) >= 500:
            narration = candidate
            log(f"RESUME mode: reusing {len(narration.split())} words from {txt}")
        else:
            log("RESUME requested but narration.txt is too small - regenerating")
    if not narration and SKIP_LLM and SALVAGE_FILE:
        narration = Path(SALVAGE_FILE).read_text(encoding="utf-8")
        txt.write_text(narration, encoding="utf-8")
        log(f"SALVAGE mode: {len(narration.split())} words from {SALVAGE_FILE}")
    elif not narration:
        if not OPENROUTER_API_KEY:
            log("OPENROUTER_API_KEY not set - relying on Gemini/Pollinations fallback")
        parts = []
        for i in range(1, total + 1):
            parts.append(call_part(i, total, row))
        narration = "\n\n".join(p.strip() for p in parts)
        txt.write_text(narration, encoding="utf-8")
        log(f"TOTAL narration: {len(narration.split())} words (target ~{APPROX_WORDS_PER_PART*total})")

    dev_chars = sum(1 for c in narration if '\u0900' <= c <= '\u097f')
    if dev_chars > len(narration) * 0.02:
        log(f"WARNING: {dev_chars} Devanagari chars in narration - "
            f"TTS shim will switch en-IN-Neerja -> hi-IN-SwaraNeural")

    seed0 = random.randint(1000, 999999)
    image_paths = []
    _sl = SERIES.lower()
    art_style = ("chinese animation, xianxia fantasy, cinematic cel art, ancient throne room, dark dramatic tone"
                 if any(k in _sl for k in ("betrayal", "chinese", "xianxia"))
                 else "japanese 2D anime style, dark dramatic tone, cinematic")
    # Distinct shot framings so 30+ images never look like the same picture.
    shots = [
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
    topic = re.sub(r"\s+", " ", row.get("topic", "")).strip()
    # Scale shot count with the real narration length: one image per ~2.5 min,
    # at least 24, capped at 90 (Pollinations free tier is 1 image / 45s).
    forced = int(os.environ.get("N_IMAGES", "0") or 0)
    est_seconds = len(narration.split()) * 0.427
    per_image = float(os.environ.get("SECONDS_PER_IMAGE", "150"))
    n_images = forced or max(24, min(90, round(est_seconds / per_image)))
    log(f"images planned: {n_images} for ~{est_seconds / 60:.0f} min narration")
    for i in range(n_images):
        dest = WORK / f"img_{i:02d}.png"
        if resume and dest.exists() and dest.stat().st_size > 5000:
            image_paths.append(dest)
            continue
        shot = shots[i % len(shots)]
        prompt = f"{SERIES} - {topic[:160]}. {shot}. {art_style}, no text, no watermark"
        if cf_image(prompt, dest, seed0 + i):
            image_paths.append(dest)
        elif make_synthetic_image(dest, i):
            image_paths.append(dest)
        time.sleep(0.6)
    if len(image_paths) < 10:
        sys.exit(f"only {len(image_paths)} images - aborting")
    seed0 = seed0 + 1000

    mp3, srt = WORK / "narration.mp3", WORK / "narration.srt"
    subprocess.run([sys.executable, "edge_tts_shim.py",
                    "--file", str(txt), "--write-media", str(mp3),
                    "--write-subtitles", str(srt),
                    "--voice", VOICE, f"--rate={RATE}"], check=True)
    log(f"TTS done: {media_duration(mp3):.1f}s")

    mixed = mix_bgm(mp3)
    total_dur = media_duration(mixed)
    per = total_dur / len(image_paths)
    segs = []
    for i, img in enumerate(image_paths):
        seg = WORK / f"seg_{i:02d}.mp4"
        make_segment(img, seg, per, zoom_in=(i % 2 == 0))
        segs.append(seg)
        log(f"segment {i + 1}/{len(image_paths)} ({per:.1f}s)")

    list_file = WORK / "concat.txt"
    list_file.write_text("\n".join(f"file '{s.as_posix()}'" for s in segs))
    concat = WORK / "concat.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                    "-c", "copy", str(concat)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    # No subtitle burn-in; captions can be added in Studio later.
    # Motion graphics: light-streak sweep, drifting sigil ring, rising chevrons,
    # letterbox bars, film grain — same style as the viral T-series teasers.
    out_mp4 = OUT / f"explainer_{EPISODE_ID}.mp4"
    try:
        from make_teasers import make_streak, make_ring, make_chevrons
        mg = WORK / "mg_assets"; mg.mkdir(exist_ok=True)
        streak = mg / "streak.png"; ring = mg / "ring.png"; chev = mg / "chevrons.png"
        if not streak.exists():
            make_streak(streak)
        if not ring.exists():
            make_ring(ring)
        if not chev.exists():
            make_chevrons(chev)
        fc = (f"[0:v]drawbox=x=0:y=0:w={W}:h=44:color=black:t=fill,"
              f"drawbox=x=0:y={H-40}:w={W}:h=40:color=black:t=fill[lb];"
              f"[1:v]scale=760:-1[streak];"
              f"[lb][streak]overlay=x='mod(t*150,1240)-230':y='88+32*sin(t*0.8)':format=auto[s1];"
              f"[2:v]scale=170:170[ring];"
              f"[s1][ring]overlay=x='{W//2-85}+58*sin(t*1.15)':y='288-85+46*cos(t*0.95)':format=auto[s2];"
              f"[3:v]split=2[ch1][ch2];[ch1]scale=140:140[chevA];[ch2]scale=140:140[chevB];"
              f"[s2][chevA]overlay=x='34+26*sin(t*0.75)':y='{H}-mod(t*150,{H+260})':format=auto[s3];"
              f"[s3][chevB]overlay=x='{W-174}-26*sin(t*0.75)':y='{H}-mod(t*150+260,{H+260})':format=auto[s4];"
              f"[s4]format=yuv420p,noise=alls=1:allf=t,vignette=PI/4.6,format=yuv420p[vout];"
              f"[4:a]loudnorm[aout]")
        subprocess.run(["ffmpeg", "-y", "-i", str(concat),
                        "-stream_loop", "-1", "-i", str(streak),
                        "-stream_loop", "-1", "-i", str(ring),
                        "-stream_loop", "-1", "-i", str(chev),
                        "-i", str(mixed),
                        "-filter_complex", fc,
                        "-map", "[vout]", "-map", "[aout]",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-shortest", str(out_mp4)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log("MG rendered:", out_mp4)
    except Exception as e:
        log("MG failed, falling back to plain concat:", str(e)[:120])
        subprocess.run(["ffmpeg", "-y", "-i", str(concat), "-i", str(mixed),
                        "-map", "0:v:0", "-map", "1:a:0",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
                        "-c:a", "aac", "-b:a", "128k", "-shortest", str(out_mp4)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log("video ready:", out_mp4)

    # QA gate: refuse to upload a frame that is static/noise. This is the exact
    # failure that put TV-static visuals into earlier long videos.
    try:
        dur = media_duration(out_mp4)
        scores = []
        for frac in (0.2, 0.5, 0.8):
            qa = WORK / f"qa_{int(frac * 100)}.png"
            subprocess.run(["ffmpeg", "-y", "-ss", f"{dur * frac:.2f}", "-i", str(out_mp4),
                            "-frames:v", "1", str(qa)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            scores.append(frame_noise_score(qa))
        worst = max(scores or [0.0])
        log(f"QA noise scores: {[round(s, 1) for s in scores]}")
        if worst > 20:
            sys.exit(f"render QA failed: static/noise frames (score {worst:.1f} > 20) - not uploading")
    except SystemExit:
        raise
    except Exception as exc:
        log(f"QA gate skipped: {str(exc)[:100]}")

    # Upload
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    creds = Credentials.from_authorized_user_file(
        str(TOKEN_PATH), ["https://www.googleapis.com/auth/youtube.upload",
                          "https://www.googleapis.com/auth/youtube"])
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    thumb = None
    thumb_dest = WORK / "thumb.png"
    custom_thumb = os.environ.get("THUMB_FILE", "").strip()
    if custom_thumb and Path(custom_thumb).exists():
        thumb = Path(custom_thumb)
        log("using custom thumbnail:", custom_thumb)
    else:
        thumb_prompt = (f"{SERIES} {row['topic']}, cinematic anime key art, "
                        "dramatic lighting, no text")
        cf_image(thumb_prompt, thumb_dest, seed0 + 999)
        try:
            from make_thumbnail import create_thumbnail
            s = SERIES.lower()
            if "re:zero" in s:
                line1, accent = "RE:ZERO", "#7FB3FF"
            elif "solo" in s:
                line1, accent = "SOLO LEVELING", "#8AB4FF"
            elif "betrayal" in s or "transmigration" in s:
                line1, accent = "BETRAYAL", "#FF6B6B"
            elif "pills" in s:
                line1, accent = "100 PILLS", "#FFD166"
            elif "god" in s:
                line1, accent = "GOD-LEVEL SYSTEM", "#FFB347"
            elif "gen-z" in s:
                line1, accent = "GEN-Z", "#B388FF"
            else:
                line1, accent = SERIES.upper()[:22], "#FFD166"
            create_thumbnail(
                thumb_dest,
                bg=thumb_dest if thumb_dest.exists() else None,
                line1=line1,
                line2=str(row.get("arc", ""))[:46],
                line3="HINDI RECAP - COMPLETE ARC",
                accent=accent,
            )
            thumb = thumb_dest
            log("thumbnail prepared:", thumb_dest.name)
        except Exception as e:
            log("thumbnail overlay failed:", str(e)[:120])
            if thumb_dest.exists():
                thumb = thumb_dest
    if CUSTOM_TITLE:
        title = CUSTOM_TITLE
    else:
        title = f"{SERIES} Explained - {row['arc']} | Complete Arc Hindi Recap by Motion-Draft Studio"
    title = title[:100]
    desc = (f"{SERIES} explained in Hindi — Arc: {row['arc']}\n\n"
            "Deep recap: every character, every decision, every twist.\n\n"
            "NOTE: This video features AI-generated visuals and AI narration.\n\n"
            "Recommended reads (affiliate):\n"
            "  * RE:ZERO - Re:Zero Light Novel Volume 1 - https://www.amazon.com/?tag=motiondraft-20\n"
            "  * Solo Leveling - Vol 1 - https://www.amazon.com/?tag=motiondraft-20\n\n"
            "Subscribe for weekly anime + novel explainers: https://www.youtube.com/@MotionDraftStudio\n\n"
            f"#{SERIES.replace(' ', '').replace(':', '')} #MotionDraftStudio #HindiAnimeRecap")
    tags = list(dict.fromkeys([SERIES.lower(), SERIES.lower() + " explained",
                               SERIES.lower() + " hindi", "anime recap hindi",
                               "motion draft studio", "explained", "long recap",
                               "sung jinwoo"]))
    body = {
        "snippet": {"title": title, "description": desc, "tags": tags,
                    "categoryId": "24", "defaultLanguage": "hi"},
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
        log("quota ledger: " + quota_ledger.summary())
    except Exception as e:
        log("quota ledger skipped:", e)

    if thumb:
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumb))).execute()
            log("thumbnail set")
        except Exception as e:
            log("thumbnail skipped:", e)
    print("EXPLAINER_URL=https://youtu.be/" + vid)

if __name__ == "__main__":
    main()
