#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
YouTube Automation - Daily Episode Generator
Pipeline: LLM script -> Chinese-animation-style images -> edge-tts voiceover
          -> 1024x576 video (Ken Burns + subtitles) -> YouTube upload -> Drive backup
Run locally (test):  DRY_RUN=1 python generate_episode.py
Run in CI:           private run first, then set UPLOAD=1
"""
import os, sys, json, csv, time, random, base64, asyncio, subprocess
import urllib.request, urllib.parse
from pathlib import Path
from datetime import datetime

from llm_fallback import call_gemini, call_pollinations, gemini_available, gemini_long, pollinations_long

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
STATE_FILE = ROOT / "state" / "episodes.json"
EPISODES_CSV = ROOT / os.environ.get("EPISODES_CSV", "episodes_100.csv")
TOKEN_PATH = ROOT / "token.json"
PLAYLIST_ID = os.environ.get("PLAYLIST_ID", "").strip()  # optional override: if set, uses this playlist for ALL episodes
PLAYLIST_TITLE_CN = os.environ.get("PLAYLIST_TITLE_CN", "Chinese Animation Recaps").strip()
PLAYLIST_TITLE_JP = os.environ.get("PLAYLIST_TITLE_JP", "Japanese 2D Anime Recaps").strip()
STYLE = os.environ.get("STYLE", "japanese").strip().lower()
WORK.mkdir(exist_ok=True)

OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL   = os.environ.get("OPENROUTER_MODEL", "nvidia/nemotron-3-ultra-550b-a55b:free")
CF_ACCOUNT_ID      = os.environ.get("CF_ACCOUNT_ID", "").strip()
CF_API_TOKEN       = os.environ.get("CF_API_TOKEN", "").strip()
FALLBACK_MODELS    = [m for m in [
    "nvidia/nemotron-3-ultra-550b-a55b:free",
    "nvidia/nemotron-3.5-lightning:free",
    "baidu/ernie-5.5-flash-preview:free",
    "particle-ai/particle-1:free",
    "google/gemma-4-31b-it:free",
    "google/gemma-4-26b-a4b-it:free",
    "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
    "nvidia/nemotron-3.5-super-vl:free",
] ]
VOICE              = os.environ.get("TTS_VOICE", "en-IN-PrabhatNeural")  # deep male narrator (was Neerja female)
TTS_PITCH          = os.environ.get("TTS_PITCH", "+0Hz")  # natural male voice (was -25Hz: too deep)
TTS_RATE           = os.environ.get("TTS_RATE", "+10%")  # was -5% (too slow); 0.371 s/word -> 34500 words ~= 213 min
PRIVACY_STATUS     = os.environ.get("PRIVACY_STATUS", "private")  # safe default; set public when confident
UPLOAD             = os.environ.get("UPLOAD", "1") == "1"
PREGEN             = os.environ.get("PREGEN", "0") == "1"   # render only, hold for scheduled 10:00 PKT upload
DRY_RUN            = os.environ.get("DRY_RUN", "0") == "1"
EPISODE_OVERRIDE   = os.environ.get("EPISODE_INDEX", "").strip()  # force a specific episode id
EPISODE_TOPIC      = os.environ.get("EPISODE_TOPIC", "").strip()   # TREND-BASED: one-off trending topic override (no csv edit)
EPISODE_MORAL      = os.environ.get("EPISODE_MORAL", "").strip()   # moral for EPISODE_TOPIC override

W, H, FPS = 1024, 576, 25
# Long-form workflows set EP_IMAGES=260 (was 40). CF FLUX is tried first, then
# the free Pollinations tier paces ~1 image / 46s, so 260 images take ~3.5h of
# the 6h job budget and 5 longs still finish inside the 24h pregen window.
N_IMAGES = int(os.environ.get("EP_IMAGES", "20") or "20")
# Metadata JSON asks the LLM for a few prompts; 200+ prompts do not fit in one
# reply, so the rest are generated in batches after the narration is written.
META_IMAGE_PROMPTS = int(os.environ.get("META_IMAGE_PROMPTS", "16") or "16")
IMAGE_PROMPT_BATCH = int(os.environ.get("IMAGE_PROMPT_BATCH", "40") or "40")
# Narration length floor. The default 5,000 words is a ~45 min video; the
# long-form job sets MIN_WORDS=29000 (~3.5-4 h at ~0.435 s/word for this voice).
MIN_WORDS = int(os.environ.get("MIN_WORDS", "5000") or "5000")
# Optional hard floor: refuse to upload when the finished narration audio is
# shorter than this many minutes (0 = off). The long-form job sets 210.
MIN_DURATION_MIN = int(os.environ.get("MIN_DURATION_MIN", "0") or "0")
BGM_TRACK = os.environ.get("BGM_TRACK", "epic_ambient")   # which looping bgm gets mixed in
BRAND_TEXT = os.environ.get("BRAND_TEXT", "").strip()      # optional brand text overlay
REVIEW = os.environ.get("REVIEW", "0") == "1"             # keep renders for manual review, skip upload
PENDING_DIR = ROOT / "pending_review"

# ---------------------------------------------------------------- helpers

def log(*a):
    print(f"[{datetime.now():%H:%M:%S}]", *a, flush=True)

def load_episode():
    if EPISODE_OVERRIDE:
        rows = list(csv.DictReader(open(EPISODES_CSV, encoding="utf-8")))
        row = next((r for r in rows if r["id"] == EPISODE_OVERRIDE), None)
        if not row:
            sys.exit(f"EPISODE_INDEX {EPISODE_OVERRIDE} not found in episodes.csv")
        return row
    if EPISODE_TOPIC:
        # TREND-BASED / one-off topic mode (used by self-dev workflow trend picker)
        return {
            "id": EPISODE_OVERRIDE or "special",
            "topic": EPISODE_TOPIC,
            "moral": EPISODE_MORAL or "Wonder is the beginning of wisdom",
        }
    rows = list(csv.DictReader(open(EPISODES_CSV, encoding="utf-8")))
    assert rows, "episodes.csv empty"
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"next_id": rows[0]["id"], "done": []}
    row = next((r for r in rows if r["id"] == state.get("next_id")), rows[0])
    return row

def mark_done(ep_id):
    state = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {"next_id": None, "done": []}
    done = state.get("done", [])
    if ep_id not in done:
        done.append(ep_id)
    rows = list(csv.DictReader(open(EPISODES_CSV, encoding="utf-8")))
    ids = [r["id"] for r in rows]
    nxt = ids[(ids.index(ep_id) + 1) % len(ids)]  # cycle
    STATE_FILE.write_text(json.dumps({"next_id": nxt, "done": done}, indent=2, ensure_ascii=False))
    log(f"state -> next episode id = {nxt}")

# ---------------------------------------------------------------- 1. script

def _call_llm_once(model, sys_prompt, user_prompt):
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": sys_prompt},
                     {"role": "user", "content": user_prompt}],
        "temperature": 0.9,
        "max_tokens": 13500,
        "reasoning": {"enabled": False},
    }).encode()

    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/NO-NAME7861/youtube-automation",
            "X-Title": "YouTube Automation",
        })
    with urllib.request.urlopen(req, timeout=240) as r:
        resp = json.loads(r.read())

    content = None
    try:
        content = resp["choices"][0]["message"]["content"]
    except Exception:
        raise RuntimeError("unexpected LLM payload: " + json.dumps(resp)[:1500])
    if not content:
        raise RuntimeError("empty content: " + json.dumps(resp)[:1500])

    content = content.strip()
    start = content.find("{")
    if start == -1:
        raise RuntimeError("no JSON in reply: " + content[:1500])
    # robust extraction: raw_decode (eats trailing garbage) + escape lone backslashes
    import re as _re
    decoder = json.JSONDecoder(strict=False)
    payload = content[start:]
    try:
        obj, _ = decoder.raw_decode(payload)
        return obj
    except Exception:
        fixed = _re.sub(r'\\(?!["\\/bfnrtu])', r'\\\\', payload)
        try:
            obj, _ = decoder.raw_decode(fixed)
            return obj
        except Exception:
            end = payload.rfind("}")
            if end <= 0:
                raise RuntimeError("no JSON in reply: " + content[:1500])
            return json.loads(fixed[:fixed.rfind("}") + 1], strict=False)


def _long_metadata_prompt(row, n_prompts=None):
    n_prompts = int(n_prompts or min(N_IMAGES, META_IMAGE_PROMPTS))
    return f"""Create YouTube metadata for one anime recap episode.

