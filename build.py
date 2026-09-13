"""Distributed multi-account builder: one List per target tweet, spread across
several X accounts so no single account hits the add-member throttle.

WHY DISTRIBUTE
    X throttles list-member *adds* per account (hard, ~hours-to-a-day cooldown
    once tripped). And only a list's OWNER can add members. So to build many
    lists quickly you spread them across accounts: each account owns and fills
    only a few lists, staying under its own quota.

Reads (all git-ignored):
    accounts.json   - the accounts + their proxy_index (see accounts.example.json)
    proxies.txt     - host:port:user:pass per line   (see proxies.example.txt)
    <targets-file>  - tweet URLs/IDs, one per line

Writes build_state.json -> resumable + idempotent (never duplicates a list or a
member). Re-run after a throttle/interruption and it continues where it stopped.

Usage:  build.py <targets-file> [count] [delay_seconds]
        defaults: count=30  delay=8.0
"""
import asyncio
import csv as csvmod
import glob
import json
import os
import sys
from collections import Counter
from datetime import datetime

import main as mainmod
from xclient import XClient, XError

STATE = "build_state.json"
THROTTLE = "allowed to add members"
CANT_CREATE = "cannot create lists"
BACKFILL_WINDOW = 20


def load_accounts():
    import accounts
    return accounts.load_accounts()


def csv_for(tweet_id):
    hits = sorted(glob.glob(f"output/reposters_{tweet_id}_*.csv"))
    return hits[-1] if hits else None


def ranked_from_csv(path):
    rows = list(csvmod.DictReader(open(path, encoding="utf-8-sig")))
    rows.sort(key=lambda r: int(r["rank"]))
    return [(r["user_id"].strip(), r["screen_name"].strip()) for r in rows]


def load_state():
    if os.path.exists(STATE):
        return json.load(open(STATE))
    return {"lists": {}}          # keyed by tweet_id -> {list_id, account, done, count}


def save_state(s):
    json.dump(s, open(STATE, "w"), indent=2)


async def ensure_csv(client, tweet_id, count):
    path = csv_for(tweet_id)
    if path:
        return path
    print(f"    [fetch] reposters for {tweet_id} ...")
    # Reads are idempotent, so a transient X-side error (e.g. HTTP 503) is safe
    # to retry — unlike a mutation. Retry a few times before giving up.
    reposters = None
    for attempt in range(3):
        try:
            reposters = await client.get_retweeters(tweet_id, max_users=1000, page_delay=1.5)
            break
        except XError as e:
            if attempt == 2:
                raise
            print(f"      ! fetch attempt {attempt + 1} failed ({str(e)[:40]}); retrying")
            await asyncio.sleep(5 * (attempt + 1))
    ranked = sorted(reposters, key=lambda u: u.get("followers_count", 0), reverse=True)
    path = os.path.join("output",
                        f"reposters_{tweet_id}_{datetime.now():%Y%m%d_%H%M%S}.csv")
    mainmod.write_csv(path, ranked, count)
    return path


async def build_one(client, tweet_id, handle, count, delay, state):
    """Create+fill one list on `client`. Returns 'done' | 'throttled' | 'error'."""
    rec = state["lists"].setdefault(tweet_id, {})
    # 1) ensure list exists, persist id immediately
    if not rec.get("list_id"):
        url = (f"https://x.com/{handle}/status/{tweet_id}" if handle
               else f"https://x.com/i/status/{tweet_id}")
        name = mainmod.list_name_for(handle, tweet_id, count)
        try:
            rec["list_id"] = await client.create_list(
                name, f"Top {count} reposters by followers of {url}", False)
        except XError as e:
            if CANT_CREATE in str(e).lower():
                return "cant_create"
            raise
        rec["account"] = client.label
        save_state(state)
        print(f"    [list] created {rec['list_id']}")

    lid = rec["list_id"]
    # Wrap the whole fill in a guard: a transient read error (fetch / get_list /
    # get_list_members hitting e.g. HTTP 503) must NOT crash the whole batch.
    # Return "error" so main() can move on and a later resume retries this target
    # (it's idempotent — the list already exists and member adds are deduped).
    try:
        members = ranked_from_csv(await ensure_csv(client, tweet_id, count))
        desired, backfill = members[:count], members[count:count + BACKFILL_WINDOW]
        current = {u["id"] for u in await client.get_list_members(lid, max_users=100)}
        target_mc = min(count, len(desired))

        for uid, h in [m for m in desired if m[0] not in current] + backfill:
            mc = (await client.get_list(lid)).get("member_count") or 0
            if mc >= target_mc:
                break
            if not uid or uid in current:
                continue
            try:
                await client.add_list_member(lid, uid)
                current.add(uid)
                print(f"      + @{h}")
            except XError as e:
                if THROTTLE in str(e).lower():
                    return "throttled"
                print(f"      ! @{h}: {str(e)[:50]}")
            await asyncio.sleep(delay)

        final = (await client.get_list(lid)).get("member_count")
    except XError as e:
        print(f"    ! fill error on {lid}: {str(e)[:70]} (will retry on resume)")
        return "error"
    rec["count"] = final
    rec["done"] = isinstance(final, int) and final >= target_mc
    save_state(state)
    print(f"    [done] {lid} member_count={final}")
    return "done" if rec["done"] else "incomplete"


