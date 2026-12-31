#!/usr/bin/env python3
"""auto_dispatch.py - cloud-side dispatcher for MotionDraft Studio daily uploads.

Runs from .github/workflows/auto_scheduler.yml. Upload/pregen workflows and
the Quota Day Keeper trigger it explicitly with workflow_dispatch (GITHUB_TOKEN)
and GitHub also sends workflow_run events, so the chain never depends on the
local PC or on GitHub's (heavily delayed) cron.

Goal every quota day D ((UTC-8h).date(), resets 08:00 UTC = 13:00 PKT):
  5 long videos + 5 Shorts, ALL pre-generated before and uploaded together at
  10:00 PKT (05:00 UTC) on day D+1 - still inside quota day D, 3h before the
  next reset.

  * Pregen lanes (no YouTube quota, render during the day):
      - Pregen Long    (md-pregen-long, one at a time, `pregen-<D>` release)
      - Pregen Shorts  (md-pregen-shorts, one batch run, `pregen-<D>` release)
  * Upload lane (10:00 PKT on day D+1):
      - Upload Pregen Batch (`youtube-upload-queue`): downloads the release
        assets and uploads 5 longs (main Google project, 5 x 1700 = 8500
        units) + 5 shorts (dedicated shorts project, 5 x 1650 = 8250 units).
  * When the current quota day's batch is already complete, the scheduler
    immediately starts pre-generating the NEXT quota day's batch.
  * When the batch is ready but 10:00 PKT has not arrived yet, a napping
    Quota Day Keeper (<=5.5h hops) wakes the scheduler at the upload time.
  * Transition day 2026-12-31 still uses the old live-upload chain until its
    5/5 longs + 5/5 shorts are done; then pregen for 2027-01-01 starts.

Set DRY_RUN=1 to print the decision without dispatching.
"""
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime, time as dtime, timedelta, timezone

REPO = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY", "")
DRY = os.environ.get("DRY_RUN", "0") == "1"

LONG_WF = "Daily Episode Upload"
SHORTS_WF = "Shorts Upload (Daily)"
PREGEN_LONG_WF = "Pregen Long"
PREGEN_SHORTS_WF = "Pregen Shorts"
UPLOAD_BATCH_WF = "Upload Pregen Batch"
KEEPER_WF = "Quota Day Keeper"

LONG_GROUP = "youtube-upload-queue"
SHORTS_GROUP = "youtube-shorts-queue"
# every workflow that uses concurrency group `youtube-upload-queue`
QUEUE_WFS = {
    LONG_WF, UPLOAD_BATCH_WF, "Betrayal Chronicles (Daily)", "Explainer Series (Daily)",
    "God-Level System Explainer Series (Daily)", "GEN-Z Anime Series (Daily)",
    "Pills Explainer Series (Daily)", "Solo Explainer Series (Daily)",
    "Transmigration Betrayal Series (Daily)",
}

LONG_LIMIT = 5
SHORTS_LIMIT = 5
PREGEN_TOTAL = 5
FAIL_COOLDOWN_MIN = 15
SELF_COOLDOWN_MIN = 3
LONG_UNITS = 1700          # videos.insert + thumbnail.set + playlistItems.insert
SHORT_UNITS = 1650         # videos.insert + thumbnail.set
DAILY_UNITS = 10000
SAFETY_UNITS = 100
DISPATCHED = "dispatched"
LEGACY_LAST_DAY = "2026-12-31"   # last day of the old upload-as-you-render scheme
UPLOAD_HOUR_UTC = 5              # 05:00 UTC = 10:00 PKT


def next_quota_reset(now):
    """Next 08:00 UTC boundary where (UTC-8h).date() flips to a new quota day."""
    reset = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return reset


def next_day(d):
    return (date.fromisoformat(d) + timedelta(days=1)).isoformat()


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def parse_dt(s):
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def release_assets(tag):
    """Asset names on the pregen release ([] when the release does not exist)."""
    cmd = ["release", "view", tag, "--json", "assets"]
    if REPO:
        cmd += ["--repo", REPO]
    r = gh(*cmd)
    if r.returncode != 0:
        return []
    try:
        return [a.get("name", "") for a in (json.loads(r.stdout or "{}").get("assets") or [])]
    except Exception:
        return []


