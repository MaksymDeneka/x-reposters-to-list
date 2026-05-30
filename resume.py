"""Idempotent, GENTLE resume for the 10-target batch.

Why this exists: a fast run (1.8s/add, ~94 adds in 3 min) tripped X's account
write-throttle hard. This finishes the remaining lists at a human pace and with
a hard per-session cap, so it can never blast through the quota again.

Each run:
  - loads resume_state.json (records list_id + done per target)
  - for each not-done target:
      * creates its List if missing (desc = source tweet URL), persisting the
        new list_id IMMEDIATELY so a later run never makes a duplicate
      * ensures a ranked reposter CSV exists (fetches if missing)
      * reads the list's CURRENT members from X, adds only the missing top-N
  - paces adds with a long, jittered delay
  - stops the WHOLE run cleanly when EITHER:
      * X's add-throttle reappears              -> exit 2  (wait longer, rerun)
      * this session's add cap is reached       -> exit 3  (rerun soon)
  - exit 0 = everything complete; exit 1 = finished with leftovers/errors

Safe to run repeatedly: never duplicates a list or a member.

Usage:  resume.py [base_delay_seconds] [max_adds_per_run]
        defaults: base_delay=22  max_adds_per_run=25
"""
import asyncio
import glob
import json
import os
import random
import sys
from datetime import datetime

from dotenv import load_dotenv

import main
from xclient import XClient, XError

load_dotenv()
STATE = "resume_state.json"
THROTTLE_MARK = "allowed to add members"


def load_state():
    with open(STATE, encoding="utf-8") as f:
        return json.load(f)


def save_state(st):
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)


def csv_for(tweet_id):
    hits = sorted(glob.glob(f"output/reposters_{tweet_id}_*.csv"))
    return hits[-1] if hits else None


def is_throttle(e: XError) -> bool:
    return THROTTLE_MARK in str(e).lower()


async def gentle_sleep(base: float):
    """Human-ish pause: base + up to ~60% jitter."""
    await asyncio.sleep(base + random.uniform(0, base * 0.6))


async def desired_members(client, t, count):
    """Top-`count` reposters for this target; fetch + write a CSV if we lack one."""
    path = csv_for(t["tweet"])
    if not path:
        print(f"    [fetch] no CSV for @{t['handle']}; fetching reposters ...", flush=True)
        reposters = await client.get_retweeters(t["tweet"], max_users=1000, page_delay=1.5)
        ranked = sorted(reposters, key=lambda u: u.get("followers_count", 0), reverse=True)
        path = os.path.join("output",
                            f"reposters_{t['tweet']}_{datetime.now():%Y%m%d_%H%M%S}.csv")
        main.write_csv(path, ranked, count)
    return main.read_csv_members(path)[:count]


async def run():
    base_delay = float(sys.argv[1]) if len(sys.argv) > 1 else 22.0
    max_adds = int(sys.argv[2]) if len(sys.argv) > 2 else 25

    st = load_state()
    count = st.get("count", 30)
    client = XClient(os.getenv("X_AUTH_TOKEN"), os.getenv("X_CT0"))
    await client.start()
    print(f"[auth] session OK | pace base={base_delay}s jittered, cap={max_adds} adds/session",
          flush=True)

    session_added = 0
    stop_reason = None  # "throttle" | "cap" | None

    try:
        for t in st["targets"]:
            if t.get("done") or stop_reason:
                continue
            tag = f"@{t['handle']}"

            # 1) ensure the list exists (persist id immediately)
            if not t.get("list_id"):
                url = f"https://x.com/{t['handle']}/status/{t['tweet']}"
                name = main.list_name_for(t["handle"], t["tweet"], count)
                desc = f"Top {count} reposters by followers of {url}"
                try:
                    t["list_id"] = await client.create_list(name, desc, False)
                    save_state(st)
                    print(f"[list] created {tag} -> {t['list_id']}", flush=True)
                except XError as e:
                    print(f"[stop] {tag}: create_list failed: {str(e)[:80]}", flush=True)
                    stop_reason = "throttle" if is_throttle(e) else "error"
                    break
                await gentle_sleep(base_delay)

            # 2) what we want vs what's already there
            try:
                desired = await desired_members(client, t, count)
            except XError as e:
                print(f"[skip] {tag}: fetch failed: {str(e)[:80]}", flush=True)
                continue
            current = {u["id"] for u in await client.get_list_members(t["list_id"], max_users=100)}
            missing = [(uid, h) for (uid, h) in desired if uid and uid not in current]
            print(f"[plan] {tag}: have {len(current)}, want {len(desired)}, missing {len(missing)}",
                  flush=True)

            # 3) add the missing, gently; honor session cap + throttle
            for uid, h in missing:
                if session_added >= max_adds:
                    stop_reason = "cap"
                    print(f"[cap] reached {max_adds} adds this session; pausing.", flush=True)
                    break
                try:
                    await client.add_list_member(t["list_id"], uid)
                    session_added += 1
                    print(f"    + @{h}  ({session_added}/{max_adds})", flush=True)
                except XError as e:
                    if is_throttle(e):
                        print(f"[THROTTLED] {tag} after +{session_added} this session; stopping.",
                              flush=True)
                        stop_reason = "throttle"
                        break
                    print(f"    ! @{h}: {str(e)[:60]}; skipped", flush=True)
                await gentle_sleep(base_delay)

            if stop_reason:
                save_state(st)
                break

            # 4) verify + mark done
            final = await client.get_list(t["list_id"])
            mc = final.get("member_count")
            t["member_count"] = mc
            t["done"] = isinstance(mc, int) and mc >= min(count, len(desired))
            save_state(st)
            print(f"[done] {tag}: member_count={mc} done={t['done']}", flush=True)
            await gentle_sleep(base_delay)
    finally:
        save_state(st)
        await client.aclose()

    remaining = [t for t in st["targets"] if not t.get("done")]
    complete = len(st["targets"]) - len(remaining)
    print(f"\n[summary] complete={complete}/{len(st['targets'])} | "
          f"added_this_session={session_added} | stop_reason={stop_reason or 'none'}",
          flush=True)
    for t in remaining:
        print(f"   todo @{t['handle']} list={t.get('list_id')} mc={t.get('member_count')}",
              flush=True)

    if stop_reason == "throttle":
        print("[exit] throttled — wait longer, then rerun.", flush=True)
        return 2
    if stop_reason == "cap":
        print("[exit] session cap reached — rerun after a pause.", flush=True)
        return 3
    return 0 if not remaining else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(run()))