async def main():
    if len(sys.argv) < 2:
        sys.exit("usage: build.py <targets-file> [count] [delay]")
    targets_file = sys.argv[1]
    count = int(sys.argv[2]) if len(sys.argv) > 2 else 30
    delay = float(sys.argv[3]) if len(sys.argv) > 3 else 8.0

    targets = mainmod.read_targets(targets_file)
    accts = load_accounts()
    state = load_state()
    print(f"[batch] {len(targets)} targets, {len(accts)} accounts, "
          f"top {count} each, {delay}s/add")

    # connect every account once (clients reused across targets)
    clients, dead = {}, set()
    for a in accts:
        c = XClient(a["token"], a["ct0"], proxy=a.get("proxy"), label=a["id"])
        try:
            await c.start()
            clients[a["id"]] = c
            print(f"[auth] {a['id']} OK")
        except XError as e:
            print(f"[auth] {a['id']} FAIL: {str(e)[:60]} (skipping)")
            dead.add(a["id"])

    usable = [a["id"] for a in accts if a["id"] in clients]
    if not usable:
        sys.exit("no usable accounts")

    # Distribute targets over usable accounts (least-loaded first); an account
    # that throttles or can't create lists is retired for the rest of the run.
    retired = set()
    try:
        for url in targets:
            tweet_id, handle = mainmod.parse_tweet_ref(url)
            if not tweet_id:
                print(f"[skip] unparseable: {url}")
                continue
            rec = state["lists"].get(tweet_id, {})
            if rec.get("done"):
                print(f"[skip] @{handle or tweet_id}: already done -> {rec['list_id']}")
                continue

            # RESUME-SAFE OWNERSHIP: if a list already exists for this target, only
            # its OWNER can add members. Pin it to that account instead of letting
            # the round-robin hand it to a different (non-owner) account.
            pinned = rec.get("account") if rec.get("list_id") else None
            placed = False
            if pinned:
                if pinned in clients and pinned not in retired:
                    print(f"\n== @{handle or tweet_id} on {pinned} (resume: owns {rec['list_id']}) ==")
                    status = await build_one(clients[pinned], tweet_id, handle,
                                             count, delay, state)
                    if status in ("done", "incomplete"):
                        placed = True
                    elif status == "throttled":
                        print(f"[retire] {pinned} throttled; its list must wait for cooldown")
                        retired.add(pinned)
                    else:
                        print(f"[defer] @{handle or tweet_id}: {status} on owner {pinned}; re-run to retry")
                else:
                    print(f"[defer] @{handle or tweet_id}: owner {pinned} unavailable; re-run to retry")
                continue  # never round-robin an already-owned list to another account

            for _ in range(len(usable)):
                # Pick the LEAST-LOADED usable account (lists it already owns,
                # per persisted state). Keeps ~1 list/account and survives resume:
                # accounts that finished earlier targets are naturally skipped.
                load = Counter(r.get("account") for r in state["lists"].values()
                               if r.get("account"))
                candidates = [a for a in usable if a not in retired]
                if not candidates:
                    break
                aid = min(candidates, key=lambda a: load.get(a, 0))
                print(f"\n== @{handle or tweet_id} on {aid} ==")
                status = await build_one(clients[aid], tweet_id, handle,
                                         count, delay, state)
                if status in ("done", "incomplete"):
                    placed = True
                    break
                if status == "throttled":
                    print(f"[retire] {aid} throttled; trying another account")
                    retired.add(aid)
                elif status == "cant_create":
                    print(f"[retire] {aid} cannot create lists; trying another")
                    retired.add(aid)
                elif status == "error":
                    # A list may have been created before the error (id is now in
                    # state). Don't try another account — that would create a
                    # duplicate. Leave it for the owner-pinned path on resume.
                    print(f"[defer] @{handle or tweet_id}: transient error; re-run to retry")
                    break
            if not placed:
                print(f"[stop] no usable account left for @{handle or tweet_id}")
                if len(retired) >= len(usable):
                    break
    finally:
        for c in clients.values():
            await c.aclose()

    done = sum(1 for r in state["lists"].values() if r.get("done"))
    print(f"\n[summary] complete={done}/{len(targets)}  (state in {STATE})")


if __name__ == "__main__":
    asyncio.run(main())