def count_slots(assets, prefix):
    pat = re.compile(rf"^{re.escape(prefix)}_(\d+)\.json$")
    return len({m.group(1) for m in (pat.match(n or "") for n in assets) if m})


def main():
    now = datetime.now(timezone.utc)
    today = (now - timedelta(hours=8)).date().isoformat()  # quota day, resets 08:00 UTC
    longs = load("state/daily_uploads.json", {})
    longs_state = int(longs.get("count", 0)) if longs.get("date") == today else 0
    shorts = load("state/shorts_state.json", {})
    sd = shorts.get("daily") or {}
    shorts_state = int(sd.get("count", 0)) if sd.get("date") == today else 0
    ledger = load("state/quota_ledger.json", {})
    buckets = (ledger.get("buckets") or {}) if ledger.get("date") == today else {}
    main_bucket = buckets.get("main") or {}
    shorts_bucket = buckets.get("shorts") or {}
    main_units = int(main_bucket.get("units") or 0)
    shorts_units = int(shorts_bucket.get("units") or 0)
    # Reconcile state with the quota ledger so a lost state push can never
    # make us upload (or queue) more than 5 longs / 5 shorts or spin on a
    # gate that keeps saying no.
    longs_done = max(longs_state, int(main_bucket.get("uploads") or 0))
    shorts_done = max(shorts_state, int(shorts_bucket.get("uploads") or 0))
    pregen = load("state/pregen.json", {})
    if not isinstance(pregen, dict):
        pregen = {}
    pregen_today_done = (pregen.get("target_day") == today
                         and int(pregen.get("uploaded_longs") or 0) >= PREGEN_TOTAL
                         and int(pregen.get("uploaded_shorts") or 0) >= PREGEN_TOTAL)
    print(f"[{now:%Y-%m-%d %H:%M}Z] quota_day={today} longs={longs_done}/{LONG_LIMIT} "
          f"(state={longs_state}, main_units={main_units}) "
          f"shorts={shorts_done}/{SHORTS_LIMIT} (state={shorts_state}, short_units={shorts_units}) "
          f"ledger_date={ledger.get('date')} pregen={json.dumps(pregen)}", flush=True)

    r = gh("run", "list", "--repo", REPO, "--limit", "100", "--json",
           "workflowName,status,conclusion,createdAt,updatedAt")
    if r.returncode != 0:
        print("gh run list failed:", r.stderr.strip()[:300], flush=True)
        return 1
    try:
        runs = json.loads(r.stdout or "[]")
    except Exception:
        print("could not parse runs:", (r.stdout or "")[:200], flush=True)
        return 1

    def lane_status(wf):
        active = [x for x in runs
                  if x.get("workflowName") == wf and x.get("status") != "completed"]
        running = any(x.get("status") == "in_progress" for x in active)
        pending = any(x.get("status") != "in_progress" for x in active)
        return running, pending

    def blocked_until(wf):
        """Return the time a workflow's cooldown ends, or None if it may run."""
        for x in runs:  # newest first
            if x.get("workflowName") == wf and x.get("status") == "completed":
                t = parse_dt(x.get("updatedAt") or x.get("createdAt"))
                if not t:
                    return None
                concl = x.get("conclusion")
                wait = SELF_COOLDOWN_MIN if concl in ("success", "skipped") else FAIL_COOLDOWN_MIN
                until = t + timedelta(minutes=wait)
                if until > now:
                    print(f"{wf}: last run {concl} ended {x.get('updatedAt')} "
                          f"- wait until {until:%H:%M:%S}Z", flush=True)
                    return until
                return None
        return None

    def dispatch(workflow_file, args, label):
        cmd = ["workflow", "run", workflow_file, "--repo", REPO, "--ref", "main", *args]
        print(f"DISPATCH {label}:", " ".join(cmd), flush=True)
        if not DRY:
            res = gh(*cmd)
            print("  ->", (res.stdout or res.stderr).strip()[:200] or f"exit {res.returncode}",
                  flush=True)

    def dispatch_keeper(wake_dt, why):
        wake = max(wake_dt, now + timedelta(seconds=45)).strftime("%Y-%m-%dT%H:%M:%SZ")
        cmd = ["workflow", "run", "quota_keeper.yml", "--repo", REPO, "--ref", "main",
               "-f", f"wake_at={wake}"]
        print(f"DISPATCH keeper ({why}) wake_at={wake}:", " ".join(cmd), flush=True)
        if not DRY:
            res = gh(*cmd)
            print("  ->", (res.stdout or res.stderr).strip()[:200] or f"exit {res.returncode}",
                  flush=True)

    def try_dispatch_lane(wf, workflow_file, args):
        until = blocked_until(wf)
        if until:
            return until
        dispatch(workflow_file, args, wf)
        return DISPATCHED

    keeper_active = any(x.get("workflowName") == KEEPER_WF and x.get("status") != "completed"
                        for x in runs)

    def nap(until, why):
        if keeper_active:
            print(f"keeper already waiting ({why})", flush=True)
            return 0
        print(f"no run queued ({why}) - napping until {until:%H:%M:%S}Z", flush=True)
        dispatch_keeper(until, why)
        return 0

    # =====================================================================
    # 1) Transition day 2026-12-31: old live upload chain until 5+5 complete
    # =====================================================================
    legacy_complete = (longs_done >= LONG_LIMIT and shorts_done >= SHORTS_LIMIT)
    if today == LEGACY_LAST_DAY and not legacy_complete:
        long_running, long_pending = lane_status(LONG_WF)
        shorts_running, shorts_pending = lane_status(SHORTS_WF)
        other_active = [x for x in runs
                        if x.get("workflowName") in (QUEUE_WFS - {LONG_WF})
                        and x.get("status") != "completed"]
        print("legacy-day lanes:", {
            "long": "running" if long_running else "pending" if long_pending else "idle",
            "shorts": "running" if shorts_running else "pending" if shorts_pending else "idle",
            "other": [x.get("workflowName") for x in other_active],
            "keeper": "active" if keeper_active else "idle",
        }, flush=True)
        longs_capacity_ok = main_units + LONG_UNITS + SAFETY_UNITS <= DAILY_UNITS

        dispatched = False
        retry_at = None

        def note(res):
            nonlocal dispatched, retry_at
            if res == DISPATCHED:
                dispatched = True
            else:
                retry_at = res if retry_at is None else min(retry_at, res)

        if shorts_done < SHORTS_LIMIT:
            if not (shorts_running or shorts_pending):
                note(try_dispatch_lane(SHORTS_WF, "shorts_daily.yml",
                                       ["-f", "count=5", "-f", "long_daily_limit=5"]))
        if longs_done < LONG_LIMIT and longs_capacity_ok:
            if not (long_running or long_pending):
                if other_active:
                    print("long queue busy with another workflow; waiting", flush=True)
                else:
                    note(try_dispatch_lane(LONG_WF, "daily.yml", ["-f", "privacy=public"]))
        elif longs_done < LONG_LIMIT:
            print("no more longs today: main project quota exhausted", flush=True)

        if dispatched:
            if retry_at:
                nap(retry_at, "cooldown waiting lane")
            return 0

        lanes_need_work = (shorts_done < SHORTS_LIMIT
                           or (longs_done < LONG_LIMIT and longs_capacity_ok))
        if lanes_need_work:
            if retry_at:
                return nap(retry_at, "cooldown waiting lane")
            print("active upload run(s) already cover the remaining lanes; nothing to queue",
                  flush=True)
            return 0
        if not legacy_complete:
            # e.g. longs could not all fit today -> wait for the next reset
            return nap(next_quota_reset(now), "legacy day exhausted; waiting reset")
        # 5/5 + 5/5 done -> fall through and start pregen for tomorrow

    # =====================================================================
    # 2) Pre-generate during the day, upload everything at 10:00 PKT
    # =====================================================================
    today_uploads_complete = legacy_complete or pregen_today_done
    if today_uploads_complete:
        target = next_day(today)
        base_l = base_s = 0
    else:
        target = today
        if pregen.get("target_day") == target:
            base_l = int(pregen.get("uploaded_longs") or 0)
            base_s = int(pregen.get("uploaded_shorts") or 0)
        else:
            base_l = base_s = 0

    tag = f"pregen-{target}"
    assets = release_assets(tag)
    pregen_longs = min(PREGEN_TOTAL, base_l + count_slots(assets, "long"))
    pregen_shorts = min(PREGEN_TOTAL, base_s + count_slots(assets, "short"))
    print(f"scheme: target={target} pregen_longs={pregen_longs}/{PREGEN_TOTAL} "
          f"pregen_shorts={pregen_shorts}/{PREGEN_TOTAL} (base {base_l}/{base_s})", flush=True)

    l_running, l_pending = lane_status(PREGEN_LONG_WF)
    s_running, s_pending = lane_status(PREGEN_SHORTS_WF)
    u_running, u_pending = lane_status(UPLOAD_BATCH_WF)
    other_active = [x for x in runs
                    if x.get("workflowName") in (QUEUE_WFS - {UPLOAD_BATCH_WF})
                    and x.get("status") != "completed"]

    dispatched = False
    retry_at = None

    def note2(res):
        nonlocal dispatched, retry_at
        if res == DISPATCHED:
            dispatched = True
        else:
            retry_at = res if retry_at is None else min(retry_at, res)

    if pregen_longs < PREGEN_TOTAL:
        if not (l_running or l_pending):
            note2(try_dispatch_lane(PREGEN_LONG_WF, "pregen_long.yml",
                                    ["-f", f"target_day={target}"]))
    if pregen_shorts < PREGEN_TOTAL:
        if not (s_running or s_pending):
            note2(try_dispatch_lane(PREGEN_SHORTS_WF, "pregen_shorts.yml",
                                    ["-f", f"target_day={target}"]))

    pregen_ready = (pregen_longs >= PREGEN_TOTAL and pregen_shorts >= PREGEN_TOTAL)
    if not pregen_ready:
        if dispatched:
            if retry_at:
                return nap(retry_at, "cooldown waiting pregen lane")
            return 0
        if retry_at:
            return nap(retry_at, "pregen lane cooldown")
        if l_running or l_pending or s_running or s_pending:
            print("pregen lane(s) active; they notify the scheduler on completion", flush=True)
            return 0
        print("pregen incomplete but nothing dispatched; re-checking next tick", flush=True)
        return 0

    # ---- batch is ready: upload at 10:00 PKT (05:00 UTC) the day after D starts ----
    tdate = date.fromisoformat(target)
    due = datetime.combine(tdate + timedelta(days=1),
                           dtime(UPLOAD_HOUR_UTC, 0), tzinfo=timezone.utc)
    if now < due:
        print(f"batch {target} ready; upload due at {due:%Y-%m-%d %H:%M}Z (10:00 PKT)", flush=True)
        return nap(due, "10:00 PKT upload time")

    if today != target:
        print(f"batch {target} ready but its quota-day window closed (today={today})", flush=True)
        return nap(next_quota_reset(now), "missed upload window")

    if u_running or u_pending:
        print("upload batch already active; waiting for it to finish", flush=True)
        return 0

    until = blocked_until(UPLOAD_BATCH_WF)
    if until:
        return nap(until, "upload batch cooldown")

    if other_active:
        print("youtube-upload-queue busy with another workflow; waiting", flush=True)
        return 0

    rem_l = max(0, PREGEN_TOTAL - base_l)
    rem_s = max(0, PREGEN_TOTAL - base_s)
    cap_main = main_units + rem_l * LONG_UNITS + SAFETY_UNITS <= DAILY_UNITS
    cap_shorts = shorts_units + rem_s * SHORT_UNITS + SAFETY_UNITS <= DAILY_UNITS
    if not (cap_main and cap_shorts):
        print(f"quota capacity insufficient (main {main_units}, shorts {shorts_units}) "
              "- waiting for next reset", flush=True)
        return nap(next_quota_reset(now), "quota capacity exhausted")

    dispatch("upload_batch.yml", ["-f", f"target_day={target}"], "upload batch")
    return 0


if __name__ == "__main__":
    sys.exit(main())
