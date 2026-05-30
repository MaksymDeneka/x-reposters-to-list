#!/usr/bin/env python3
"""
twitter-list - build X (Twitter) Lists from the people who reposted a tweet,
ranked by follower count.

Replaces the manual routine of: Chrome-extension export -> spreadsheet sort ->
copy handles -> create list -> paste & click "Add" one by one.

It talks to X's internal (logged-in) GraphQL API through a small custom client
([xclient.py](xclient.py)) - no paid API keys. The reposters endpoint returns
each user *with* their follower count, which is what makes the "sort by
followers" step possible for free.


FLOW
  1. (you) pick a tweet (or a file of tweets)
  2. fetch everyone who reposted it, with follower counts
  3. sort by followers, keep the top N
  4. export the full ranked list to CSV  (your data artifact)
  5. create a new List
  6. add the top N accounts to it

USAGE
  # One tweet: fetch -> rank -> CSV -> create list -> add top 100
  python main.py https://x.com/user/status/123 --name "AI builders" --count 100

  # Many tweets from a file (one List per tweet, names auto-generated)
  python main.py --targets-file targets.txt --count 30

  # Safe preview: fetch + CSV only, touches nothing on your account
  python main.py https://x.com/user/status/123 --dry-run

  # Add members from a CSV you exported earlier (and maybe hand-edited)
  python main.py --from-csv output/reposters_123_....csv --name "Curated"

AUTH  (.env - see .env.example)
  X_AUTH_TOKEN + X_CT0   (copy both from your logged-in browser's x.com cookies)
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import os
import re
import sys
from datetime import datetime

from dotenv import load_dotenv

from xclient import XClient, XError

OUTPUT_DIR = "output"


# --------------------------------------------------------------------------- #
# auth
# --------------------------------------------------------------------------- #
def make_client() -> XClient:
    load_dotenv()
    auth_token = os.getenv("X_AUTH_TOKEN")
    ct0 = os.getenv("X_CT0")
    if not (auth_token and ct0):
        sys.exit(
            "Missing credentials. Put X_AUTH_TOKEN and X_CT0 in .env\n"
            "(copy both from your logged-in browser: F12 -> Application -> "
            "Cookies -> https://x.com).\nSee .env.example."
        )
    return XClient(auth_token, ct0)


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def parse_tweet_ref(value: str) -> tuple[str | None, str | None]:
    """From a tweet URL or bare ID, return (tweet_id, handle). handle may be None."""
    value = value.strip()
    m = re.search(r"(?:twitter\.com|x\.com)/([^/]+)/status/(\d+)", value)
    if m:
        return m.group(2), m.group(1)
    m = re.search(r"/status/(\d+)", value)
    if m:
        return m.group(1), None
    if value.isdigit():
        return value, None
    return None, None


def extract_tweet_id(value: str) -> str:
    """Single-tweet entrypoint: return the ID or exit with a clear message."""
    tweet_id, _ = parse_tweet_ref(value)
    if not tweet_id:
        sys.exit(f"Could not find a tweet ID in: {value!r}")
    return tweet_id


def _read_text_any_encoding(path: str) -> str:
    """Read a text file regardless of BOM/encoding (Windows often saves UTF-16)."""
    data = open(path, "rb").read()
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    if data[:3] == b"\xef\xbb\xbf":
        return data.decode("utf-8-sig")
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def read_targets(path: str) -> list[str]:
    """Extract all tweet URLs/IDs from a file (whitespace- or newline-separated).

    Tolerant of UTF-16/BOM files (common from Windows editors). De-duplicates
    while preserving order.
    """
    raw = _read_text_any_encoding(path)
    urls = re.findall(r"https?://\S+", raw)
    if not urls:
        # no URLs -> treat each whitespace token that looks like an id as a target
        urls = [t for t in raw.split() if t.isdigit()]
    seen, out = set(), []
    for u in urls:
        u = u.strip().rstrip(",;")
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def list_name_for(handle: str | None, tweet_id: str, count: int) -> str:
    """A short, unique list name per target."""
    who = f"@{handle}" if handle else "tweet"
    return f"Top {count} reposters {who} {tweet_id[-5:]}"


# --------------------------------------------------------------------------- #
# step 4: CSV
# --------------------------------------------------------------------------- #
CSV_FIELDS = [
    "rank", "selected", "screen_name", "name", "followers_count",
    "following_count", "statuses_count", "listed_count",
    "verified", "is_blue_verified", "user_id", "profile_url",
]


def write_csv(path: str, ranked: list[dict], select_count: int) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        for i, u in enumerate(ranked, start=1):
            w.writerow({
                "rank": i,
                "selected": "yes" if i <= select_count else "",
                "screen_name": u["screen_name"],
                "name": u.get("name", ""),
                "followers_count": u.get("followers_count", 0),
                "following_count": u.get("following_count", 0),
                "statuses_count": u.get("statuses_count", 0),
                "listed_count": u.get("listed_count", 0),
                "verified": u.get("verified", False),
                "is_blue_verified": u.get("is_blue_verified", False),
                "user_id": u["id"],
                "profile_url": f"https://x.com/{u['screen_name']}",
            })
    print(f"[csv] wrote {len(ranked)} rows -> {path}")


def read_csv_members(path: str) -> list[tuple[str, str]]:
    """Return [(user_id, screen_name), ...] from an exported CSV.

    If a 'selected' column is present and any row is marked, only marked rows
    are used - so you can curate by editing that column instead of deleting rows.
    """
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    def is_selected(r):
        return r.get("selected", "").strip().lower() in ("yes", "1", "true", "x")

    marked = [r for r in rows if is_selected(r)]
    use = marked if marked else rows
    return [
        (r.get("user_id", "").strip(), r.get("screen_name", "").strip().lstrip("@"))
        for r in use
    ]


# --------------------------------------------------------------------------- #
# steps 5 & 6: create list + add members
# --------------------------------------------------------------------------- #
async def add_members(client: XClient, list_id: str,
                      members: list[tuple[str, str]], delay: float):
    """members: (user_id, screen_name) pairs. Either may be empty; we resolve as needed."""
    ok = skipped = failed = 0
    total = len(members)
    for i, (uid, handle) in enumerate(members, start=1):
        label = f"@{handle}" if handle else (uid or "?")

        if not uid:  # only a handle available (e.g. hand-written CSV) -> resolve to an id
            try:
                uid = (await client.get_user_by_screen_name(handle))["id"]
            except XError as e:
                print(f"  [{i}/{total}] {label}: cannot resolve ({e}); skipped")
                failed += 1
                continue

        try:
            await client.add_list_member(list_id, uid)
            ok += 1
            print(f"  [{i}/{total}] added {label}")
        except XError as e:
            print(f"  [{i}/{total}] {label}: {str(e)[:90]}; skipped")
            skipped += 1
        await asyncio.sleep(delay)

    return ok, skipped, failed


# --------------------------------------------------------------------------- #
# core: process ONE tweet -> ranked reposters -> CSV -> (optionally) a List
# --------------------------------------------------------------------------- #
async def process_tweet(client: XClient, tweet_id: str, handle: str | None,
                        args, list_name: str, description: str) -> dict:
    """Returns a result dict describing what happened (never raises for normal
    'tweet has no reposters / is unavailable' situations)."""
    result = {"tweet_id": tweet_id, "handle": handle, "status": "?",
              "fetched": 0, "added": 0, "skipped": 0, "failed": 0,
              "list_id": None, "csv": None, "error": None}

    print(f"\n=== @{handle or '?'} / {tweet_id} ===")
    print(f"[fetch] reposters (up to {args.max_fetch}) ...")
    try:
        reposters = await client.get_retweeters(
            tweet_id, max_users=args.max_fetch, page_delay=args.page_delay,
            on_page=lambda total, new: print(f"    collected {total} (+{new})"),
        )
    except XError as e:
        print(f"[skip] fetch failed: {str(e)[:120]}")
        result["status"] = "unavailable"
        result["error"] = str(e)[:160]
        return result

    result["fetched"] = len(reposters)
    if not reposters:
        print("[skip] no reposters (none, protected, deleted, or fake id) -> no list created")
        result["status"] = "no_reposters"
        return result

    ranked = sorted(reposters, key=lambda u: u.get("followers_count", 0), reverse=True)
    select_count = args.count or 100
    selected = ranked[:select_count]

    print(f"[sort] {len(ranked)} reposters; top:")
    for u in ranked[:5]:
        print(f"    @{u['screen_name']:<20} {u.get('followers_count', 0):>12,} followers")

    csv_path = os.path.join(OUTPUT_DIR, f"reposters_{tweet_id}_{datetime.now():%Y%m%d_%H%M%S}.csv")
    write_csv(csv_path, ranked, select_count)
    result["csv"] = csv_path

    if args.dry_run:
        print(f"[dry-run] would create {list_name!r} and add top {len(selected)}")
        result["status"] = "dry_run"
        return result

    list_id = await client.create_list(list_name, description, args.private)
    result["list_id"] = list_id
    print(f"[list] created {list_name!r}  https://x.com/i/lists/{list_id}")

    members = [(u["id"], u["screen_name"]) for u in selected]
    ok, sk, fa = await add_members(client, list_id, members, args.delay)
    result["added"], result["skipped"], result["failed"] = ok, sk, fa
    result["status"] = "created"
    print(f"[done] added {ok}, skipped {sk}, failed {fa}  ({list_name})")
    return result


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #
async def run(args) -> None:
    client = make_client()
    await client.start()
    print("[auth] session OK (transaction id built)")
    try:
        if args.targets_file:
            await run_batch(client, args)
        elif args.from_csv:
            await run_from_csv(client, args)
        else:
            await run_single(client, args)
    finally:
        await client.aclose()


async def run_from_csv(client: XClient, args) -> None:
    args.name = args.name or f"Reposters {datetime.now():%Y-%m-%d}"
    members = read_csv_members(args.from_csv)
    if args.count:
        members = members[: args.count]
    print(f"[plan] {len(members)} members from {args.from_csv} -> list {args.name!r}")
    if args.dry_run:
        for _, h in members[:20]:
            print(f"    would add @{h}")
        print("[dry-run] nothing created or added.")
        return
    list_id = await client.create_list(args.name, args.description, args.private)
    print(f"[list] created  https://x.com/i/lists/{list_id}")
    ok, sk, fa = await add_members(client, list_id, members, args.delay)
    print(f"[done] added {ok}, skipped {sk}, failed {fa}")


async def run_single(client: XClient, args) -> None:
    tweet_id, handle = parse_tweet_ref(args.tweet)
    if not tweet_id:
        sys.exit(f"Could not find a tweet ID in: {args.tweet!r}")
    name = args.name or list_name_for(handle, tweet_id, args.count or 100)
    desc = args.description or f"Reposters of https://x.com/{handle or 'i'}/status/{tweet_id}"
    res = await process_tweet(client, tweet_id, handle, args, name, desc)
    if res["status"] == "created":
        print(f"\nlist: https://x.com/i/lists/{res['list_id']}")
        print(f"CSV:  {res['csv']}")


async def run_batch(client: XClient, args) -> None:
    targets = read_targets(args.targets_file)
    print(f"[batch] {len(targets)} targets from {args.targets_file}")
    if not targets:
        print(f"[abort] no tweet URLs/IDs found in {args.targets_file} "
              f"(file is empty or contains no x.com/.../status/<id> links). "
              f"Nothing created.")
        return
    count = args.count or 100
    results = []
    for idx, url in enumerate(targets, start=1):
        tweet_id, handle = parse_tweet_ref(url)
        print(f"\n########## target {idx}/{len(targets)} ##########")
        if not tweet_id:
            print(f"[skip] cannot parse a tweet id from: {url}")
            results.append({"tweet_id": None, "handle": None, "status": "invalid",
                            "fetched": 0, "added": 0, "list_id": None, "url": url})
            continue
        desc = f"Top {count} reposters by followers of {url}"
        name = list_name_for(handle, tweet_id, count)
        res = await process_tweet(client, tweet_id, handle, args, name, desc)
        res["url"] = url
        results.append(res)
        if idx < len(targets):
            await asyncio.sleep(3.0)  # gentle pause between targets

    # verify created lists by reading member_count back
    print("\n========== VERIFY (reading lists back) ==========")
    for r in results:
        if r.get("list_id"):
            try:
                meta = await client.get_list(r["list_id"])
                r["verified_count"] = meta.get("member_count")
                print(f"  {r['list_id']} member_count={meta.get('member_count')} "
                      f"name={meta.get('name')!r}")
            except XError as e:
                r["verified_count"] = f"verify_err: {str(e)[:60]}"
                print(f"  {r['list_id']} verify failed: {str(e)[:80]}")

    _print_batch_summary(results, count)


def _print_batch_summary(results: list[dict], count: int) -> None:
    print("\n========== SUMMARY ==========")
    created = [r for r in results if r["status"] == "created"]
    for i, r in enumerate(results, start=1):
        who = f"@{r['handle']}" if r.get("handle") else "?"
        if r["status"] == "created":
            vc = r.get("verified_count", "?")
            print(f"{i:>2}. OK     {who:<14} added={r['added']:<3} "
                  f"verified={vc:<4} https://x.com/i/lists/{r['list_id']}")
        elif r["status"] == "no_reposters":
            print(f"{i:>2}. EMPTY  {who:<14} 0 reposters retrievable (no list created)")
        elif r["status"] == "unavailable":
            print(f"{i:>2}. UNAVAIL{who:<14} tweet unavailable / fake id (no list created)")
        elif r["status"] == "invalid":
            print(f"{i:>2}. BADURL {'':<14} {r.get('url','')}")
        elif r["status"] == "dry_run":
            print(f"{i:>2}. DRYRUN {who:<14} fetched={r['fetched']} (nothing created)")
        else:
            print(f"{i:>2}. {r['status']:<6} {who}")
    print(f"\nLists created: {len(created)} / {len(results)} targets "
          f"(top {count} reposters by followers each)")


def parse_args():
    p = argparse.ArgumentParser(
        description="Build X List(s) from a tweet's reposters, ranked by follower count.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("tweet", nargs="?", help="Tweet URL or numeric ID")
    p.add_argument("--targets-file", dest="targets_file",
                   help="File of tweet URLs/IDs (one List built per tweet)")
    p.add_argument("--name", help="List name (single-tweet mode; auto in batch mode)")
    p.add_argument("--description", default="", help="List description (single-tweet mode)")
    p.add_argument("--count", type=int, default=None,
                   help="How many top accounts to add (default 100)")
    p.add_argument("--max-fetch", type=int, default=1000, dest="max_fetch",
                   help="Max reposters to pull before ranking (default 1000)")
    p.add_argument("--private", action="store_true", help="Make the list(s) private")
    p.add_argument("--dry-run", action="store_true",
                   help="Fetch + export CSV only; create/add nothing")
    p.add_argument("--from-csv", dest="from_csv",
                   help="Skip fetching; add members from this CSV (honors 'selected' column)")
    p.add_argument("--delay", type=float, default=2.5,
                   help="Seconds between member adds (default 2.5)")
    p.add_argument("--page-delay", type=float, default=1.0, dest="page_delay",
                   help="Seconds between fetch pages (default 1.0)")
    args = p.parse_args()
    if not (args.tweet or args.from_csv or args.targets_file):
        p.error("provide a tweet URL/ID, --targets-file PATH, or --from-csv PATH")
    return args


def main():
    args = parse_args()
    try:
        asyncio.run(run(args))
    except XError as e:
        if e.status == 401:
            sys.exit("Auth failed (401). Your X_AUTH_TOKEN/X_CT0 expired - "
                     "copy fresh values from your browser into .env.")
        sys.exit(f"X API error: {e}")
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")


if __name__ == "__main__":
    main()
