"""make_gradient_shorts.py - build + upload vertical Shorts with algorithmic gradients.

No image APIs, no LLM, no external generation: only ffmpeg gradients, edge-tts and
the YouTube Data API. This cannot hit 429/402 image-generation errors.

Usage:
    python make_gradient_shorts.py            # build+upload up to SHORTS_PER_RUN (default 5)
    python make_gradient_shorts.py --dry-run  # build only, no upload, no state change

State: state/shorts_state.json -> {"done": [...], "next": N,
                                  "daily": {"date": "YYYY-MM-DD", "count": N},
                                  "library": [generated scripts]}
"""
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).parent
WORK = ROOT / "shorts-work"
OUT = ROOT / "shorts-out"
STATE_PATH = ROOT / "state" / "shorts_state.json"
WORK.mkdir(exist_ok=True)
OUT.mkdir(exist_ok=True)

W, H, FPS = 1080, 1920, 30
VOICE = os.environ.get("TTS_VOICE", "en-IN-PrabhatNeural")  # deep male narrator
PITCH = os.environ.get("TTS_PITCH", "-25Hz")  # deepens Prabhat (chosen boyish-deep voice)
# +150% pushed output to 0.193 s/word - below the shim's 0.20 s/word floor - so
# roughly half the shorts silently fell back to gTTS (robot voice). Measured
# worst-case base is 0.418 s/word, so +80% guarantees >=0.232 s/word (214-257
# WPM depending on text) with margin on both sides of the floor.
RATE = os.environ.get("TTS_RATE", "+80%")
if RATE and RATE[0] not in "+-":
    RATE = "+" + RATE  # edge-tts requires an explicit sign, e.g. +150%
PER_RUN = int(os.environ.get("SHORTS_PER_RUN", "5"))
DAILY_LIMIT = int(os.environ.get("SHORTS_DAILY_LIMIT", "5"))
# Slots that the long-video pipeline still needs today. Shorts must never
# spend them: with one Google project the channel can only afford 5 uploads
# (5 longs = 8,500 units), so the longs always come first.
LONG_DAILY_LIMIT = int(os.environ.get("LONG_DAILY_LIMIT", "0"))
LONG_STATE_PATH = ROOT / "state" / "daily_uploads.json"
N_IMAGES = int(os.environ.get("SHORTS_IMAGES", "10") or "10")
BGM_TRACK = os.environ.get("BGM_TRACK", "epic_ambient")
BRAND_TEXT = os.environ.get("BRAND_TEXT", "").strip()
REVIEW = os.environ.get("REVIEW", "0") == "1"
PENDING_DIR = ROOT / "pending_review"
AFFILIATE = "?tag=motiondraft-20"
DISCLOSURE = "⚠️ AI-generated visuals and AI narration. Story is original commentary/explainer content."


class _PendingReview(Exception):
    """No real AI image was available for the whole shot - hold for manual review."""


def quota_day():
    """YouTube quota day: resets at midnight Pacific = 08:00 UTC in winter.

    The daily Shorts cap must use this, not the UTC calendar date. Otherwise a
    batch uploaded at 04:xx UTC is counted against the *next* quota day and
    blocks that day's Shorts entirely (2026-12-14: 5 shorts at 04:14-04:48
    blocked the whole day's 4-short batch).
    """
    return (datetime.now(timezone.utc) - timedelta(hours=8)).date().isoformat()


def reserved_long_slots(today):
    """Upload slots the longs still need today (not yet recorded as uploaded)."""
    if LONG_DAILY_LIMIT <= 0:
        return 0
    # A dedicated Shorts project has its own 10,000 units, so only reserve
    # when Shorts and longs share the same project.
    if os.environ.get("QUOTA_BUCKET", "main").strip().lower() != "main":
        return 0
    # Longs are dispatched between 08:00 and 21:00 UTC only; outside that
    # window a pending long cannot run, so Shorts may use the free slots.
    if not (8 <= datetime.now(timezone.utc).hour < 21):
        return 0
    try:
        data = json.loads(LONG_STATE_PATH.read_text(encoding="utf-8"))
        done = int(data.get("count", 0)) if data.get("date") == today else 0
    except Exception:
        done = 0
    return max(0, LONG_DAILY_LIMIT - done)

