#!/usr/bin/env python3
"""auto_dispatch.py - cloud-side dispatcher for MotionDraft Studio daily uploads.

Runs from .github/workflows/auto_scheduler.yml. Upload workflows and the
Quota Day Keeper trigger it explicitly with workflow_dispatch (GITHUB_TOKEN)
and GitHub also sends workflow_run events, so the chain never depends on the
local PC or on GitHub's (heavily delayed) cron.

Goal every quota day ((UTC-8h).date(), resets 08:00 UTC):
  5 long videos (Daily Episode Upload) + 5 Shorts (Shorts Upload (Daily)).

Two independent lanes:
  * Longs  - concurrency group `youtube-upload-queue` (one long at a time;
             shared 10,000-unit Google project, 5 x 1700 units = 8500).
  * Shorts - concurrency group `youtube-shorts-queue` + dedicated Google
             project/token (`SHORTS_TOKEN_JSON`, its own 10,000 units), so
             Shorts upload in parallel with the long renders (5 x 1650).
Every scheduler tick evaluates both lanes:
  * if a lane still needs work, is idle (no running/pending run) and not in
    cooldown -> dispatch it immediately
  * if the lane is busy with a pending/queued run -> leave it alone
  * if a lane is in cooldown (its last run failed within 15 min, or any run
    completed within the last 3 min) -> start a napping Quota Day Keeper
    that re-triggers this scheduler when the cooldown expires
  * when the quota day is complete -> keep a Keeper sleeping until the next
    08:00 UTC reset, hopping in <=5.5h chunks, so the next day starts itself
State is reconciled against quota_ledger.json (bucket main = longs,
bucket shorts = shorts) so a lost state push can never upload >5/day.

Set DRY_RUN=1 to print the decision without dispatching.
"""
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

REPO = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY", "")
DRY = os.environ.get("DRY_RUN", "0") == "1"
LONG_WF = "Daily Episode Upload"
SHORTS_WF = "Shorts Upload (Daily)"
LONG_GROUP = "youtube-upload-queue"
SHORTS_GROUP = "youtube-shorts-queue"
# every workflow that uses concurrency group `youtube-upload-queue`
QUEUE_WFS = {
    LONG_WF, "Betrayal Chronicles (Daily)", "Explainer Series (Daily)",
    "God-Level System Explainer Series (Daily)", "GEN-Z Anime Series (Daily)",
    "Pills Explainer Series (Daily)", "Solo Explainer Series (Daily)",
    "Transmigration Betrayal Series (Daily)",
}
LONG_LIMIT = 5
SHORTS_LIMIT = 5
FAIL_COOLDOWN_MIN = 15
SELF_COOLDOWN_MIN = 3
KEEPER_WF = "Quota Day Keeper"
LONG_UNITS = 1700          # videos.insert + thumbnail.set + playlistItems.insert
DAILY_UNITS = 10000
SAFETY_UNITS = 100
DISPATCHED = "dispatched"


def next_quota_reset(now):
    """Next 08:00 UTC boundary where (UTC-8h).date() flips to a new quota day."""
    reset = now.replace(hour=8, minute=0, second=0, microsecond=0)
    if reset <= now:
        reset += timedelta(days=1)
    return reset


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
    # Reconcile state with the quota ledger so a lost state push can never
    # make us upload (or queue) more than 5 longs / 5 shorts or spin on a
    # gate that keeps saying no.
    longs_done = max(longs_state, int(main_bucket.get("uploads") or 0))
    shorts_done = max(shorts_state, int(shorts_bucket.get("uploads") or 0))
    longs_capacity_ok = main_units + LONG_UNITS + SAFETY_UNITS <= DAILY_UNITS
    print(f"[{now:%Y-%m-%d %H:%M}Z] quota_day={today} longs={longs_done}/{LONG_LIMIT} "
          f"(state={longs_state}, main_units={main_units}) "
          f"shorts={shorts_done}/{SHORTS_LIMIT} (state={shorts_state}) "
          f"ledger_date={ledger.get('date')} buckets={json.dumps(buckets)}", flush=True)

    r = gh("run", "list", "--repo", REPO, "--limit", "60", "--json",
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

    long_running, long_pending = lane_status(LONG_WF)
    shorts_running, shorts_pending = lane_status(SHORTS_WF)
    other_active = [x for x in runs
                    if x.get("workflowName") in (QUEUE_WFS - {LONG_WF})
                    and x.get("status") != "completed"]
    keeper_active = any(x.get("workflowName") == KEEPER_WF and x.get("status") != "completed"
                        for x in runs)
    print("lanes:", {
        "long": "running" if long_running else "pending" if long_pending else "idle",
        "shorts": "running" if shorts_running else "pending" if shorts_pending else "idle",
        "other": [x.get("workflowName") for x in other_active],
        "keeper": "active" if keeper_active else "idle",
    }, flush=True)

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

    def dispatch_long():
        cmd = ["workflow", "run", "daily.yml", "--repo", REPO, "--ref", "main",
               "-f", "privacy=public"]
        print("DISPATCH long:", " ".join(cmd), flush=True)
        if not DRY:
            res = gh(*cmd)
            print("  ->", (res.stdout or res.stderr).strip()[:200] or f"exit {res.returncode}",
                  flush=True)

    def dispatch_shorts():
        cmd = ["workflow", "run", "shorts_daily.yml", "--repo", REPO, "--ref", "main",
               "-f", "count=5", "-f", "long_daily_limit=5"]
        print("DISPATCH shorts:", " ".join(cmd), flush=True)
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

    def try_dispatch_long():
        until = blocked_until(LONG_WF)
        if until:
            return until
        dispatch_long()
        return DISPATCHED

    def try_dispatch_shorts():
        until = blocked_until(SHORTS_WF)
        if until:
            return until
        dispatch_shorts()
        return DISPATCHED

    def nap(until, why):
        if keeper_active:
            print(f"keeper already waiting ({why})", flush=True)
            return 0
        print(f"no run queued ({why}) - napping until {until:%H:%M:%S}Z", flush=True)
        dispatch_keeper(until, why)
        return 0

    dispatched = False
    retry_at = None

    def note(res):
        nonlocal dispatched, retry_at
        if res == DISPATCHED:
            dispatched = True
        else:
            retry_at = res if retry_at is None else min(retry_at, res)

    # Shorts lane: dedicated Google project + own concurrency group, runs in
    # parallel with the long renders.
    if shorts_done < SHORTS_LIMIT:
        if not (shorts_running or shorts_pending):
            note(try_dispatch_shorts())

    # Longs lane: one long at a time in `youtube-upload-queue`.
    if longs_done < LONG_LIMIT and longs_capacity_ok:
        if not (long_running or long_pending):
            if other_active:
                print("long queue busy with another workflow; waiting", flush=True)
            else:
                note(try_dispatch_long())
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

    # Quota day complete -> keep the chain alive until the next 08:00 UTC reset
    # with a sleeping keeper (GitHub cron is heavily delayed on this repo and
    # the local PC may be off). Keeper completion re-triggers this scheduler.
    if keeper_active:
        print("quota day complete; keeper already waiting for quota reset", flush=True)
        return 0
    print("quota day complete - starting quota-day keeper until next reset", flush=True)
    dispatch_keeper(next_quota_reset(now), "quota reset")
    return 0


if __name__ == "__main__":
    sys.exit(main())
