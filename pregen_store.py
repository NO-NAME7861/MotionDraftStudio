#!/usr/bin/env python3
"""pregen_store.py - pre-generate videos during the day, upload them at 10:00 PKT.

Why: YouTube quota resets at 08:00 UTC (13:00 PKT), but the user wants the
day's 5 longs + 5 shorts published together in the morning at 10:00 PKT.
Rendering uses no YouTube quota, uploading does. So:

  1. Pregen Long / Pregen Shorts workflows render videos (no upload) and park
     them as assets on a temporary GitHub release `pregen-<quota_day>`.
  2. At 10:00 PKT (05:00 UTC) - still inside quota day D (D 08:00 UTC ->
     D+1 08:00 UTC) - the Upload Pregen Batch workflow pulls the assets and
     uploads all 5 longs (main project) + 5 shorts (shorts project) in a few
     minutes, then deletes the release.

Release asset layout (target = quota day YYYY-MM-DD):
  long_01.mp4 (or long_01.mp4.partaa, .partab ... when >1.8 GiB)
  long_01_thumb.jpg
  long_01.json          <- published LAST, counts as one completed slot
  short_01.mp4
  short_01.json

Subcommands:
  check-long   --target-day D   (prints need=true/false + slot for the workflow)
  store-long   --target-day D   (publish work/pregen.json render to the release)
  build-shorts --target-day D   (build + publish remaining shorts)
  upload       --target-day D   (download from release, upload to YouTube)
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent
REPO = os.environ.get("GITHUB_REPOSITORY", "").strip()
WORK = ROOT / "work"
TMP = ROOT / "pregen-tmp"
PREGEN_STATE = ROOT / "state" / "pregen.json"
PREGEN_TOTAL = 5
MAX_ASSET_BYTES = 1_800_000_000      # stay under GitHub's 2 GiB release-asset limit
PART_BYTES = 1_500_000_000

LONG_UNITS = 1700
SHORT_UNITS = 1650


def log(*a):
    print(f"[pregen {datetime.now(timezone.utc):%H:%M:%S}Z]", *a, flush=True)


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def gh(*args, timeout=1800):
    cmd = ["gh", *args]
    if REPO:
        cmd += ["--repo", REPO]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        class _Timeout:
            returncode = 1
            stdout = ""
            stderr = f"gh {' '.join(args[:2])} timed out after {timeout}s"
        return _Timeout()


def norm_title(t):
    return re.sub(r"\s+", " ", (t or "").replace("#Shorts", "").strip().lower())


# ------------------------------------------------------------------ release helpers

def release_tag(target):
    return f"pregen-{target}"


def release_assets(tag):
    r = gh("release", "view", tag, "--json", "assets")
    if r.returncode != 0:
        return []
    try:
        return [a.get("name", "") for a in (json.loads(r.stdout or "{}").get("assets") or [])]
    except Exception:
        return []


def ensure_release(tag):
    if gh("release", "view", tag, "--json", "name").returncode == 0:
        return
    r = gh("release", "create", tag,
           "--title", f"Pregen batch {tag.removeprefix('pregen-')}",
           "--notes", ("Temporary pre-generated videos for the 10:00 PKT upload batch. "
                       "Deleted automatically after upload."),
           "--latest=false")
    if r.returncode != 0 and gh("release", "view", tag, "--json", "name").returncode != 0:
        raise RuntimeError("release create failed: " + (r.stderr or "")[-400:])


def slot_numbers(assets, prefix):
    """{slot_number: json_asset_name} for COMPLETE slots (json is uploaded last)."""
    out = {}
    for name in assets or []:
        m = re.match(rf"^{re.escape(prefix)}_(\d+)\.json$", name or "")
        if m:
            out[int(m.group(1))] = name
    return out


def download(tag, dest, pattern):
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    r = gh("release", "download", tag, "--pattern", pattern, "-D", str(dest), "--clobber")
    files = [p for p in dest.iterdir() if p.is_file()]
    if r.returncode != 0 or not files:
        raise RuntimeError(f"download failed for {tag} / {pattern}: {(r.stderr or '')[-300:]}")
    return files


def upload_assets(tag, paths):
    """Upload files; returns list of uploaded asset names."""
    paths = [Path(p) for p in paths]
    ensure_release(tag)
    names = []
    # upload in small batches (video first, metadata last - caller orders them)
    r = gh("release", "upload", tag, *[str(p) for p in paths], "--clobber")
    if r.returncode != 0:
        raise RuntimeError(f"release upload failed: {(r.stderr or r.stdout or '')[-500:]}")
    names = [p.name for p in paths]
    return names


def delete_asset(tag, name):
    r = gh("release", "delete-asset", tag, name, "--yes")
    if r.returncode != 0:
        log("warning: could not delete asset", name, (r.stderr or "")[-160:])


# ------------------------------------------------------------------ check-long

def cmd_check_long(target):
    tag = release_tag(target)
    assets = release_assets(tag)
    slots = slot_numbers(assets, "long")
    used = set(slots)
    slot = next((i for i in range(1, PREGEN_TOTAL + 1) if i not in used), None)
    need = slot is not None
    log(f"{tag}: {len(slots)} long slot(s) already pregenerated; need={need} next_slot={slot}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"need={'true' if need else 'false'}\n")
            f.write(f"slot={slot or 0}\n")
            f.write(f"count={len(slots)}\n")


# ------------------------------------------------------------------ store-long

def cmd_store_long(target):
    tag = release_tag(target)
    manifest_path = WORK / "pregen.json"
    if not manifest_path.exists():
        raise SystemExit("work/pregen.json missing - generate_episode.py did not finish a render")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assets = release_assets(tag)
    used = set(slot_numbers(assets, "long"))
    slot = next((i for i in range(1, PREGEN_TOTAL + 1) if i not in used), None)
    if slot is None:
        log(f"{tag}: all {PREGEN_TOTAL} long slots already present - nothing to store")
        return

    video = WORK / manifest["video"]
    thumb = WORK / manifest["thumb"]
    if not video.exists():
        raise SystemExit(f"rendered video missing: {video}")
    if not thumb.exists():
        raise SystemExit(f"thumbnail missing: {thumb}")

    stage = TMP / f"long_{slot:02d}"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)
    # clear leftovers of an interrupted earlier attempt for this slot, so a
    # stale part file can never be mixed into the new video
    for old in release_assets(tag):
        if re.match(rf"^long_{slot:02d}(\.mp4\.part|_thumb|\.mp4$)", old or ""):
            delete_asset(tag, old)

    size = video.stat().st_size
    parts = 0
    payload = []
    if size > MAX_ASSET_BYTES:
        # split into ~1.5 GB parts so every asset stays under GitHub's 2 GiB limit
        part_idx, written, out = 0, 0, None
        try:
            with open(video, "rb") as f:
                while True:
                    chunk = f.read(16 * 1024 * 1024)
                    if not chunk:
                        break
                    if out is None or written >= PART_BYTES:
                        if out is not None:
                            out.close()
                        suffix = chr(ord("a") + part_idx // 26) + chr(ord("a") + part_idx % 26)
                        p = stage / f"long_{slot:02d}.mp4.part{suffix}"
                        out = open(p, "wb")
                        payload.append(p)
                        part_idx += 1
                        written = 0
                    out.write(chunk)
                    written += len(chunk)
        finally:
            if out is not None:
                out.close()
        parts = part_idx
        log(f"video {size/1e9:.2f} GB split into {parts} parts")
    else:
        p = stage / f"long_{slot:02d}.mp4"
        shutil.move(str(video), str(p))   # same disk: instant, no 2nd copy
        payload.append(p)
        log(f"video {size/1e6:.1f} MB -> {p.name}")

    t = stage / f"long_{slot:02d}_thumb{thumb.suffix or '.jpg'}"
    shutil.copyfile(thumb, t)
    payload.append(t)

    meta = {
        "kind": "long",
        "target_day": target,
        "slot": slot,
        "episode_id": manifest.get("episode_id"),
        "row": manifest.get("row"),
        "ep": manifest.get("ep"),
        "track": manifest.get("track", "japanese"),
        "video_size": size,
        "parts": parts,
        "thumb_name": t.name,
        "created": now_iso(),
    }
    m = stage / f"long_{slot:02d}.json"
    m.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

    # video + thumb first, metadata json LAST: a slot only counts as complete
    # (and is only uploaded) once its json marker exists
    upload_assets(tag, payload)
    upload_assets(tag, [m])
    log(f"{tag}: stored long slot {slot:02d} - {meta['ep'].get('title', '')[:80]}")

    shutil.rmtree(stage, ignore_errors=True)
    for pth in (video, manifest_path):
        try:
            pth.unlink()
        except Exception:
            pass
    # drop the heavy media leftovers (runner is ephemeral; keep small debug files)
    for pat in ("img_*.png", "seg_*.mp4", "concat.*", "narration.mp3", "thumb*.*", "episode_*.mp4"):
        for p in WORK.glob(pat):
            try:
                if p.is_file():
                    p.unlink()
            except Exception:
                pass


# ------------------------------------------------------------------ build-shorts

def cmd_build_shorts(target):
    import make_gradient_shorts as mgs   # reads env (TTS, SHORTS_IMAGES, ...) at import

    tag = release_tag(target)
    assets = release_assets(tag)
    existing = slot_numbers(assets, "short")
    prev = load_json(PREGEN_STATE, {})
    base_s = (min(PREGEN_TOTAL, max(0, int(prev.get("uploaded_shorts") or 0)))
              if prev.get("target_day") == target else 0)
    if base_s + len(existing) >= PREGEN_TOTAL:
        log(f"{tag}: {base_s} uploaded + {len(existing)} stored = all "
            f"{PREGEN_TOTAL} shorts already covered - nothing to build")
        return

    published_ids = set()
    if existing:
        d = TMP / "existing_shorts"
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True, exist_ok=True)
        try:
            download(tag, d, "short_*.json")
            for p in d.glob("short_*.json"):
                meta = load_json(p, {})
                short = meta.get("short") if isinstance(meta, dict) else None
                if isinstance(short, dict) and short.get("id"):
                    published_ids.add(short["id"])
        except Exception as e:
            log("could not read existing short metadata:", str(e)[:160])
        shutil.rmtree(d, ignore_errors=True)

    state = mgs.load_state()
    done = set(state.get("done", []))
    seen_ids = set()
    library = []
    for s in list(getattr(mgs, "SHORTS", []) or []) + [s for s in (state.get("library") or []) if isinstance(s, dict)]:
        if isinstance(s, dict) and s.get("id") and s["id"] not in seen_ids:
            seen_ids.add(s["id"])
            library.append(s)
    pending = [s for s in library if s["id"] not in done and s["id"] not in published_ids]

    need = PREGEN_TOTAL - base_s - len(existing)
    if len(pending) < need:
        want = (need - len(pending)) + 2   # small buffer for _PendingReview holds
        want = min(max(want, 1), 6)
        avoid = [s.get("title", "") for s in library if s.get("title")]
        generated = mgs.generate_shorts(want, avoid=avoid)
        if generated:
            state.setdefault("library", []).extend(generated)
            mgs.save_state(state)
            for s in generated:
                if s.get("id") and s["id"] not in seen_ids:
                    seen_ids.add(s["id"])
                    library.append(s)
            pending = [s for s in library if s["id"] not in done and s["id"] not in published_ids]

    if not pending:
        log("no pending shorts to pregenerate")
        return

    slot = max(existing) if existing else 0
    built = 0
    tried_holds = 0
    for short in pending:
        if built >= need or slot >= PREGEN_TOTAL:
            break
        log(f"=== pregen short {short['id']} | {short.get('title', '')[:70]} ===")
        try:
            path = mgs.build_short(short)
        except mgs._PendingReview as e:
            tried_holds += 1
            log(f"[hold] {e} - trying next pending short")
            if tried_holds > 4:
                log("too many image holds - stopping this pregen run")
                break
            continue
        slot += 1
        built += 1
        stage = TMP / f"short_{slot:02d}"
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        vid_path = stage / f"short_{slot:02d}.mp4"
        shutil.copyfile(path, vid_path)
        meta = stage / f"short_{slot:02d}.json"
        meta.write_text(json.dumps({"kind": "short", "target_day": target, "slot": slot,
                                    "short": short, "created": now_iso()}, ensure_ascii=False),
                        encoding="utf-8")
        upload_assets(tag, [vid_path])
        upload_assets(tag, [meta])   # json last -> slot counts only when complete
        log(f"{tag}: stored short slot {slot:02d} ({path.stat().st_size/1e6:.1f} MB) - {short.get('title', '')}")
        shutil.rmtree(stage, ignore_errors=True)
        try:
            path.unlink()
        except Exception:
            pass
        shutil.rmtree(mgs.WORK / short["id"], ignore_errors=True)

    log(f"{tag}: shorts pregenerated: {len(existing) + built} this run "
        f"(+ {base_s} already uploaded = {base_s + len(existing) + built}/{PREGEN_TOTAL})")


# ------------------------------------------------------------------ upload

def load_pregen_state(target):
    p = load_json(PREGEN_STATE, {})
    if not isinstance(p, dict) or p.get("target_day") != target:
        p = {"target_day": target, "uploaded_longs": 0, "uploaded_shorts": 0, "updated": now_iso()}
    return p


def write_pregen_state(target, uploaded_longs=None, uploaded_shorts=None):
    p = load_pregen_state(target)
    if uploaded_longs is not None:
        p["uploaded_longs"] = int(uploaded_longs)
    if uploaded_shorts is not None:
        p["uploaded_shorts"] = int(uploaded_shorts)
    p["target_day"] = target
    p["updated"] = now_iso()
    write_json(PREGEN_STATE, p)
    return p


def push_state(*rels):
    subprocess.run(["git", "config", "user.name", "github-actions[bot]"],
                   cwd=str(ROOT), capture_output=True)
    subprocess.run(["git", "config", "user.email", "github-actions[bot]@users.noreply.github.com"],
                   cwd=str(ROOT), capture_output=True)
    r = subprocess.run([sys.executable, str(ROOT / "save_state.py"), "--push", *rels],
                       cwd=str(ROOT))
    if r.returncode != 0:
        raise RuntimeError("save_state push failed: " + " ".join(rels))


def recent_titles_map():
    """{normalized_title: video_id} of the channel's last ~100 uploads (idempotent retry guard)."""
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    creds = Credentials.from_authorized_user_file(
        str(ROOT / "token.json"),
        ["https://www.googleapis.com/auth/youtube.upload",
         "https://www.googleapis.com/auth/youtube"])
    yt = build("youtube", "v3", credentials=creds, cache_discovery=False)
    ch = yt.channels().list(part="contentDetails", mine=True).execute()
    pl = ch["items"][0]["contentDetails"]["relatedPlaylists"]["uploads"]
    out, token = {}, None
    for _ in range(3):
        resp = yt.playlistItems().list(
            part="snippet", playlistId=pl, maxResults=50,
            pageToken=token or None).execute()
        for it in resp.get("items", []):
            sn = it.get("snippet") or {}
            vid = (sn.get("resourceId") or {}).get("videoId")
            if vid:
                out[norm_title(sn.get("title", ""))] = vid
        token = resp.get("nextPageToken")
        if not token:
            break
    return out