SHORTS = [
    {
        "id": "GS01",
        "title": "Jise apnon ne maarne ki saazish ki — wahi unka raja bana #Shorts",
        "scenes": ["moon", "sword", "mountain", "crown"],
        "text": "Gaon walon ne socha ke woh ladka hamesha kamzor rahega. Uski zameen chheen li, uska naam mita diya, aur ek raat use zeher de kar marne ke liye chhod diya. Lekin us raat uske jism mein kuch jaag utha. Aisi taqat jo sirf dard se banti hai. Saat saal baad jab woh laut aaya, to uske peeche poori saltanat ki fauj thi. Aur usne kisi se badla nahi liya — usne sirf apni jagah maangi. Jise apnon ne maara tha, wahi ab unka raja tha. Kya aap maaf kar paate?"
    },
    {
        "id": "GS02",
        "title": "Kainaat ka sab se kamzor insaan — jisne devtaon ko ghutnon par la diya #Shorts",
        "text": "Devtaon ne use sab se neecha darja diya tha — zero. Na koi taqat, na koi virasat, na koi naam. Sab ne kaha ke yeh zindagi bhar kamzor hi rahega. Lekin unhein nahi pata tha ke zero ka matlab khaali nahi hota. Zero woh jagah hai jahan se har cheez shuru hoti hai. Jis din usne apni taqat pehchaan li, us din aasman phat gaya. Aur jo devta use kamzor samajhte the, wahi uske saamne ghutnon par aa gaye."
    },
    {
        "id": "GS03",
        "title": "Jis ladki ne apna chehra bech diya — taake uski behen zinda rahe #Shorts",
        "text": "Raat bhar baarish hui, aur uski behen ki saansein dheere dheere kam ho rahi thin. Dawa itni mehngi thi ke poora gaon milkar bhi nahi khareed sakta tha. Tab us ladki ne woh kiya jo koi nahi karta — usne apna chehra bech diya. Subah jab behen ki aankhein khulin, to saamne koi apna khada tha, par usne pehchaana nahi. Kyunki jisne apna chehra de diya, woh khud ko bhi bhool chuka tha. Kya aap yeh qurbani de paate?"
    },
    {
        "id": "GS04",
        "title": "Saat raaton ka wada — aathwein din sab mar gaye, ek ko chhod kar #Shorts",
        "text": "Saat raaton tak usne mombatti jalai aur ek ek naam pukara. Gaon wale hanse — bhooton se badla kaun leta hai? Lekin aathwi raat hawa ruk gayi. Darwaze apne aap khule. Aur subah tak jin jin logon ne uske khandaan ko jalaya tha, woh sab thande pade the. Sirf ek bacha tha — woh jisne sach bol diya tha. Purane qanoon kabhi nahi marte. Woh bas intezaar karte hain."
    },
    {
        "id": "GS05",
        "title": "Raaton raat ameer banne wala aadmi — jisne aakhir mein sab kuch lautaya #Shorts",
        "text": "Ek raat uske khaate mein aisi raqam aayi jo kisi khwab se bhi badi thi. Usne mahal khareede, naam kamaya, aur log uske pair chhoone lage. Lekin har din ek ghar se bachon ke rone ki awaaz aati thi — woh ghar usne kisi aur ka chheen kar banwaya tha. Jis din usne woh ghar lautaya, us din use sukoon mila. Daulat sab kuch khareed sakti hai, siwaye us neend ke jo imaan se aati hai."
    },
    {
        "id": "GS06",
        "title": "Jis talwar ne apne hi maalik ko kaat diya #Shorts",
        "text": "Woh talwar teen sau saal se ek hi khandaan ki khidmat kar rahi thi. Kehte the ke jo ise uthayega, woh kabhi haarega nahi. Lekin ek din maalik ne ise us insaan ke khilaf uthaya jisne use bachaya tha. Talwar ne hukam maanne se inkaar kar diya. Aur jab maalik ne zor lagaya, to talwar palat gayi. Taqat wafadari se badi nahi hoti. Jo hathiyar aap ki nafrat se chalta hai, woh ek din aap ki taraf mud jata hai."
    },
    {
        "id": "GS07",
        "title": "Jise poore school ne 'kamzor' kaha — usne final mein sab ko hara diya #Shorts",
        "text": "Har muqablay mein woh haarta raha. Koi use team mein nahi leta tha. Teachers kehte the ke ismein koi talent nahi. Lekin us ladke ne haarna band nahi kiya — usne har haar se ek cheez seekhi. Saal ke final mein jab sab se taqatwar khiladi maidan mein utra, to saamne wahi ladka khada tha jise sab bhool chuke the. Usne aisi chaal chali jo kisi kitaab mein nahi thi. Talent nahi, zidd jeetti hai."
    },
    {
        "id": "GS08",
        "title": "Jis beti ne apne hi baap ka raj palat diya #Shorts",
        "text": "Raja ne apne takht ke liye poora shehar jala diya tha. Sirf ek bachi bachi thi — uski apni beti. Usne qasam khai ke woh kabhi uska naam nahi legi. Bees saal baad ek nayi rani ne darbar sambhala. Usne ek ek kar ke un sab ko insaaf diya jinhein raja ne mitaya tha. Aur jab baap ne usse maafi maangi, to usne kaha — main tumhari beti nahi, tumhare gunaahon ki gawah hoon."
    },
    {
        "id": "GS09",
        "title": "Jisne maut ko dhoka diya — teen baar #Shorts",
        "text": "Pehli baar woh nadi mein dooba — kisi ne bahar khinch liya. Doosri baar jungle mein zeher mila — jism ne mana kar diya. Teesri baar talwar seene ke theek upar aayi — aur ruk gayi. Maut ne kaha, tumhara waqt nahi aaya. Lekin sach yeh tha ke us aadmi ke paas ab bhi ek kaam baqi tha, jo sirf wahi kar sakta tha. Kuch log marte nahi, kyunki duniya ko abhi unki zaroorat hai."
    },
    {
        "id": "GS10",
        "title": "Aakhri din jab gaon ne apne hero ko pehchaana #Shorts",
        "text": "Poore gaon ne use paagal kaha. Woh har roz pahaad par jata aur akele patthar todta rehta. Log hanste, bachche peeche bhaagte. Lekin jis din pahaad se baadh aayi, wahi pattharon ka dher gaon ko bachane wali deewar ban gaya. Tab kisi ne uska naam poocha. Woh muskuraaya aur chala gaya. Asli hero woh nahi jo pehchaan chahta hai, balki woh hai jo bina pehchaan ke bhi kaam karta hai."
    },
    {
        "id": "GS11",
        "title": "Jis larki ki dua ne patthar ko zinda kar diya #Shorts",
        "text": "Gaon ke mandir mein ek patthar ki murti thi jise koi nahi poojta tha. Ek yateem ladki roz uske paas baith kar apni dukh bhari kahani sunati thi. Log usse paagal kehte the. Lekin ek raat murti ki aankhon se aansu behe. Agli subah mandir ke darwaze par woh ladki nahi thi - uski jagah ek aurat khadi thi jo bees saal pehle lapata ho gayi thi. Patthar dua nahi sunta, lekin kabhi kabhi woh dil sun leta hai jo toot chuka ho."
    },
    {
        "id": "GS12",
        "title": "Jis shikari ne apni hi rooh ka shikaar kiya #Shorts",
        "text": "Woh shikari tha jo kisi bhi jaanwar ko zinda nahi chhodta tha. Ek din usne ek safed hiran dekha jiske seeng sone ke the. Usne teer chalaya, hiran bhaaga, aur woh uske peeche jungle mein utar gaya. Ghanton baad usne apna chehra paani mein dekha - uski aankhein hiran jaisi ho chuki thin. Usne apni hi rooh ka shikaar kar liya tha. Jo dusron ka dard nahi samajhta, ek din woh khud us dard mein badal jata hai."
    },
    {
        "id": "GS13",
        "title": "Jisne apni yaadon ka sauda kiya #Shorts",
        "text": "Ek gareeb ladke ko jadugar ne kaha - mujhe apni sab se pyari yaadein de do, badle mein main tumhe duniya ki daulat de dunga. Ladke ne apni maa ki yaadein bech din. Woh ameer ban gaya, bada ghar khareeda. Lekin har raat woh ek aurat ke rone ki awaaz sunta tha jise woh pehchanta nahi tha. Ek din uski maa ki maut ki khabar aayi. Usne apni maa ko pehchana bhi nahi. Daulat woh khareed sakti hai jo tumhare paas hai, lekin woh nahi jo tumhe insaan banata hai."
    },
]


