"""series_gate.py - reserve the day's upload slots for the 5 main long videos.

Extra series (God-Level, Betrayal, Transmigration) share the same Google Cloud
project as the main long pipeline. They must not upload until the day's 5 long
uploads are finished, otherwise they steal quota from the 5-long target.

Exit 0 = series may run, 1 = skip this slot.
"""
import json
import sys
from pathlib import Path

import quota_ledger

STATE = Path(__file__).parent / "state" / "daily_uploads.json"
LONG_LIMIT = 5


def main():
    today = quota_ledger.quota_day()
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        state = {}
    count = int(state.get("count", 0)) if state.get("date") == today else 0

    if count < LONG_LIMIT:
        print(f"series gate: run=false - main longs {count}/{LONG_LIMIT} not finished yet")
        return 1
    if not quota_ledger.can_upload(1):
        print("series gate: run=false - " + quota_ledger.summary())
        return 1
    print(f"series gate: run=true - main longs {count}/{LONG_LIMIT} done, quota available")
    return 0


if __name__ == "__main__":
    sys.exit(main())