Topic: {row['topic']}
Moral: {row['moral']}

Return ONLY a JSON object with these keys:
 "title": max 70 chars, strong curiosity hook at the START, concrete and vivid,
    no generic suffix. Trending phrasing right now: weakling-to-god arcs, bullied-to-OP
    reversals, quirky cause-effect twists ("Sword Ate Its Master" style), manhwa
    "loved her... UNTIL..." turns - lean the wording toward one of those patterns,
 "description": max 1000 chars. Write it in three parts: (1) a 2-sentence hook that
    names the exact situation and stakes, (2) a spoiler-free 4-6 sentence beat-by-beat
    summary of the story covering its beginning, the turning point and the ending, so a
    reader knows exactly what happens, (3) one line for the moral, one line saying the
    video features AI-generated visuals and AI narration, and a subscribe CTA.
 "tags": array of max 15 tags,
 "moral": one sentence,
 "image_prompts": array of exactly {n_prompts} prompts. Each must be ONE SPECIFIC
    moment from the story (a concrete action, object, place or confrontation), written
    in 15-30 words naming the subject, the setting and the lighting. Never generic
    phrases like "cinematic anime scene"; never repeat the same moment twice.
 "thumbnail_prompt": one dramatic 16:9 thumbnail prompt,
 "thumbnail_text": 2-3 ALL-CAPS words for the thumbnail, max 18 chars.