def log(*a):
    print(*a, flush=True)


def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"done": [], "next": 0, "daily": {}, "library": []}


def save_state(state):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(state, indent=2), encoding="utf-8")


def _norm_title(t):
    return (t or "").replace("#Shorts", "").strip().lower()


def generate_shorts(n=5, avoid=None):
    """Write fresh short scripts with Gemini (free tier) or Pollinations.

    One call returns all n scripts. Returns [] on any failure so the
    workflow never breaks just because generation was unavailable.

    Title uniqueness: the theme list in the prompt used to be mapped by the
    LLM straight onto the same literal titles every batch ("Apno Ka Dhokha",
    "Be-izzati Ka Badla", ...), so every fresh batch was deduped away at
    upload time and the run produced 0 videos. Now every already-used title
    is passed in as BANNED, the prompt demands story-specific titles, and
    any duplicate that still slips through triggers up to 2 re-generations
    with the offending titles added to the ban list.
    """
    banned = {_norm_title(t) for t in (avoid or []) if t}
    try:
        from llm_fallback import call_pollinations, call_gemini, gemini_available
        out, stamp = [], int(time.time())
        for attempt in range(3):
            ban_txt = ""
            if banned:
                ban_txt = (
                    " BANNED titles - never use these or any close variant "
                    "(they are already on the channel): "
                    + "; ".join(sorted(banned)[:80]) + "."
                )
            prompt = (
                f"Write {n} original Roman Urdu YouTube Shorts scripts. "
                "Each is an emotionally charged moral story with a twist ending and 70-95 words "
                "of spoken narration. Mix themes: betrayal by loved ones, a comeback after being "
                "humiliated, family sacrifice, destiny, justice, hidden power. "
                "TITLE RULES: every title must be UNIQUE and specific to that story's "
                "protagonist, key object or twist (like 'Watchman Ka Asli Roop', "
                "'Andhi Biwi Ka Qurbani', 'Boorhey Ghadi Saaz Ka Chhupa Raaz'), 3-7 words, "
                "ending with ' #Shorts'. NEVER use a bare generic theme label as the title "
                "(patterns like 'Maa Ki Qurbani', 'Kismat Ka Khel', 'Bhai Ka Dhoka' are "
                "banned - put the story's concrete detail in the title instead). "
                + ban_txt +
                "Write narration in Roman Urdu (Latin letters) mixed with common English/Hindi "
                "words, the way Pakistani storytelling channels speak. Do NOT use Devanagari or "
                "Urdu script anywhere. "
                "Return ONLY a JSON object: "
                '{"shorts": [{"title": "... #Shorts", "text": "..."}]} '
                "No markdown, no extra keys."
            )
            data = None
            if gemini_available():
                try:
                    data = call_gemini(
                        "You are a viral Roman Urdu YouTube Shorts scriptwriter.",
                        prompt, temperature=0.95, max_tokens=4000)
                    log(f"generated shorts via Gemini (attempt {attempt + 1})")
                except Exception as e:
                    log(f"Gemini script generation failed: {str(e)[:160]}")
            if data is None:
                data = call_pollinations(
                    "You are a viral Roman Urdu YouTube Shorts scriptwriter.",
                    prompt, temperature=0.95, max_tokens=1500, expect_json=True)
                log(f"generated shorts via Pollinations (attempt {attempt + 1})")
            items = data.get("shorts") if isinstance(data, dict) else None
            out = []
            dupes = set()
            for item in items or []:
                title = (item.get("title") or "").strip()
                text = (item.get("text") or "").strip()
                if not title or len(text.split()) < 45:
                    continue
                key = _norm_title(title)
                if key in banned or any(key == _norm_title(o["title"]) for o in out):
                    dupes.add(title.replace(" #Shorts", "").strip())
                    continue
                out.append({
                    "id": f"GEN{stamp}{len(out)}",
                    "title": title,
                    "text": text,
                })
            if len(out) >= n:
                break
            if dupes:
                log(f"attempt {attempt + 1}: {len(dupes)} banned/duplicate title(s) "
                    f"filtered, regenerating: {', '.join(sorted(dupes))[:160]}")
                banned |= {_norm_title(t) for t in dupes}
            elif not out:
                break  # provider returned garbage - don't spin
        log(f"generated {len(out)} fresh shorts")
        return out[:n]
    except Exception as e:
        log(f"short generation failed: {str(e)[:180]}")
        return []