def _ensure_ledger(today):
    led = load_json(ROOT / "state" / "quota_ledger.json", {})
    if led.get("date") != today or not isinstance(led.get("buckets"), dict):
        led = {"date": today, "buckets": {}}
    return led


def _bump_ledger(today, bucket, done_now, units_per_item):
    """Raise a ledger bucket to at least done_now items (never lowers it)."""
    led = _ensure_ledger(today)
    cur = led["buckets"].get(bucket) or {}
    led["buckets"][bucket] = {
        "units": max(int(cur.get("units") or 0), done_now * units_per_item),
        "uploads": max(int(cur.get("uploads") or 0), done_now),
        "last": now_iso(),
    }
    write_json(ROOT / "state" / "quota_ledger.json", led)
    return led


def cmd_upload(target):
    tag = release_tag(target)
    main_tok = ROOT / "token_main.json"
    shorts_tok = ROOT / "token_shorts.json"
    assets = release_assets(tag)
    long_slots = slot_numbers(assets, "long")
    short_slots = slot_numbers(assets, "short")
    if not long_slots and not short_slots:
        raise SystemExit(f"no pregenerated assets found on release {tag}")
    if long_slots and not main_tok.exists():
        raise SystemExit("token_main.json missing (YOUTUBE_TOKEN_JSON not decoded)")
    if short_slots and not shorts_tok.exists():
        raise SystemExit("token_shorts.json missing (SHORTS_TOKEN_JSON secret not set)")

    prev = load_json(PREGEN_STATE, {})
    same = prev.get("target_day") == target
    base_l = min(PREGEN_TOTAL, max(0, int(prev.get("uploaded_longs") or 0))) if same else 0
    base_s = min(PREGEN_TOTAL, max(0, int(prev.get("uploaded_shorts") or 0))) if same else 0
    write_pregen_state(target, uploaded_longs=base_l, uploaded_shorts=base_s)

    tmp = TMP / f"upload-{target}"
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    import quota_ledger

    # ---------------- longs (main project, bucket main) ----------------
    if long_slots:
        os.environ["QUOTA_BUCKET"] = "main"
        os.environ.setdefault("PRIVACY_STATUS", "public")
        shutil.copyfile(main_tok, ROOT / "token.json")
        import generate_episode as ge

        existing = {}
        try:
            existing = recent_titles_map()
            log(f"recent channel uploads loaded: {len(existing)} titles")
        except Exception as e:
            log("recent-title guard skipped:", str(e)[:160])

        uploaded_new = 0
        while long_slots:
            i = min(long_slots)
            d = tmp / f"long_{i:02d}"
            d.mkdir(parents=True, exist_ok=True)
            try:
                download(tag, d, f"long_{i:02d}*")
                slot_assets = [p.name for p in d.iterdir() if p.is_file()]
                meta = load_json(d / f"long_{i:02d}.json", None)
                if not isinstance(meta, dict) or "ep" not in meta:
                    raise RuntimeError(f"long slot {i:02d}: metadata json missing/invalid")
                ep = meta["ep"]
                key = norm_title(ep.get("title", ""))
                vid = existing.get(key)
                if vid:
                    log(f"[skip] already on channel: {ep.get('title')} -> {vid}")
                else:
                    mp4 = d / f"long_{i:02d}.mp4"
                    if not mp4.exists():
                        parts = sorted(d.glob(f"long_{i:02d}.mp4.part*"))
                        if not parts:
                            raise RuntimeError(f"long slot {i:02d}: video/parts missing")
                        with open(mp4, "wb") as out:
                            for p in parts:
                                with open(p, "rb") as f:
                                    shutil.copyfileobj(f, out, 16 * 1024 * 1024)
                        log(f"reassembled video from {len(parts)} part(s)")
                    thumb = None
                    for cand in d.glob(f"long_{i:02d}_thumb.*"):
                        thumb = cand
                        break
                    log(f"uploading long slot {i:02d}: {ep.get('title')}")
                    vid = ge.youtube_upload(ep, mp4, thumb)   # records 1700 units itself
                    if not vid:
                        raise RuntimeError(f"long slot {i:02d}: upload returned no video id (quota?)")
                    uploaded_new += 1
                    try:
                        ge.add_to_playlist(vid, meta.get("track", "japanese"))
                    except Exception as e:
                        log("playlist add failed (non-fatal):", str(e)[:140])
                    ep_id = meta.get("episode_id") or ""
                    if ep_id and ep_id != "special":
                        try:
                            ge.mark_done(ep_id)
                        except Exception as e:
                            log("mark_done skipped (non-fatal):", str(e)[:140])
                    existing[key] = vid
            finally:
                shutil.rmtree(d, ignore_errors=True)

            today = quota_ledger.quota_day()
            cur_ups = int((_ensure_ledger(today)["buckets"].get("main") or {}).get("uploads") or 0)
            # skips (title already on channel) do NOT advance the batch count
            done_now = min(PREGEN_TOTAL, max(base_l + uploaded_new, cur_ups))
            _bump_ledger(today, "main", done_now, LONG_UNITS)
            stamp = now_iso()
            write_json(ROOT / "state" / "daily_uploads.json",
                       {"date": today, "count": done_now, "last": stamp})
            write_pregen_state(target, uploaded_longs=done_now)
            push_state("state/pregen.json", "state/daily_uploads.json",
                       "state/quota_ledger.json", "state/episodes.json")
            for n in slot_assets:
                delete_asset(tag, n)
            long_slots.pop(i, None)
            log(f"long batch progress: {done_now}/{PREGEN_TOTAL} (uploaded {vid})")

    # ---------------- shorts (shorts project, bucket shorts) ----------------
    if short_slots:
        os.environ["QUOTA_BUCKET"] = "shorts"
        shutil.copyfile(shorts_tok, ROOT / "token.json")
        import make_gradient_shorts as mgs

        uploaded_new = 0
        while short_slots:
            j = min(short_slots)
            d = tmp / f"short_{j:02d}"
            d.mkdir(parents=True, exist_ok=True)
            try:
                download(tag, d, f"short_{j:02d}*")
                slot_assets = [p.name for p in d.iterdir() if p.is_file()]
                meta = load_json(d / f"short_{j:02d}.json", None)
                if not isinstance(meta, dict) or "short" not in meta:
                    raise RuntimeError(f"short slot {j:02d}: metadata json missing/invalid")
                short = meta["short"]
                mp4 = d / f"short_{j:02d}.mp4"
                if not mp4.exists():
                    raise RuntimeError(f"short slot {j:02d}: video missing")
                log(f"uploading short slot {j:02d}: {short.get('title')}")
                vid = mgs.upload_short(mp4, short)   # None => duplicate title already on channel
            finally:
                shutil.rmtree(d, ignore_errors=True)

            if vid:
                uploaded_new += 1
            today = quota_ledger.quota_day()
            cur_ups = int((_ensure_ledger(today)["buckets"].get("shorts") or {}).get("uploads") or 0)
            # a duplicate-title skip does not count as an upload; the scheduler
            # will pre-generate one replacement short for the same batch
            done_now = min(PREGEN_TOTAL, max(base_s + uploaded_new, cur_ups))
            _bump_ledger(today, "shorts", done_now, SHORT_UNITS)

            state = mgs.load_state()
            done = set(state.get("done", []))
            done.add(short["id"])
            state["done"] = sorted(done)
            state["next"] = max(int(state.get("next") or 0), len(done))
            state["daily"] = {"date": today, "count": done_now}
            mgs.save_state(state)

            write_pregen_state(target, uploaded_shorts=done_now)
            push_state("state/pregen.json", "state/shorts_state.json", "state/quota_ledger.json")
            for n in slot_assets:
                delete_asset(tag, n)
            short_slots.pop(j, None)
            log(f"shorts batch progress: {done_now}/{PREGEN_TOTAL} (uploaded {vid})")

    # ---------------- cleanup ----------------
    prev = load_json(PREGEN_STATE, {})
    all_done = (prev.get("target_day") == target
                and int(prev.get("uploaded_longs") or 0) >= PREGEN_TOTAL
                and int(prev.get("uploaded_shorts") or 0) >= PREGEN_TOTAL)
    remaining = release_assets(tag)
    if all_done or (not slot_numbers(remaining, "long") and not slot_numbers(remaining, "short")):
        r = gh("release", "delete", tag, "--yes", "--cleanup-tag")
        log("deleted pregen release", tag, "(exit", r.returncode, ")")
    shutil.rmtree(tmp, ignore_errors=True)
    log("upload batch complete for quota day", target)


# ------------------------------------------------------------------ main

def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    cmd = sys.argv[1]
    target = ""
    for i, a in enumerate(sys.argv):
        if a == "--target-day" and i + 1 < len(sys.argv):
            target = sys.argv[i + 1].strip()
    if not target:
        raise SystemExit("--target-day YYYY-MM-DD is required")
    if cmd == "check-long":
        cmd_check_long(target)
    elif cmd == "store-long":
        cmd_store_long(target)
    elif cmd == "build-shorts":
        cmd_build_shorts(target)
    elif cmd == "upload":
        cmd_upload(target)
    else:
        raise SystemExit(f"unknown command: {cmd}")


if __name__ == "__main__":
    main()