No markdown, no extra keys."""


def _clean_image_prompts(seq):
    """Normalised, de-duplicated list of non-trivial prompt strings."""
    out, seen = [], set()
    for p in (seq if isinstance(seq, (list, tuple)) else []):
        if not isinstance(p, str):
            continue
        p = " ".join(p.split())
        if len(p) < 12:
            continue
        k = p.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(p)
    return out


def _generic_image_prompts(topic, start, count):
    """Deterministic varied fallback scenes so a long video never runs short of frames."""
    scenes = [
        "lone hero standing on a cliff at dawn, wind whipping a torn cloak, distant kingdom below",
        "close-up of a furious villain with glowing eyes, dark aura crackling around his shoulders",
        "two rivals clashing blades in a moonlit courtyard, sparks flying, blurred onlookers behind",
        "quiet tense dialogue between two characters inside a candle-lit wooden room",
        "flashback memory dissolving into golden light, silhouettes of the past in the mist",
        "hero training under a waterfall at sunrise, muscles tensed, spray rising in the air",
        "shocked crowd watching a glowing energy pillar split the stormy sky above a city",
        "abandoned village at dusk, torn banners, embers drifting in the wind",
        "hero kneeling in the rain holding a broken sword, lightning flashing behind him",
        "triumphant hero standing on a marble balcony, loyal allies cheering below",
        "mysterious masked figure waiting in a shadowy alley, single lantern glowing",
        "massive ancient beast awakening inside a crystal cave, shards of light floating",
        "hero and companion walking through a cherry blossom valley, petals falling slowly",
        "extreme close-up of a hand gripping a glowing artifact, runes reflecting on a face",
        "final duel at the edge of a shattered floating island above the clouds",
        "soft close-up of determined eyes with a glowing sigil reflected in the pupil",
        "lone traveler crossing a desert of black sand under two moons",
        "rooftop chase across old tiled roofs at night, lanterns swinging in the wind",
    ]
    return [f"{scenes[(start + k) % len(scenes)]}, story moment {start + k + 1} "
            f"of {topic}, dramatic cinematic lighting" for k in range(count)]


def _fill_image_prompts(meta, row, narration=""):
    """Top up meta['image_prompts'] to exactly N_IMAGES unique story prompts.

    One metadata JSON reply cannot carry 200+ detailed scene prompts inside the
    model output budget, so the extras are requested in small Gemini batches
    (grounded in the finished narration) and any leftovers are filled with
    varied anime scene templates. Never leaves the video with fewer images.
    """
    topic = row.get("topic", "the episode")
    moral = row.get("moral", "")
    prompts = _clean_image_prompts(meta.get("image_prompts"))[:N_IMAGES]
    if len(prompts) >= N_IMAGES:
        meta["image_prompts"] = prompts
        return prompts

    excerpt = " ".join((narration or "").split())[:3000]
    batch = max(4, min(IMAGE_PROMPT_BATCH, N_IMAGES - len(prompts)))
    fails = 0
    while len(prompts) < N_IMAGES and fails < 4:
        need = N_IMAGES - len(prompts)
        take = min(batch, need)
        recent = "\n".join(f"- {p}" for p in prompts[-12:]) or "- (none yet)"
        ask = (
            f"Generate {take} MORE unique anime image prompts for a YouTube anime recap video.\n"
            f"Topic: {topic}\nMoral: {moral}\nTitle: {meta.get('title', topic)}\n"
            f"Opening of the story: {excerpt}\n\n"
            f"Already planned scenes (do NOT repeat these or reuse their ideas):\n{recent}\n\n"
            "Each prompt must be ONE SPECIFIC visual moment (a concrete action, object, place or "
            "confrontation), 15-25 words, naming the subject, the setting and the lighting. Mix wide "
            "establishing shots, dramatic close-ups, fight beats, quiet dialogue moments, "
            "flashbacks and symbolic/landscape shots. Never use generic filler like "
            "'cinematic anime scene'. "
            f'Return ONLY a JSON object: {{"image_prompts": ["...", ...]}} with exactly {take} strings.'
        )
        try:
            data = call_gemini(
                "You write vivid, original anime scene prompts. Reply ONLY with valid JSON.",
                ask, temperature=0.9, max_tokens=8000, expect_json=True)
            got = _clean_image_prompts((data or {}).get("image_prompts") if isinstance(data, dict) else [])
            seen = {p.lower() for p in prompts}
            fresh = [p for p in got if p.lower() not in seen]
            if fresh:
                prompts.extend(fresh[:need])
                fails = 0
                log(f"image prompts: +{min(len(fresh), need)} -> {len(prompts)}/{N_IMAGES}")
            else:
                fails += 1
                batch = max(10, batch // 2)
                log(f"image prompt batch returned no new prompts ({len(got)} raw) - retry with batch {batch}")
        except Exception as e:
            fails += 1
            batch = max(10, batch // 2)
            log(f"image prompt batch failed ({str(e)[:120]}) - retry with batch {batch}")
    if len(prompts) < N_IMAGES:
        left = N_IMAGES - len(prompts)
        log(f"image prompts: filling {left} remaining with varied fallback scene templates")
        prompts.extend(_generic_image_prompts(topic, len(prompts), left))
    meta["image_prompts"] = prompts[:N_IMAGES]
    return meta["image_prompts"]


def _generate_long_form(sys_prompt, row):
    """Metadata JSON first, then a chunked narration long enough for 3h+.

    Sending a 24k-word narration inside one JSON reply is impossible for the
    free tiers, so the long format splits the job: a small metadata call plus
    ~1200-word narration chunks with continuity.
    """
    topic = row.get("topic", "the episode")
    moral = row.get("moral", "Every choice writes a new destiny.")
    n_meta_prompts = min(N_IMAGES, META_IMAGE_PROMPTS)
    meta = None
    if gemini_available():
        try:
            meta = call_gemini(sys_prompt, _long_metadata_prompt(row, n_meta_prompts),
                               temperature=0.8, max_tokens=10000)
            log("long-form metadata via Gemini")
        except Exception as e:
            log(f"Gemini metadata failed: {str(e)[:160]}")
    if not isinstance(meta, dict):
        meta = call_pollinations(sys_prompt, _long_metadata_prompt(row, n_meta_prompts),
                                 temperature=0.8, max_tokens=1600)
        log("long-form metadata via Pollinations")
    if not isinstance(meta, dict):
        raise RuntimeError("metadata is not a JSON object")
    meta.setdefault("title", topic[:70])
    meta.setdefault("description", f"{topic} - full story explained. AI-generated visuals and AI narration.")
    meta.setdefault("tags", ["anime recap", "story explained", "hindi story", "transmigration"])
    meta.setdefault("moral", moral)
    meta.setdefault("thumbnail_prompt", f"dramatic YouTube thumbnail for {topic}, cinematic lighting")
    # Keep the few prompts the metadata call returned; the remaining prompts up
    # to N_IMAGES are generated in batches once the narration exists (see
    # _fill_image_prompts, called from call_llm).
    meta["image_prompts"] = _clean_image_prompts(meta.get("image_prompts"))

    narration_prompt = (
        f"Write the complete narration for one YouTube anime recap episode.\n"
        f"Topic: {topic}\nMoral: {moral}\n\n"
        "STYLE: Roman Urdu + English + Hindi mixed, written in Latin letters only "
        "(no Devanagari, no Urdu script), one deep, low-pitched male storyteller voice, the way "
        "popular Pakistani YouTube storytelling channels speak.\n\n"
        "DETAILED WRITING RULES - these matter more than anything else:\n"
        "* Explain EVERYTHING. The smallest thing - a glance, a folded letter, a "
        "flickering lamp, a pause in someone's voice - must be described and given "
        "meaning. Never let a detail pass unexplained.\n"
        "* Every scene must be fully staged: where it happens, the time of day, the "
        "light, the weather, the sounds and smells, who is present, what each person "
        "is physically doing, and what each one is thinking and feeling inside.\n"
        "* Every action needs a cause and a consequence. Before an action, say what "
        "pushed the character to it; after it, show exactly what changed because of it.\n"
        "* NEVER summarise and NEVER skip time. Phrases like 'kuch din guzar gaye' or "
        "'uske baad sab theek ho gaya' are forbidden - dramatise those moments instead.\n"
        "* Use full dialogue scenes: the line as spoken, the silence before it, the "
        "reaction after it, and what the listener understood versus what was meant.\n"
        "* Plant small objects and lines early and pay them off later; when they "
        "return, remind the reader of the first time and explain why it now matters.\n"
        "* Build each arc slowly: setup, desire, obstacle, attempt, failure, lesson, "
        "a harder second attempt, then the resolution.\n"
        "* Close every arc with the moral, explained in the character's own terms.\n\n"
        f"STRUCTURE: 55-75 scenes. Minimum total length: {MIN_WORDS} words."
    )
    narration = ""
    if gemini_available():
        try:
            narration = gemini_long(narration_prompt, target_words=MIN_WORDS + 2500,
                                    chunk_words=1500, log=log)
            log("long-form narration via Gemini chunks")
        except Exception as e:
            log(f"Gemini long narration failed: {str(e)[:160]}")
    # Models often undershoot the per-chunk word count; give Gemini up to five
    # continuation passes before spending 20+ slow Pollinations calls.
    for extra_pass in range(5):
        if len(narration.split()) >= MIN_WORDS or not gemini_available():
            break
        try:
            more = gemini_long(
                narration_prompt,
                target_words=MIN_WORDS + 800 - len(narration.split()),
                chunk_words=1500, log=log, prefix_text=narration)
            if more.strip():
                narration = (narration.rstrip() + "\n\n" + more).strip()
                log(f"Gemini narration extension {extra_pass + 1} -> "
                    f"{len(narration.split())} words")
        except Exception as e:
            log(f"Gemini narration extension failed: {str(e)[:160]}")
            break
    if len(narration.split()) < MIN_WORDS:
        try:
            need = MIN_WORDS + 800 - len(narration.split())
            more = pollinations_long(narration_prompt, target_words=need,
                                     chunk_words=850, log=log,
                                     prefix_text=narration)
            narration = (narration.rstrip() + "\n\n" + more).strip()
            log("long-form narration via Pollinations chunks -> "
                f"{len(narration.split())} words")
        except Exception as e:
            log(f"Pollinations long narration failed: {str(e)[:160]}")
    if len(narration.split()) < MIN_WORDS:
        raise RuntimeError(f"long narration too short: {len(narration.split())} words")
    meta["narration"] = narration
    return meta


def _generate_once(sys_prompt, user_prompt, row=None):
    """Fast pass over OpenRouter free models, then Gemini, then Pollinations.

    One attempt per model (no 60s sleeps): a 429 on one model almost always means
    the whole free tier is capped, so waiting only burns the job timeout.
    """
    if MIN_WORDS >= 12000:
        # The 3-hour format cannot fit in one JSON reply; use the split path.
        return _generate_long_form(sys_prompt, row)
    models = [OPENROUTER_MODEL] + [m for m in FALLBACK_MODELS if m != OPENROUTER_MODEL]
    failures = []
    for model in models:
        try:
            ep = _call_llm_once(model, sys_prompt, user_prompt)
            log(f"LLM OK via {model}")
            return ep
        except Exception as e:
            log(f"model {model} failed: {str(e)[:120]}")
            failures.append(f"{model}: {e}")
    if gemini_available():
        for attempt in range(2):
            try:
                ep = call_gemini(sys_prompt, user_prompt, temperature=0.9, max_tokens=13500)
                log(f"LLM OK via Gemini fallback (attempt {attempt + 1})")
                return ep
            except Exception as e:
                log(f"Gemini attempt {attempt + 1} failed: {str(e)[:160]}")
                failures.append(f"gemini: {e}")
                if attempt == 0:
                    time.sleep(20)
    else:
        failures.append("gemini: GEMINI_API_KEY not set")

    # No-key chunked fallback: metadata JSON first, then narration in ~850-word
    # chunks (Pollinations anonymous tier is rate-limited to 1 reply / 45s).
    topic = (row or {}).get("topic", "the episode")
    moral = (row or {}).get("moral", "Every choice writes a new destiny.")
    try:
        meta_prompt = user_prompt + (
            "\n\nReturn ONLY a JSON object with keys title, description, tags, moral, "
            "image_prompts, thumbnail_prompt, thumbnail_text. Do NOT include narration."
        )
        meta = call_pollinations(sys_prompt, meta_prompt, temperature=0.8, max_tokens=1200)
        if not isinstance(meta, dict):
            raise RuntimeError("metadata is not a JSON object")
        meta.setdefault("title", topic[:70])
        meta.setdefault("description", f"{topic} - full story explained. AI-generated visuals and AI narration.")
        meta.setdefault("tags", ["anime recap", "story explained", "hindi story", "transmigration"])
        meta.setdefault("moral", moral)
        meta.setdefault("thumbnail_prompt", f"dramatic YouTube thumbnail for {topic}, cinematic lighting, high contrast")
        meta["image_prompts"] = _clean_image_prompts(meta.get("image_prompts"))
        narration = pollinations_long(user_prompt, target_words=MIN_WORDS + 500, chunk_words=850, log=log)
        meta["narration"] = narration
        meta["moral"] = meta.get("moral") or moral
        log("LLM OK via Pollinations chunked fallback")
        return meta
    except Exception as e:
        log(f"Pollinations fallback failed: {str(e)[:200]}")
        failures.append(f"pollinations: {e}")
    sys.exit("All LLM providers failed:\n" + "\n\n".join(failures))

def call_llm(row):
    track = (row.get("track") or STYLE or "japanese").strip().lower()
    if track == "chinese" or STYLE == "chinese":
        style_req = "Chinese-animation (xianxia/wuxia) style"
        thumbnail_desc = "Chinese-animation (xianxia/wuxia) style"
        recap_label = "Chinese Animation Recap"
        sys_topic = "Chinese animation recap"
    else:
        style_req = "Japanese 2D anime style (modern shoujo/shonen, studio-quality cel shading)"
        thumbnail_desc = "Japanese 2D anime style (modern shoujo/shonen)"
        recap_label = "Japanese 2D Anime Recap"
        sys_topic = "Japanese 2D anime recap"
    sys_prompt = (
        f"You are a veteran YouTube scriptwriter for the '{sys_topic}' niche. "
        f"You write vivid, original retellings in that style and ALWAYS end with a clear moral. "
        "Reply ONLY with valid JSON, no markdown fences."
    )
    user_prompt = f"""Write one complete episode in this exact JSON shape:
{{
 "title": "concise YouTube title with a STRONG curiosity hook at the start, max 70 chars. Concrete, vivid, meme-y phrasing like: 'Underdog Who X'd To Y' / 'Broke Carpenter Outfoxed The Demon King' / 'Weak Cultivator Refused Heaven's Throne'. NEVER academic-sounding titles. Do NOT add a generic suffix like 'Japanese 2D Anime Recap' or 'Chinese Animation Recap' - the title must stand alone like a Netflix show title, be unique, and never look templated. MORAL in brackets optional",
 "description": "2-3 sentences hook + 1 line moral + line: This video features AI-generated visuals and AI narration. + subscribe CTA, max 1000 chars",
 "tags": ["max 15 tags"],
 "moral": "one sentence",
 "narration": "{MIN_WORDS + 500}-{MIN_WORDS + 1500} words continuous narration, written in a Roman Urdu + English + Hindi mixed style (native-written Roman Urdu sentences with English/Hindi verb phrases - like popular Pakistani YouTube storytelling: 'agar aap ne suno to...', 'wo larki sach mein hero ban gyi'). Suited for one deep male voice. Devanagari script NOT used. ABSOLUTE MINIMUM {MIN_WORDS + 300} words, NEVER fewer. Structure it in 14-18 scenes with slow pacing, dramatic peaks, quiet contemplation, and emotional beats. DETAIL IS MANDATORY: explain every small thing - the place, the light, the sounds, what each person thinks and feels, why they act, and what it costs them. Never summarise, never skip time, never gloss over a moment; stage it fully. Every scene should land emotionally. MUST end with the explicit moral.",
 "image_prompts": ["{N_IMAGES} SHORT prompts, each: {style_req}, cinematic, dramatic lighting, <scene description>"],
 "thumbnail_prompt": "one dramatic prompt for a 16:9 thumbnail in {thumbnail_desc}",
 "thumbnail_text": "2-3 ALL-CAPS words for the thumbnail, max 18 characters, a COMPLETE punchy phrase that creates curiosity (e.g. 'CURSED CAT', 'DEAF VIOLINIST', 'BROKE CARPENTER'). Never a cut-off sentence fragment, never the channel name, never generic words like AI/ANIME/RECAP"
}}