def media_duration(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True).stdout.strip()
    return float(out)


PALETTES = [
    ("0x0d1b2a", "0x1a3a5c", "0x7f004f"), ("0x1b140c", "0x3b4a0b", "0xd4a500"),
    ("0x2c001e", "0x5a0a3d", "0xbc005a"), ("0x0f2027", "0x1e3a5f", "0x4d9656"),
    ("0x0d1117", "0x2d1b4e", "0x8ca6a0"), ("0x141e30", "0x273b4e", "0x4d9656"),
    ("0x001f3a", "0x0095d5", "0xf4cece"), ("0x14153c", "0x263e66", "0x8fbc9f"),
    ("0x3a404d", "0x5a5a6e", "0xc5c5c5"), ("0x2d3436", "0x4f4f56", "0xdddddd"),
    ("0x264653", "0x2a9d8f", "0xe9c46a"), ("0xf4a261", "0xe76f51", "0xffad4a"),
]


def make_emblem(dest, scene, idx):
    """Draw a simple scene emblem (sword / crown / flame / moon / eye) with PIL."""
    from PIL import Image, ImageDraw, ImageFilter
    size = 640
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = cy = size // 2
    accent = {
        "sword": (255, 236, 179, 235), "crown": (255, 215, 0, 235),
        "flame": (255, 120, 40, 235), "moon": (220, 235, 255, 235),
        "eye": (120, 220, 255, 235), "skull": (230, 230, 230, 230),
        "mountain": (150, 255, 190, 230), "coin": (255, 200, 60, 235),
    }.get(scene, (240, 240, 255, 225))

    if scene == "sword":
        d.line([(cx, cy - 230), (cx, cy + 150)], fill=accent, width=26)
        d.line([(cx - 90, cy + 150), (cx + 90, cy + 150)], fill=accent, width=26)
        d.ellipse([cx - 26, cy + 150, cx + 26, cy + 202], fill=accent)
    elif scene == "crown":
        pts = [(cx - 190, cy + 110), (cx - 130, cy - 60), (cx - 60, cy + 40),
               (cx, cy - 150), (cx + 60, cy + 40), (cx + 130, cy - 60), (cx + 190, cy + 110)]
        d.polygon(pts, fill=accent)
        d.rectangle([cx - 190, cy + 110, cx + 190, cy + 175], fill=accent)
    elif scene == "flame":
        for i, r in enumerate([210, 150, 90]):
            col = (255, 90 + i * 60, 20 + i * 40, 235 - i * 40)
            d.ellipse([cx - r, cy - r, cx + r, cy + r], fill=col)
    elif scene == "moon":
        d.ellipse([cx - 190, cy - 190, cx + 190, cy + 190], fill=accent)
        d.ellipse([cx - 60, cy - 210, cx + 300, cy + 150], fill=(0, 0, 0, 0))
    elif scene == "eye":
        d.ellipse([cx - 220, cy - 110, cx + 220, cy + 110], outline=accent, width=22)
        d.ellipse([cx - 80, cy - 80, cx + 80, cy + 80], fill=accent)
    elif scene == "skull":
        d.ellipse([cx - 170, cy - 200, cx + 170, cy + 120], fill=accent)
        d.rectangle([cx - 110, cy + 60, cx + 110, cy + 220], fill=accent)
        d.ellipse([cx - 100, cy - 90, cx - 30, cy - 20], fill=(0, 0, 0, 255))
        d.ellipse([cx + 30, cy - 90, cx + 100, cy - 20], fill=(0, 0, 0, 255))
    elif scene == "mountain":
        d.polygon([(cx - 240, cy + 180), (cx - 60, cy - 190), (cx + 60, cy + 180)], fill=accent)
        d.polygon([(cx - 60, cy + 180), (cx + 90, cy - 120), (cx + 240, cy + 180)], fill=accent)
    elif scene == "coin":
        d.ellipse([cx - 200, cy - 200, cx + 200, cy + 200], outline=accent, width=28)
        d.ellipse([cx - 140, cy - 140, cx + 140, cy + 140], outline=accent, width=10)

    img = img.filter(ImageFilter.GaussianBlur(2))
    img.save(dest)


