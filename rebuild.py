"""(Re)build ONE List for a single tweet, on a chosen account.

Useful for retries: if a list was lost (e.g. its owning account got suspended)
or a build stopped partway, this rebuilds/tops-up just that one.

Idempotent: persists the new list_id to rebuild_state.json immediately, so a
re-run resumes adding members instead of creating a duplicate.

Backfill: if some of the top-N don't "stick" (a ranked reposter deactivated /
suspended since capture -> X silently no-ops the add), it walks further down the
ranked CSV to reach a real N. Stops cleanly if the add-throttle appears.

Usage:
  rebuild.py <tweet_url_or_id> <account_id> [count] [delay_seconds]

  <account_id>  must exist in accounts.json (proxy=null -> local/real IP).
  Needs a ranked CSV in output/ for that tweet; if absent, it fetches one.
"""
import asyncio
import csv as csvmod
import glob
import json
import os
import sys
from datetime import datetime

import main as mainmod
from xclient import XClient, XError

STATE = "rebuild_state.json"
THROTTLE = "allowed to add members"
BACKFILL_WINDOW = 20          # how far past rank-N we'll go to fill gaps


def load_acct(aid):
    import accounts
    for a in accounts.load_accounts():
        if a["id"] == aid:
            return a
    raise SystemExit(f"account {aid!r} not in accounts.json")


def csv_for(tweet_id):
    hits = sorted(glob.glob(f"output/reposters_{tweet_id}_*.csv"))
    return hits[-1] if hits else None


def ranked_from_csv(path):
    rows = list(csvmod.DictReader(open(path, encoding="utf-8-sig")))
    rows.sort(key=lambda r: int(r["rank"]))
    return [(r["user_id"].strip(), r["screen_name"].strip()) for r in rows]


def load_state():
    return json.load(open(STATE)) if os.path.exists(STATE) else {}


def save_state(s):
    json.dump(s, open(STATE, "w"), indent=2)


async def main():
    if len(sys.argv) < 3:
        sys.exit("usage: rebuild.py <tweet_url_or_id> <account_id> [count] [delay]")
    tweet_id, handle = mainmod.parse_tweet_ref(sys.argv[1])
    if not tweet_id:
        sys.exit(f"could not parse a tweet id from {sys.argv[1]!r}")
    acct = load_acct(sys.argv[2])
    count = int(sys.argv[3]) if len(sys.argv) > 3 else 30
    delay = float(sys.argv[4]) if len(sys.argv) > 4 else 8.0
    key = handle or tweet_id

    c = XClient(acct["token"], acct["ct0"], proxy=acct.get("proxy"), label=acct["id"])
    throttled = False
    try:
        await c.start()
        print(f"[auth] {acct['id']} OK")

        # ensure we have ranked reposters
        path = csv_for(tweet_id)
        if not path:
            print("[fetch] no CSV; fetching reposters ...")
            reposters = await c.get_retweeters(tweet_id, max_users=1000, page_delay=1.5)
            ranked = sorted(reposters, key=lambda u: u.get("followers_count", 0),
                            reverse=True)
            path = os.path.join("output",
                                f"reposters_{tweet_id}_{datetime.now():%Y%m%d_%H%M%S}.csv")
            mainmod.write_csv(path, ranked, count)
        members = ranked_from_csv(path)
        desired, backfill = members[:count], members[count:count + BACKFILL_WINDOW]

        # create (or resume) the list, persisting its id immediately
        st = load_state()
        lid = st.get(key)
        if not lid:
            url = f"https://x.com/{handle}/status/{tweet_id}" if handle \
                  else f"https://x.com/i/status/{tweet_id}"
            name = mainmod.list_name_for(handle, tweet_id, count)
            lid = await c.create_list(name, f"Top {count} reposters by followers of {url}", False)
            st[key] = lid
            save_state(st)
            print(f"[list] created {lid}")
        else:
            print(f"[list] resuming {lid}")

        current = {u["id"] for u in await c.get_list_members(lid, max_users=100)}
        queue = [m for m in desired if m[0] not in current] + backfill
        target_mc = min(count, len(desired))

        for uid, h in queue:
            mc = (await c.get_list(lid)).get("member_count") or 0
            if mc >= target_mc:
                break
            if not uid or uid in current:
                continue
            try:
                await c.add_list_member(lid, uid)
                current.add(uid)
                print(f"  + @{h}")
            except XError as e:
                if THROTTLE in str(e).lower():
                    print("[THROTTLED] stopping cleanly; re-run later to continue.")
                    throttled = True
                    break
                print(f"  ! @{h}: {str(e)[:50]}")
            await asyncio.sleep(delay)

        final = (await c.get_list(lid)).get("member_count")
        print(f"[done] list {lid} member_count={final} "
              f"https://x.com/i/lists/{lid}")
    finally:
        await c.aclose()
    sys.exit(2 if throttled else 0)


if __name__ == "__main__":
    asyncio.run(main())
