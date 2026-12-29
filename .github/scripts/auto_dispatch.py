#!/usr/bin/env python3
"""auto_dispatch.py - cloud-side dispatcher for MotionDraft Studio daily uploads.

Runs from .github/workflows/auto_scheduler.yml every 10 minutes. Replaces the
local PC scheduler so uploads continue even when the PC is off/asleep.

Goal every quota day ((UTC-8h).date(), resets 08:00 UTC):
  5 long videos (Daily Episode Upload) + 5 Shorts (Shorts Upload (Daily)).

The repo-wide concurrency group `youtube-upload-queue` allows only
1 running + 1 pending run, and a NEW dispatch cancels the existing pending run.
So:
  * if anything is already pending -> do nothing
  * if a long is running -> queue today's Shorts (if not done) else the next long
  * if Shorts is running -> queue the next long
  * if nothing is running -> start a long, else Shorts
A workflow whose last run failed/cancelled in the last 15 min is not
re-dispatched immediately (cooldown).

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
# every workflow that uses concurrency group `youtube-upload-queue`
QUEUE_WFS = {
    LONG_WF, SHORTS_WF, "Betrayal Chronicles (Daily)", "Explainer Series (Daily)",
    "God-Level System Explainer Series (Daily)", "GEN-Z Anime Series (Daily)",
    "Pills Explainer Series (Daily)", "Solo Explainer Series (Daily)",
    "Transmigration Betrayal Series (Daily)",
}
LONG_LIMIT = 5
SHORTS_LIMIT = 5
FAIL_COOLDOWN_MIN = 15
KEEPER_WF = "Quota Day Keeper"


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
    longs_done = int(longs.get("count", 0)) if longs.get("date") == today else 0
    shorts = load("state/shorts_state.json", {})
    sd = shorts.get("daily") or {}
    shorts_done = int(sd.get("count", 0)) if sd.get("date") == today else 0
    ledger = load("state/quota_ledger.json", {})
    print(f"[{now:%Y-%m-%d %H:%M}Z] quota_day={today} longs={longs_done}/{LONG_LIMIT} "
          f"shorts={shorts_done}/{SHORTS_LIMIT} ledger_date={ledger.get('date')} "
          f"buckets={json.dumps(ledger.get('buckets', {}))}", flush=True)

    r = gh("run", "list", "--repo", REPO, "--limit", "50", "--json",
           "workflowName,status,conclusion,createdAt,updatedAt")
    if r.returncode != 0:
        print("gh run list failed:", r.stderr.strip()[:300], flush=True)
        return 1
    try:
        runs = json.loads(r.stdout or "[]")
    except Exception:
        print("could not parse runs:", (r.stdout or "")[:200], flush=True)
        return 1
    active = [x for x in runs
              if x.get("workflowName") in QUEUE_WFS and x.get("status") != "completed"]
    pending = [x for x in active if x.get("status") != "in_progress"]
    running = [x for x in active if x.get("status") == "in_progress"]
    print("active:", [(x.get("workflowName"), x.get("status")) for x in active], flush=True)
    if pending:
        print("pending slot already occupied - nothing to do", flush=True)
        return 0

    def failed_recently(wf):
        for x in runs:  # newest first
            if x.get("workflowName") == wf and x.get("status") == "completed":
                concl = x.get("conclusion")
                if concl not in ("success", "skipped"):
                    t = parse_dt(x.get("updatedAt") or x.get("createdAt"))
                    if t and (now - t) < timedelta(minutes=FAIL_COOLDOWN_MIN):
                        print(f"{wf}: last run {concl} at {x.get('updatedAt')} "
                              f"- cooldown {FAIL_COOLDOWN_MIN} min", flush=True)
                        return True
                return False
        return False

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

    def dispatch_keeper():
        wake = next_quota_reset(now).strftime("%Y-%m-%dT%H:%M:%SZ")
        cmd = ["workflow", "run", "quota_keeper.yml", "--repo", REPO, "--ref", "main",
               "-f", f"wake_at={wake}"]
        print("DISPATCH keeper:", " ".join(cmd), flush=True)
        if not DRY:
            res = gh(*cmd)
            print("  ->", (res.stdout or res.stderr).strip()[:200] or f"exit {res.returncode}",
                  flush=True)

    run_long = any(x.get("workflowName") == LONG_WF for x in running)
    run_shorts = any(x.get("workflowName") == SHORTS_WF for x in running)

    if run_long:
        if shorts_done < SHORTS_LIMIT and not failed_recently(SHORTS_WF):
            dispatch_shorts()
            return 0
        if longs_done + 1 < LONG_LIMIT and not failed_recently(LONG_WF):
            dispatch_long()
            return 0
        print("long running; nothing else to queue", flush=True)
        return 0

    if run_shorts:
        if longs_done < LONG_LIMIT and not failed_recently(LONG_WF):
            dispatch_long()
            return 0
        print("shorts running; nothing else to queue", flush=True)
        return 0

    if running:
        print("another upload workflow is running; waiting", flush=True)
        return 0

    if longs_done < LONG_LIMIT:
        if not failed_recently(LONG_WF):
            dispatch_long()
        return 0
    if shorts_done < SHORTS_LIMIT:
        if not failed_recently(SHORTS_WF):
            dispatch_shorts()
        return 0
    # Quota day complete -> keep the chain alive until the next 08:00 UTC reset
    # with a sleeping keeper (GitHub cron is heavily delayed on this repo and
    # the local PC may be off). Keeper completion re-triggers this scheduler.
    keeper_active = [x for x in runs
                     if x.get("workflowName") == KEEPER_WF and x.get("status") != "completed"]
    if keeper_active:
        print("quota day complete; keeper already waiting for quota reset", flush=True)
        return 0
    print("quota day complete: 5 longs + 5 shorts done - starting quota-day keeper", flush=True)
    dispatch_keeper()
    return 0


if __name__ == "__main__":
    sys.exit(main())