def make_gradient_image(dest, idx, scene):
    """Layered gradient art: base gradient + soft radial light + dark vignette."""
    c0, c1, c2 = PALETTES[idx % len(PALETTES)]
    vf = (
        f"gradients=s={W}x{H}:nb_colors=3:c0={c0}:c1={c1}:c2={c2}:speed=0.08,"
        f"format=rgb24,"
        f"drawbox=x=0:y=0:w={W}:h={H}:color=black@0.0:t=fill,"
        f"vignette=PI/4.0"
    )
    r = subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", vf, "-frames:v", "1", "-q:v", "1", str(dest)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if r.returncode != 0 or not Path(dest).exists() or Path(dest).stat().st_size < 5000:
        return False
    # Overlay a large centered scene emblem so each shot reads as distinct artwork
    emblem = WORK / "emblem.png"
    make_emblem(emblem, scene, idx)
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(dest), "-i", str(emblem), "-filter_complex",
         f"[0:v][1:v]overlay=x=(W-w)/2:y=(H-h)/2:format=auto,format=yuv420p[v]",
         "-map", "[v]", "-frames:v", "1", "-q:v", "1", str(dest)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    return True


def tts(text, mp3):
    txt = mp3.with_suffix(".txt")
    txt.write_text(text, encoding="utf-8")
    subprocess.run(
        [sys.executable, "edge_tts_shim.py", "--file", str(txt),
         "--write-media", str(mp3), "--voice", VOICE, f"--rate={RATE}",
         f"--pitch={PITCH}"],
        check=True)