Episode brief (topic + moral):
Title seed: {row['topic']}
Moral: {row['moral']}"""

    ep = _generate_once(sys_prompt, user_prompt, row)

    # Enforce the length floor. First try the no-key chunked continuation (does
    # not burn OpenRouter quota); only then ask OpenRouter for an expansion pass.
    words = len((ep.get("narration") or "").split())
    if words < MIN_WORDS:
        need = MIN_WORDS + 400 - words
        ext_prompt = (
            f"Continue this episode narration seamlessly to its conclusion. "
            f"Topic: {row['topic']}. Moral: {row['moral']}. "
            "Style: Roman Urdu + English + Hindi mixed, one deep male voice. "
            f"Write the next ~{need} words. Do not repeat or summarise; "
            "finish the story and end with the explicit moral."
        )
        if gemini_available():
            try:
                extra = gemini_long(ext_prompt, target_words=need, chunk_words=1500,
                                    log=log, prefix_text=ep.get("narration") or "")
                if extra.strip():
                    ep["narration"] = (ep.get("narration") or "").rstrip() + "\n\n" + extra
                    words = len(ep["narration"].split())
                    log(f"Gemini continuation -> {words} words")
            except Exception as e:
                log(f"Gemini continuation failed: {str(e)[:160]}")
        if words < MIN_WORDS:
            try:
                need2 = MIN_WORDS + 400 - words
                extra = pollinations_long(ext_prompt, target_words=need2, chunk_words=850,
                                          log=log, prefix_text=ep.get("narration") or "")
                ep["narration"] = (ep.get("narration") or "").rstrip() + "\n\n" + extra
                words = len(ep["narration"].split())
                log(f"Pollinations continuation -> {words} words")
            except Exception as e:
                log(f"Pollinations continuation failed: {str(e)[:160]}")
    for attempt in range(2):
        if words >= MIN_WORDS:
            break
        log(f"narration only {words} words (< {MIN_WORDS}); asking OpenRouter to expand (pass {attempt + 1})")
        expand_prompt = user_prompt + (
            f"\n\nIMPORTANT: Your previous draft had only {words} words of narration. "
            f"Rewrite the COMPLETE episode JSON. The narration MUST be AT LEAST {MIN_WORDS + 500} words "
            "(aim 5500-6200). Expand every scene: sensory detail, character interiority, dialogue, "
            "quiet beats, rising tension. Do NOT summarize. Do NOT shorten any scene."
        )
        try:
            ep2 = _generate_once(sys_prompt, expand_prompt, row)
        except SystemExit as e:
            log(f"expansion pass failed ({e}); keeping previous narration")
            break
        w2 = len((ep2.get("narration") or "").split())
        log(f"expansion pass {attempt + 1}: {w2} words")
        if w2 > words:
            ep, words = ep2, w2
    if words < MIN_WORDS:
        log(f"WARNING: narration still only {words} words after retries "
            f"(target {MIN_WORDS}) - video will be shorter than planned")
    # Top up the scene prompts to N_IMAGES (story-grounded batches + template padding).
    ep["image_prompts"] = _fill_image_prompts(ep, row, ep.get("narration") or "")
    # 2-3 word thumbnail hook: the model usually returns it; otherwise take the
    # first words of the title so the thumbnail is never text-less.
    hook = (ep.get("thumbnail_text") or "").strip().upper()
    if not hook:
        hook = " ".join((ep.get("title") or row.get("topic", "")).split("|")[0].split()[:3]).upper()
    ep["thumbnail_text"] = hook[:20]
    return ep

# ---------------------------------------------------------------- 2. images

def make_synthetic_image(dest, idx):
    """Quota-proof fallback: FFmpeg-only moody xianxia gradient, no network, no API.
    Guarantees a full video even when CF Workers AI is 429-ing and Pollinations is down.
    No ``noise`` filter: on 16-bit gradients it produces full-frame TV static."""
    palettes = [
        ("0x1a0f2e", "0x4a2c5a", "0xc94f32"),
        ("0x0f1d3d", "0x274060", "0x4a8f8f"),
        ("0x241424", "0x45224a", "0xe0a526"),
        ("0x081c2b", "0x1c3d4a", "0x3fa7a0"),
        ("0x1b1122", "0x3d1f3f", "0xc95e5e"),
    ]
    c0, c1, c2 = palettes[idx % len(palettes)]
    vf = (f"gradients=s={W}x{H}:nb_colors=3:c0={c0}:c1={c1}:c2={c2}:speed=0.0,"
          f"format=rgb24,vignette=PI/4.8")
    r = subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", vf,
                        "-frames:v", "1", "-q:v", "2", str(dest)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode == 0 and Path(dest).exists() and Path(dest).stat().st_size > 2000:
        log("synthetic gradient image:", Path(dest).name)
        return True
    return False

def _cf_image(prompt, dest, seed):
    import base64
    payload = json.dumps({"prompt": prompt}).encode()
    req = urllib.request.Request(
        f"https://api.cloudflare.com/client/v4/accounts/{CF_ACCOUNT_ID}/ai/run/@cf/black-forest-labs/flux-1-schnell",
        data=payload, method="POST",
        headers={"Authorization": f"Bearer {CF_API_TOKEN}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        resp = json.loads(r.read())
    img_b64 = resp.get("result", {}).get("image")
    if not img_b64:
        raise RuntimeError("CF AI failed: " + json.dumps(resp)[:500])
    dest.write_bytes(base64.b64decode(img_b64))
    return True

def _pollinations_image(prompt, dest, seed):
    url = ("https://image.pollinations.ai/prompt/" + urllib.parse.quote(prompt)
           + f"?width={W}&height={H}&nologo=true&seed={seed}")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=180) as r:
        data = r.read()
    if len(data) <= 20_000:
        raise RuntimeError(f"pollinations too small: {len(data)} bytes")
    dest.write_bytes(data)
    return True

def gen_image(prompt, dest, seed):
    """One image: Cloudflare FLUX -> free Pollinations (paced) -> named models.

    Delegates to build_explainer.cf_image so both long-video pipelines share the
    same rate-limit pacing, retries and image validation. Returns False when no
    source worked; the caller then fills with synthetic gradients.
    """
    try:
        from build_explainer import cf_image as _shared_image
        if _shared_image(prompt, dest, seed):
            return True
    except Exception as e:
        log(f"shared image pipeline failed: {str(e)[:100]}")
    return False

# ---------------------------------------------------------------- 3. voice

def run_tts(text_file, mp3, srt):
    cmd = [sys.executable, "edge_tts_shim.py", "--file", str(text_file),
           "--write-media", str(mp3), "--write-subtitles", str(srt),
           "--voice", VOICE, f"--rate={TTS_RATE}", f"--pitch={TTS_PITCH}"]
    subprocess.run(cmd, check=True)

def media_duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)]).decode().strip()
    return float(out)

# ---------------------------------------------------------------- 4. video

KZ_IN  = "z='min(zoom+0.0011,1.18)'"          # zoom in
KZ_OUT = "z='if(eq(on,1),1.18,max(1.001,zoom-0.0016))'"  # zoom out

def make_segment(img, seg, d, zoom_in):
    frames = max(int(d * FPS), FPS)
    # Spread the Ken Burns zoom across the WHOLE segment (with 40 images a
    # segment was ~6 min but the fixed step hit 1.18 zoom after 6.5s and then
    # froze; with 260 images each segment is ~55s and still moves end to end).
    if frames > 1:
        step = 0.18 / (frames - 1)
        z = (f"z='min(1+{step:.7f}*on,1.18)'" if zoom_in
             else f"z='max(1.18-{step:.7f}*on,1.0)'")
    else:
        z = KZ_IN if zoom_in else KZ_OUT
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
          f"zoompan={z}:d={frames}:s={W}x{H}:fps={FPS},"
          f"eq=brightness=0.0,format=yuv420p")
    cmd = ["ffmpeg", "-y", "-loop", "1", "-i", str(img), "-t", f"{d:.3f}",
           "-vf", vf, "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
           "-crf", "27", str(seg)]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def mix_narration_with_bgm(audio, bgm_name="epic_ambient"):
    """Mix narration with looping ambient BGM at low volume."""
    bgm = ROOT / "assets" / "music" / f"{bgm_name}.mp3"
    if not bgm.exists():
        log(f"BGM missing ({bgm_name}) - skipping mix")
        return audio
    dur = media_duration(audio)
    mixed = WORK / "narration_mix.mp3"
    fade_end = max(0.1, dur - 6)
    subprocess.run([
        "ffmpeg", "-y", "-stream_loop", "-1", "-i", str(bgm), "-i", str(audio),
        "-filter_complex",
        f"[1:a]volume=1.0[n];[0:a]volume=0.40,"
        f"afade=t=in:st=0:d=6,afade=t=out:st={fade_end:.2f}:d=6[m];"
        f"[n][m]amix=inputs=2:duration=first:dropout_transition=2,"
        f"loudnorm[a]",
        "-map", "[a]", "-c:a", "libmp3lame", "-q:a", "3", str(mixed)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log("BGM mixed with narration (volume 0.40 = 40% + loudnorm)")
    return mixed

def build_video(image_paths, audio, srt, out_mp4, thumb):
    audio = mix_narration_with_bgm(audio, BGM_TRACK)
    total = media_duration(audio)
    per = total / len(image_paths)
    segs = []
    for i, img in enumerate(image_paths):
        seg = WORK / f"seg_{i:02d}.mp4"
        make_segment(img, seg, per, zoom_in=(i % 2 == 0))
        segs.append(seg)
        log(f"segment {i + 1}/{len(image_paths)} done ({per:.1f}s)")

    list_file = WORK / "concat.txt"
    list_file.write_text("\n".join(f"file '{s.as_posix()}'" for s in segs))
    concat = WORK / "concat.mp4"
    subprocess.run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(list_file),
                    "-c", "copy", str(concat)], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # A 3-hour render produces several GB of segments. Drop them right after
    # concat so the final subtitle pass cannot run the runner out of disk.
    for s in segs:
        try:
            s.unlink()
        except FileNotFoundError:
            pass
    log("segment files removed after concat")

    sub_style = ("FontName=Noto Sans Devanagari,FontSize=16,Bold=-1,PrimaryColour=&H00FFFFFF,"
                 "OutlineColour=&H00000000,BorderStyle=4,Outline=2,Shadow=0,MarginV=22")
    subprocess.run(["ffmpeg", "-y", "-i", str(concat), "-i", str(audio),
                    "-vf", f"subtitles={srt.as_posix()}:force_style='{sub_style}'",
                    "-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                    "-c:a", "aac", "-b:a", "128k", "-shortest", str(out_mp4)],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        concat.unlink()
    except FileNotFoundError:
        pass
    log("concat file removed after final encode")
    if BRAND_TEXT:
        bfont = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if Path(bfont).exists():
            bout = out_mp4.with_suffix(".brand.mp4")
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(out_mp4),
                 "-vf", f"drawtext=text='{BRAND_TEXT}':fontfile={bfont}:fontsize=40:fontcolor=white:x=(w-text_w)/2:y=h-70:box=1:boxcolor=black@0.7:boxborderw=16",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "24", "-c:a", "copy", str(bout)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            bout.replace(out_mp4)
            log("brand overlay applied:", BRAND_TEXT)
    log("video ready:", out_mp4)

# ---------------------------------------------------------------- 5. upload

def youtube_upload(ep, mp4, thumbnail):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
              "https://www.googleapis.com/auth/youtube"]
    if not TOKEN_PATH.exists():
        sys.exit("token.json missing - run get_token.py first")
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

    try:
        import quota_ledger
        if not quota_ledger.can_upload(1):
            log("quota exhausted - upload skipped; state will not advance")
            log("quota ledger: " + quota_ledger.summary())
            return None
    except Exception as e:
        log("quota pre-check skipped:", e)

    default_desc = ep["description"].rstrip()
    footer = (
        "\n\n- Motion Draft Studio\n\n"
        "?? Subscribe for daily recaps\n"
        "?? Chinese animation & Japanese 2D anime stories in English narration\n\n"
        "?? Recommended reads this week (affiliate):\n"
        "  * RE:ZERO - Re:Zero Light Novel Volume 1 on Amazon - https://www.amazon.com/?tag=motiondraft-20\n"
        "  * Frieren: Beyond Journey's End - Vol 1 - https://www.amazon.com/?tag=motiondraft-20\n"
        "  * Mushoku Tensei - Isekai Anthology - https://www.amazon.com/?tag=motiondraft-20\n"
        "  * The Eminence in Shadow - Vol 1 - https://www.amazon.com/?tag=motiondraft-20\n\n"
        "?? This video contains AI-generated visuals and an AI-generated voiceover.\n\n"
        "Playlist: https://www.youtube.com/playlist?list=PLJ8DOidoftZM\n\n"
        "#ChineseAnimationRecap #Japanese2DAnimeRecap #MotionDraftStudio #AnimationRecap #NovelRecap"
    )
    full_desc = (default_desc + footer)[:5000]

    body = {
        "snippet": {
            "title": ep["title"][:100],
            "description": full_desc,
            "tags": ep.get("tags", [])[:15],
            "categoryId": "24",  # Entertainment
            "defaultLanguage": "en",
        },
        "status": {
            "privacyStatus": PRIVACY_STATUS,
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(str(mp4), chunksize=16 * 1024 * 1024, resumable=True,
                            mimetype="video/mp4")
    log("uploading to YouTube ...")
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
        quota_ledger.record_upload(units=1700)  # insert + thumbnail.set + playlist insert
        log("quota ledger: " + quota_ledger.summary())
    except Exception as e:
        log("quota ledger skipped:", e)

    if thumbnail and Path(thumbnail).exists():
        try:
            yt.thumbnails().set(videoId=vid, media_body=MediaFileUpload(str(thumbnail))).execute()
            log("thumbnail set")
        except Exception as e:
            log("thumbnail set skipped (channel likely lacks custom thumbnail permission):", e)
    return vid

def drive_backup(mp4):
    # Optional: needs token_drive.json (separate token, Drive scope only -
    # Google forbids mixing YouTube and Drive scopes in one consent)
    drive_token = ROOT / "token_drive.json"
    if not drive_token.exists():
        log("drive backup skipped - token_drive.json not present (optional)")
        return
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload
    SCOPES = ["https://www.googleapis.com/auth/drive.file"]
    creds = Credentials.from_authorized_user_file(str(drive_token), SCOPES)
    drive = build("drive", "v3", credentials=creds, cache_discovery=False)
    q = "name='YouTubeAutomation' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    folders = drive.files().list(q=q, fields="files(id)").execute().get("files", [])
    if folders:
        fid = folders[0]["id"]
    else:
        fid = drive.files().create(body={"name": "YouTubeAutomation",
                                          "mimeType": "application/vnd.google-apps.folder"},
                                    fields="id").execute()["id"]
    drive.files().create(body={"name": Path(mp4).name, "parents": [fid]},
                         media_body=MediaFileUpload(str(mp4)),
                         fields="id").execute()
    log("backed up to Google Drive /YouTubeAutomation")

# ---------------------------------------------------------------- playlist

def playlist_for(track):
    """Return the playlist ID for given track ("chinese" or "japanese"), creating it if missing."""
    if PLAYLIST_ID:
        return PLAYLIST_ID
    title = PLAYLIST_TITLE_CN if track == "chinese" else PLAYLIST_TITLE_JP
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
              "https://www.googleapis.com/auth/youtube"]
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    try:
        # find existing by listing mine
        resp = yt.playlists().list(part="snippet", mine=True, maxResults=50).execute()
        for item in resp.get("items", []):
            if item["snippet"]["title"] == title:
                return item["id"]
        # create if missing
        desc = ("Chinese animation (xianxia/wuxia) recap series. "
                if track == "chinese"
                else "Japanese 2D anime recap series. ")
        desc += "AI-generated visuals and voiceover. One moral in every episode."
        p = yt.playlists().insert(part="snippet,status",
            body={"snippet": {"title": title, "description": desc, "defaultLanguage": "en"},
                  "status": {"privacyStatus": "public"}}).execute()
        log(f"created playlist: {title} -> {p['id']}")
        return p["id"]
    except Exception as e:
        log("WARNING: playlist lookup failed:", e)
        return None

def add_to_playlist(video_id, track):
    pid = playlist_for(track or "japanese")
    if not pid:
        log("no playlist id - skipping playlist add")
        return
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
              "https://www.googleapis.com/auth/youtube"]
    creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    try:
        yt.playlistItems().insert(part="snippet",
            body={"snippet": {"playlistId": pid,
                              "resourceId": {"kind": "youtube#video", "videoId": video_id}}}).execute()
        log(f"added to playlist {pid} ({'chinese' if track == 'chinese' else 'japanese'})")
    except Exception as e:
        log("playlist add failed (non-fatal):", e)

# ---------------------------------------------------------------- main

def main():
    if not OPENROUTER_API_KEY and not gemini_available():
        log("No OpenRouter/Gemini key - using no-key Pollinations fallback")

    row = load_episode()
    log(f"episode: {row['id']} | {row['topic']}")

    ep = call_llm(row)
    log("LLM wrote:", ep["title"])
    (WORK / "episode.json").write_text(json.dumps(ep, indent=2, ensure_ascii=False))

    narration = ep["narration"]
    (WORK / "narration.txt").write_text(narration, encoding="utf-8")
    log(f"narration words: {len(narration.split())}")

    STYLE_EFFECTIVE = (row.get("track") or STYLE or "japanese").strip().lower()
    image_suffix = (", chinese animation style, xianxia, cinematic lighting, highly detailed"
                    if STYLE_EFFECTIVE == "chinese"
                    else ", Japanese 2D anime style, cinematic lighting, highly detailed")

    prompts = ep["image_prompts"][:N_IMAGES]
    log(f"images to generate: {len(prompts)} (target {N_IMAGES})")
    image_paths = []
    real_images = 0
    seed0 = random.randint(1000, 999999)
    for i, p in enumerate(prompts):
        dest = WORK / f"img_{i:02d}.png"
        if gen_image(p + image_suffix, dest, seed0 + i):
            image_paths.append(dest)
            real_images += 1
        time.sleep(2)
    # Quoteoma apocalypse safety net: fill the remainder with synthetic gradients
    if len(image_paths) < N_IMAGES:
        log(f"only {len(image_paths)} real images - filling the rest with synthetic gradients")
        for j in range(N_IMAGES - len(image_paths)):
            synth = WORK / f"img_syn_{j:02d}.png"
            if make_synthetic_image(synth, len(image_paths) + j):
                image_paths.append(synth)
    if not image_paths:
        sys.exit("no images at all - aborting")

    if real_images <= 0:
        PENDING_DIR.mkdir(parents=True, exist_ok=True)
        log(f"[hold] {row['id']}: no real AI images - not uploading (held for manual review)")
        return

    mp3, srt = WORK / "narration.mp3", WORK / "narration.srt"
    run_tts(WORK / "narration.txt", mp3, srt)
    tts_min = media_duration(mp3) / 60.0 if mp3.exists() else 0.0
    log(f"TTS duration: {tts_min:.1f} min")
    if MIN_DURATION_MIN and tts_min < MIN_DURATION_MIN:
        sys.exit(f"narration only {tts_min:.1f} min (< {MIN_DURATION_MIN} min target) "
                 "- not uploading")

    thumb = WORK / "thumb.png"
    gen_image(ep.get("thumbnail_prompt", prompts[0]) + (", chinese animation style, dramatic, cinematic" if STYLE_EFFECTIVE == "chinese" else ", Japanese 2D anime style, dramatic, cinematic"), thumb, seed0 + 999)

    # CTR thumbnail: big readable hook + channel tag, watermark covered.
    upload_thumb = thumb
    try:
        from make_thumbnail import create_thumbnail
        thumb_ctr = WORK / "thumb_ctr.jpg"
        create_thumbnail(
            thumb_ctr,
            bg=str(thumb),
            line1=ep.get("thumbnail_text", ""),
            line2="AI ANIME RECAP",
            line3="FULL STORY",
            tag="MOTIONDRAFT",
        )
        upload_thumb = thumb_ctr
        log(f"CTR thumbnail built: {ep.get('thumbnail_text', '')}")
    except Exception as e:
        log(f"thumbnail text overlay skipped: {str(e)[:120]}")

    out_mp4 = WORK / f"episode_{row['id']}.mp4"
    build_video(image_paths, mp3, srt, out_mp4, thumb)

    # QA gate: refuse to upload TV-static videos (the old gradient + noise
    # fallback produced all-static frames, score ~55-62). Sample 7 frames and
    # fail only when the MEDIAN is noise-like: a single detailed illustration
    # or text-heavy frame must not block an upload (2026-12-29: chunk-level SRT
    # wall-of-text made one frame score 46.6 and blocked a good 5h render).
    try:
        # NOTE: do NOT import media_duration here - this local import would
        # shadow the module-level media_duration used earlier in main() and
        # raise UnboundLocalError after a 2.5-hour TTS run (2026-12-16).
        from build_explainer import frame_noise_score
        dur = media_duration(out_mp4)
        scores = []
        for frac in (0.08, 0.22, 0.36, 0.50, 0.64, 0.78, 0.92):
            qa = WORK / f"qa_{int(frac * 100):02d}.png"
            subprocess.run(["ffmpeg", "-y", "-ss", f"{dur * frac:.2f}", "-i", str(out_mp4),
                            "-frames:v", "1", str(qa)],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            scores.append(frame_noise_score(qa))
        median = sorted(scores)[len(scores) // 2]
        log(f"QA noise scores: {[round(s, 1) for s in scores]} median {median:.1f}")
        if median > 30:
            sys.exit(f"render QA failed: static/noise frames (median {median:.1f}, "
                     f"scores {[round(s, 1) for s in scores]}) - not uploading")
    except SystemExit:
        raise
    except Exception as e:
        log(f"QA gate skipped: {str(e)[:100]}")

    if PREGEN:
        # Pre-generation mode: render only. The workflow publishes the mp4,
        # thumbnail and metadata to a temporary GitHub release; the scheduled
        # Upload Pregen Batch workflow uploads everything at 10:00 PKT.
        (WORK / "pregen.json").write_text(json.dumps({
            "kind": "long",
            "episode_id": row["id"],
            "row": row,
            "ep": ep,
            "track": (row.get("track") or STYLE or "japanese").strip().lower(),
            "video": out_mp4.name,
            "thumb": Path(upload_thumb).name,
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"[pregen] render ready - holding for scheduled upload: {out_mp4.name}")
        return

    if REVIEW:
        PENDING_DIR.mkdir(parents=True, exist_ok=True)
        import shutil as _shutil
        dst = PENDING_DIR / f"{row['id']}.mp4"
        _shutil.copy(str(out_mp4), str(dst))
        (PENDING_DIR / f"{row['id']}.json").write_text(json.dumps(ep, indent=2, ensure_ascii=False), encoding="utf-8")
        log(f"[review] kept for manual approval - not uploaded. Video at:", dst)
        return

    if DRY_RUN or not UPLOAD:
        log("DRY_RUN/UPLOAD=0 - skipping upload. Video at:", out_mp4)
        return

    vid = youtube_upload(ep, out_mp4, upload_thumb)
    if not vid:
        log("no upload happened - leaving the episode for the next slot")
        return
    (WORK / "uploaded.json").write_text(
        json.dumps({"id": vid, "episode": row["id"]}, ensure_ascii=False),
        encoding="utf-8")
    track = (row.get("track") or STYLE or "japanese").strip().lower()
    add_to_playlist(vid, track)
    try:
        drive_backup(out_mp4)
    except Exception as e:
        log("drive backup failed (non-fatal):", e)
    if row["id"] in {r["id"] for r in csv.DictReader(open(EPISODES_CSV, encoding="utf-8"))}:
        mark_done(row["id"])
    log("done -> https://youtu.be/" + vid)

if __name__ == "__main__":
    main()

