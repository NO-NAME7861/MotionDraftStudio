#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Trend-based content picker: asks OpenRouter LLM to pick the NEXT trending topic
for the channel (current anime/anime-recap buzz: new season, viral scene, meme arc,
character journey...) and prints JSON {"topic": "...", "moral": "...", "franchise": "..."}.

Dedupe: state/topic_history.json holds every topic the channel has published.
The picker refuses the same franchise/series (and close paraphrases) for the last
30 entries (~6 days at 5/day). Without this the LLM kept picking Dandadan's
Turbo Granny arc four times in one day, which is why the videos got 0-7 views.

Resilience: OPENROUTER_MODEL may be a comma-separated list. Every model is tried
before giving up, so one rate-limited (429) model does not kill the run.
"""
import os, re, sys, json, time, urllib.request
from datetime import datetime, timezone
from pathlib import Path

from llm_fallback import call_gemini, call_pollinations, gemini_available

ROOT = Path(__file__).resolve().parent
HISTORY = ROOT / "state" / "topic_history.json"

# Title words that say nothing about the franchise; they must not trigger a
# duplicate match. Franchise-defining words (dandadan, granny, villainess...)
# are deliberately NOT in this list.
STOPWORDS = {
    "anime", "japanese", "chinese", "recap", "animation", "masterpiece",
    "biggest", "explained", "trending", "viral", "season", "series",
    "episode", "story", "final", "heart", "world", "power", "secret",
    "revenge", "betrayal", "school", "cursed", "legend", "legendary",
    "untold", "actually", "really", "becomes", "became", "obsessed",
    "obsession", "fans", "rewrite", "shocking", "storyline",
}


def _norm(s):
    return re.sub(r"[^a-z0-9]+", " ", str(s or "").lower()).strip()


def _tokens(s):
    return {w for w in _norm(s).split() if len(w) >= 6 and w not in STOPWORDS}


def load_history():
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        items = data.get("topics") or []
        return [x for x in items if isinstance(x, dict) and x.get("topic")]
    except Exception:
        return []


def recent(limit=30):
    return load_history()[-limit:]


def is_duplicate(topic, franchise):
    """True when this franchise or a close paraphrase was already published."""
    ft = _norm(franchise)
    tt = _norm(topic)
    for entry in recent():
        ef = _norm(entry.get("franchise"))
        et = _norm(entry.get("topic"))
        if ft and (ft == ef or (len(ft) >= 5 and ft in et)):
            return True
        if ef and len(ef) >= 5 and ef in tt:
            return True
        if _tokens(topic) & _tokens(entry.get("topic")):
            return True
    return False


def record(topic, franchise):
    """Remember the pick immediately so the next run (and tomorrow) avoids it."""
    data = {"topics": load_history()}
    data["topics"].append({
        "topic": topic,
        "franchise": franchise,
        "date": datetime.now(timezone.utc).date().isoformat(),
    })
    data["topics"] = data["topics"][-200:]
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    tmp = HISTORY.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(HISTORY)


OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
DEFAULT_MODELS = (
    "nvidia/nemotron-3-ultra-550b-a55b:free,"
    "google/gemma-4-31b-it:free,"
    "google/gemma-4-26b-a4b-it:free,"
    "nvidia/nemotron-3.5-lightning:free,"
    "baidu/ernie-5.5-flash-preview:free"
)
MODELS = [m.strip() for m in os.environ.get("OPENROUTER_MODEL", DEFAULT_MODELS).split(",") if m.strip()]
NICHET = os.environ.get("NICHET", "Japanese 2D anime / Chinese animation recap").strip()

# Last-resort pool: well-known series, used only when every LLM keeps returning
# a franchise that is already on the channel. Guarantees a fresh pick.
FALLBACK = [
    ("Solo Leveling", "The Weakest Hunter Who Refused To Stay Weak"),
    ("Jujutsu Kaisen", "The Student Who Swallowed A Curse To Save A Friend"),
    ("Demon Slayer", "The Brother Who Carried His Sister's Curse"),
    ("Chainsaw Man", "The Boy Who Sold His Heart To A Chainsaw Devil"),
    ("Spy x Family", "The Fake Family That Became Real"),
    ("Vinland Saga", "The Warrior Who Chose A Life Without Revenge"),
    ("Mushoku Tensei", "The Reborn Loser Who Refused To Waste His Second Life"),
    ("Frieren", "The Immortal Who Learned To Mourn Humans"),
    ("Overlord", "The Skeleton King Who Protected The Weak"),
    ("One Punch Man", "The Strongest Man Who Wanted A Real Fight"),
    ("Mob Psycho 100", "The Quiet Psychic Who Refused To Become A Monster"),
    ("Hunter x Hunter", "The Boy Who Befriended His Enemy"),
]


def call_llm(model, sys_prompt, user_prompt):
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "system", "content": sys_prompt},
                     {"role": "user", "content": user_prompt}],
        "temperature": 0.9,
        "max_tokens": 1500,
        "reasoning": {"enabled": False},
    }).encode()
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
            "HTTP-Referer": "https://github.com/NO-NAME7861/MotionDraftStudio",
            "X-Title": "YouTube Automation",
        })
    with urllib.request.urlopen(req, timeout=90) as r:
        resp = json.loads(r.read())
    content = resp["choices"][0]["message"]["content"].strip()
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end == -1:
        raise RuntimeError("no JSON in trend reply: " + content[:800])
    return json.loads(content[start:end + 1])


def _clean(ep, provider):
    topic = (ep.get("topic") or "").strip()
    moral = (ep.get("moral") or "").strip()
    franchise = (ep.get("franchise") or "").strip()
    if not topic:
        raise RuntimeError("empty topic: " + json.dumps(ep)[:300])
    if not franchise:
        # Derive a franchise label from the title before the first colon/dash.
        franchise = re.split(r"[:—\-|]", topic, maxsplit=1)[0].strip()[:60]
    if is_duplicate(topic, franchise):
        raise RuntimeError(f"duplicate franchise/series ({franchise or '?'}): {topic[:100]}")
    print(f"trend picked via {provider}", file=sys.stderr, flush=True)
    return topic, moral, franchise


def fetch_real_trends():
    """Live YouTube demand signal: the most-viewed anime-recap videos of the
    last 14 days. The picker LLM has no web access, so without this it only
    guesses at trends. Uses the decoded token.json (1 search = 100 quota
    units, guarded so a missing/expired token never kills the pick)."""
    try:
        tok_path = ROOT / "token.json"
        if not tok_path.exists():
            return ""
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        from datetime import timedelta
        creds = Credentials.from_authorized_user_info(
            json.loads(tok_path.read_text(encoding="utf-8")))
        yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
        after = (datetime.now(timezone.utc) - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")
        r = yt.search().list(
            part="snippet", q="anime recap", order="viewCount",
            publishedAfter=after, maxResults=25,
        ).execute()
        ids = [v["id"]["videoId"] for v in r.get("items", []) if v.get("id", {}).get("videoId")]
        if not ids:
            return ""
        d = yt.videos().list(part="snippet,statistics,contentDetails", id=",".join(ids)).execute()

        def mins(iso):
            m = re.search(r"PT(?:(\d+)H)?(?:(\d+)M)?", iso or "")
            return int(m.group(1) or 0) * 60 + int(m.group(2) or 0) if m else 0

        rows = []
        for v in d.get("items", []):
            # keep long-form only: #anime-tagged Simpsons/FamilyGuy Shorts clips
            # dominate viewCount but say nothing about our niche's demand
            if mins((v.get("contentDetails") or {}).get("duration")) < 10:
                continue
            views = int(v.get("statistics", {}).get("viewCount", 0) or 0)
            rows.append((views, v["snippet"]["title"][:90]))
        rows.sort(reverse=True)
        if not rows:
            return ""
        lines = "\n".join(f"- {t} ({v:,} views)" for v, t in rows[:8])
        print(f"real trends pulled: {len(rows)} long videos", file=sys.stderr, flush=True)
        return lines
    except Exception as e:
        print(f"real trend pull skipped: {str(e)[:120]}", file=sys.stderr, flush=True)
        return ""


def build_prompts(reject_note=""):
    sys_prompt = (
        f"You are a trend researcher and scriptwriter for the '{NICHET}' niche. "
        "Look at the CURRENT trending topics, viral moments, new-season hype, memes and fan discussions "
        "in this niche RIGHT NOW (2026). Pick ONE fresh, trending story angle that people are searching for. "
        "Rule: never pick the same franchise or series that the channel covered recently, and never pick "
        "two videos about the same characters in a row. Variety is more important than chasing one meme."
    )
    real = fetch_real_trends()
    if real:
        sys_prompt += (
            "\n\nREAL YouTube demand data - the most-viewed anime recap videos of the last 14 days:\n"
            + real
            + "\nMatch this demand curve: weak/laughingstock protagonist who becomes a god, bullied-to-OP "
            "revenge arcs, manhwa office/romance twists ('X loved her... UNTIL Y'), and established "
            "franchise episodes explained in Hindi/Urdu are what viewers are clicking right now."
        )
    used = recent(20)
    avoid = ""
    if used:
        lines = "\n".join(
            f"- {e.get('topic')} (franchise: {e.get('franchise') or 'unknown'})" for e in used)
        avoid = (
            "\n\nThe channel already published these recent topics. DO NOT repeat them, do not make a close "
            "paraphrase, do not pick the same franchise/series, and do not pick the same story from a different "
            "angle. Choose a COMPLETELY different series from this list:\n" + lines
        )
    user_prompt = (
        "Suggest ONE trending episode topic for the next video (in English). "
        "Return ONLY valid JSON with keys: topic (short catchy phrase, max 80 chars), "
        "franchise (the exact anime/series name, e.g. \"Dandadan\"), "
        "moral (one sentence lesson). No markdown fences, no extra text."
        + avoid + reject_note
    )
    return sys_prompt, user_prompt


def pick(reject_note=""):
    sys_prompt, user_prompt = build_prompts(reject_note)
    errors = []
    for model in MODELS:
        try:
            return _clean(call_llm(model, sys_prompt, user_prompt), model)
        except Exception as e:
            errors.append(f"{model}: {str(e)[:120]}")
            print(f"  model {model} rejected: {str(e)[:120]}", file=sys.stderr, flush=True)
    # Gemini fallback (long quota, free tier)
    if gemini_available():
        try:
            return _clean(call_gemini(sys_prompt, user_prompt, temperature=0.9, max_tokens=500), "Gemini")
        except Exception as e:
            errors.append(f"gemini: {str(e)[:120]}")
            print(f"  gemini rejected: {str(e)[:120]}", file=sys.stderr, flush=True)
    # Pollinations: no key needed, short JSON only
    try:
        return _clean(call_pollinations(sys_prompt, user_prompt, temperature=0.8, max_tokens=300), "Pollinations")
    except Exception as e:
        errors.append(f"pollinations: {str(e)[:120]}")
        print(f"  pollinations rejected: {str(e)[:120]}", file=sys.stderr, flush=True)
    raise RuntimeError("all providers failed -> " + " | ".join(errors))


def fallback_pick():
    used = {_norm(e.get("franchise")) for e in recent()}
    for franchise, angle in FALLBACK:
        if _norm(franchise) not in used:
            print(f"trend fallback via curated pool: {franchise}", file=sys.stderr, flush=True)
            return angle, "Strength is proven by the mercy you choose, not the enemies you crush.", franchise
    franchise, angle = FALLBACK[0]
    return angle, "Strength is proven by the mercy you choose, not the enemies you crush.", franchise


if __name__ == "__main__":
    if not OPENROUTER_API_KEY and not gemini_available():
        print("OpenRouter key missing - trying Gemini/Pollinations fallback", file=sys.stderr, flush=True)

    reject_note = ""
    picked = None
    for attempt in range(2):
        try:
            picked = pick(reject_note)
            break
        except Exception as e:
            print(f"trend pick failed (round {attempt + 1}): {e}", file=sys.stderr, flush=True)
            reject_note = ("\n\nYour previous suggestion was rejected because it repeated a franchise the "
                           "channel already covered. Pick a different series entirely.")
            if attempt == 0:
                time.sleep(20)

    if picked is None:
        picked = fallback_pick()

    topic, moral, franchise = picked
    record(topic, franchise)
    print(json.dumps({"topic": topic, "moral": moral, "franchise": franchise}))