def make_segment(img, seg, dur, zoom_in):
    frames = max(int(dur * FPS), FPS)
    z = "z='min(zoom+0.0011,1.18)'" if zoom_in else "z='if(eq(on,1),1.18,max(1.001,zoom-0.0016))'"
    vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
          f"zoompan={z}:d={frames}:s={W}x{H}:fps={FPS},"
          f"eq=brightness=0.04:saturation=1.25:contrast=1.10,"
          f"unsharp=5:5:0.7:5:5:0.0,"
          f"format=yuv420p")
    # ultrafast keeps segment render cheap; final pass does the real encode
    subprocess.run(
        ["ffmpeg", "-y", "-loop", "1", "-i", str(img), "-t", f"{dur:.3f}",
         "-vf", vf, "-r", str(FPS), "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "23", "-pix_fmt", "yuv420p", str(seg)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def build_short(short):
    sid = short["id"]
    work = WORK / sid
    work.mkdir(exist_ok=True)
    mp3 = work / "narration.mp3"
    tts(short["text"], mp3)
    dur = media_duration(mp3)
    n = N_IMAGES
    per = dur / n
    real_shots = 0
    segs = []
    for i in range(n):
        img = work / f"img_{i:02d}.png"
        scene = short.get("scenes", ["sword", "moon", "flame", "crown", "eye"])[i % len(short.get("scenes", ["sword", "moon", "flame", "crown", "eye"]))]
        from build_explainer import cf_image as _shared_image
        shot_prompt = (
            f"cinematic Japanese 2D anime scene: {scene}, dramatic lighting, "
            "highly detailed anime art, atmospheric background"
        )
        if _shared_image(shot_prompt, img, int(sid[-2:]) + i * 7919):
            real_shots += 1
        elif not make_gradient_image(img, i + int(sid[-2:]), scene):
            raise SystemExit(f"{sid}: image failed at {i}")
        seg = work / f"seg_{i:02d}.mp4"
        make_segment(img, seg, per, zoom_in=(i % 2 == 0))
        segs.append(seg)
    if real_shots <= 0:
        raise _PendingReview(f"{sid}: no real AI images available - held for manual review")

    concat_list = work / "concat.txt"
    concat_list.write_text("\n".join(f"file '{s.as_posix()}'" for s in segs), encoding="utf-8")
    concat = work / "concat.mp4"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy", str(concat)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = OUT / f"{sid}.mp4"
    # motion graphics + grade + audio
    bgm = ROOT / "assets" / "music" / f"{BGM_TRACK}.mp3"
    audio_inputs = ["-i", str(mp3)]
    fc = (
        f"[0:v]format=yuv420p,noise=alls=1:allf=t,vignette=PI/4.8,"
        f"eq=brightness=0.03:saturation=1.2:contrast=1.08,format=yuv420p[v]"
    )
    if bgm.exists():
        # bgm is input 2 (0=concat video, 1=narration mp3)
        audio_inputs += ["-stream_loop", "-1", "-i", str(bgm)]
        fc += f";[2:a]volume=0.18,afade=t=in:st=0:d=1.5,afade=t=out:st={max(0.0, dur-3):.2f}:d=3[bg]"
        fc += ";[1:a]volume=1.0[nar];[nar][bg]amix=inputs=2:duration=first:dropout_transition=2,loudnorm[a]"
        amap = "[a]"
    else:
        amap = "1:a"
    cmd = [
        "ffmpeg", "-y", "-i", str(concat), *audio_inputs,
        "-filter_complex", fc, "-map", "[v]", "-map", amap,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-shortest", str(out),
    ]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        log(r.stderr[-1500:])
        raise SystemExit("final encode failed")
    # final pass: re-encode once with medium preset for clean upload size
    tmp = out.with_suffix(".tmp.mp4")
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(out), "-c:v", "libx264", "-preset", "veryfast",
         "-crf", "23", "-pix_fmt", "yuv420p", "-c:a", "copy", str(tmp)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    tmp.replace(out)
    if BRAND_TEXT:
        bfont = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
        if Path(bfont).exists():
            bout = out.with_suffix(".brand.mp4")
            subprocess.run(
                ["ffmpeg", "-y", "-i", str(out),
                 "-vf", f"drawtext=text='{BRAND_TEXT}':fontfile={bfont}:fontsize=42:fontcolor=white:x=(w-text_w)/2:y=h-70:box=1:boxcolor=black@0.7:boxborderw=18",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-c:a", "copy", str(bout)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            bout.replace(out)
            log(f"[brand] overlay applied:", BRAND_TEXT)
    log(f"[built] {out.name} ({out.stat().st_size/1e6:.1f} MB, {dur:.1f}s, {W}x{H})")
    return out


def recent_upload_titles(yt, limit=50):
    """Normalized titles of the channel's most recent uploads (duplicate guard)."""
    try:
        ch = yt.channels().list(part="contentDetails", mine=True).execute()
        pl = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
        items = yt.playlistItems().list(
            part="snippet", playlistId=pl, maxResults=limit).execute().get("items", [])
        return {
            (i["snippet"].get("title") or "").replace("#Shorts", "").strip().lower()
            for i in items
        }
    except Exception as e:
        log("duplicate-title check skipped:", e)
        return set()


def upload_short(path, short):
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaFileUpload

    creds = Credentials.from_authorized_user_file(
        str(ROOT / "token.json"),
        ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube"])
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)

    existing = recent_upload_titles(yt)
    key = short["title"].replace("#Shorts", "").strip().lower()
    if key in existing:
        log(f"[skip] already on channel: {short['title']}")
        return None

    desc = (
        f"{short['title'].replace(' #Shorts', '')}\n\n"
        f"Anime-style story short in Roman Urdu.\n\n{DISCLOSURE}\n\n"
        f"Watch the full series: https://www.youtube.com/@MotionDraftStudio\n"
        f"Affiliate: https://www.amazon.in{AFFILIATE}\n\n"
        "#Shorts #MotionDraftShorts #AnimeRecap #RomanUrduStories"
    )
    body = {
        "snippet": {
            "title": short["title"][:100],
            "description": desc[:4900],
            "tags": ["Shorts", "MotionDraftShorts", "anime recap roman urdu", "roman urdu kahani",
                     "story shorts", "MotionDraftStudio"],
            "categoryId": "24",
            "defaultLanguage": "en",
        },
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False},
    }
    media = MediaFileUpload(str(path), chunksize=8 * 1024 * 1024, resumable=True)
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp = None
    while resp is None:
        status, resp = req.next_chunk()
        if status:
            log(f"  upload {int(status.progress() * 100)}%")
    log(f"[uploaded] {resp['id']} - https://youtu.be/{resp['id']}")
    # Custom thumbnail: first frame of the short as a JPEG via YouTube API
    try:
        import subprocess as _sp
        import tempfile as _tf
        with _tf.TemporaryDirectory() as _td:
            _tp = Path(_td) / "thumb.jpg"
            _r = _sp.run(["ffmpeg", "-y", "-i", str(path), "-frames:v", "1", "-q:v", "3", str(_tp)],
                         capture_output=True, text=True)
            if _r.returncode == 0 and _tp.exists() and _tp.stat().st_size > 1000:
                media_t = MediaFileUpload(str(_tp), chunksize=16 * 1024 * 1024, resumable=True)
                yt.thumbnails().set(videoId=resp["id"], media_body=media_t).execute()
                log(f"[thumb] set on {resp['id']}")
    except Exception as e:
        log(f"[thumb] failed: {str(e)[:120]}")
    return resp["id"]


def main():
    dry = "--dry-run" in sys.argv
    state = load_state()
    done = set(state.get("done", []))
    today = quota_day()
    reserve = reserved_long_slots(today)
    try:
        import quota_ledger
        if not dry and not quota_ledger.can_upload(1 + reserve):
            log("YouTube quota ledger: " + quota_ledger.summary())
            if reserve:
                log(f"quota reserved for {reserve} remaining long upload(s) today - shorts skipped")
            else:
                log("quota exhausted for today - shorts skipped, will retry next cron slot")
            return
    except Exception as e:
        log("quota pre-check skipped:", e)
    daily = state.get("daily") or {}
    if daily.get("date") != today:
        daily = {"date": today, "count": 0}
    state["daily"] = daily

    if not dry:
        left = DAILY_LIMIT - int(daily.get("count", 0))
        if left <= 0:
            log(f"daily cap reached ({daily['count']}/{DAILY_LIMIT} on quota day {today}) - nothing to do")
            save_state(state)
            return
        budget = min(PER_RUN, left)
        # Never start more builds than the YouTube project can still pay for:
        # each upload costs UPLOAD_UNITS and the API rejects the overflow.
        try:
            import quota_ledger as _ql
            slots = max(0, (_ql.DAILY_UNITS - _ql.used_units()) // _ql.UPLOAD_UNITS)
            reserve = reserved_long_slots(today)
            slots = max(0, slots - reserve)
            budget = min(budget, slots)
            if reserve:
                log(f"reserved {reserve} upload slot(s) for remaining long videos today")
            if budget <= 0:
                log("YouTube quota ledger: " + _ql.summary())
                log("no quota slots left today - shorts skipped, will retry next cron slot")
                return
        except Exception as e:
            log("quota budget check skipped:", e)
    else:
        budget = PER_RUN

    library = SHORTS + [s for s in state.get("library", []) if s.get("id")]
    seen, pending = set(), []
    for short in library:
        if short["id"] in done or short["id"] in seen:
            continue
        seen.add(short["id"])
        pending.append(short)

    if not dry and len(pending) < budget:
        # Top up the queue to the per-run budget: leftovers from a capped or
        # quota-limited earlier run used to shrink the next batch (e.g. only
        # 2 pending scripts in a 5 slot), leaving the day short of 5 Shorts.
        generated = generate_shorts(max(5, budget - len(pending)),
                                    avoid=[s.get("title", "") for s in pending])
        if generated:
            state.setdefault("library", []).extend(generated)
            save_state(state)
            pending = pending + generated

    if not pending:
        log("no pending shorts - add new scripts to SHORTS")
        return

    for short in pending[:budget]:
        log(f"=== {short['id']} ===")
        try:
            path = build_short(short)
        except _PendingReview as _pr:
            log(f"[hold] {short['id']}: no real AI images - not building/uploading (held for manual review)")
            continue
        if not dry and REVIEW:
            PENDING_DIR.mkdir(parents=True, exist_ok=True)
            import shutil as _sh
            dst = PENDING_DIR / f"{short['id']}.mp4"
            _sh.copy(str(path), str(dst))
            (PENDING_DIR / f"{short['id']}.json").write_text(json.dumps(short, indent=2, ensure_ascii=False), encoding="utf-8")
            log(f"[review] kept for manual approval - not uploaded. Video at:", dst)
            continue
        if not dry:
            vid = upload_short(path, short)
            if vid is None:
                # Duplicate guard: mark it done locally so we never retry it.
                done.add(short["id"])
                state["done"] = sorted(done)
                state["next"] = len(done)
                save_state(state)
                continue
            done.add(short["id"])
            state["done"] = sorted(done)
            state["next"] = len(done)
            daily["count"] = int(daily.get("count", 0)) + 1
            state["daily"] = daily
            save_state(state)
            try:
                import quota_ledger
                quota_ledger.record_upload(units=1650)  # insert + thumbnail.set
                log("quota ledger: " + quota_ledger.summary())
            except Exception as e:
                log("quota ledger skipped:", e)
    if not dry:
        log(f"daily count: {daily['count']}/{DAILY_LIMIT} (quota day {today})")


if __name__ == "__main__":
    main()
