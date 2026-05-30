"""Read X Lists back from the live API and report member_count + name.

Read-only. Use it to confirm a build actually landed.

List IDs come from (in priority order):
  1. command-line args:     verify_lists.py <list_id> [<list_id> ...]
  2. else, any *_state.json in the cwd (build_state.json / rebuild_state.json /
     resume_state.json) - the git-ignored files the builders write.

Auth uses the first account in accounts.json, or falls back to .env
(X_AUTH_TOKEN / X_CT0). Any logged-in account can read a public list.
"""
import asyncio
import glob
import json
import os
import re
import sys

from xclient import XClient, XError


def reader_credentials() -> tuple[str, str, str | None, str]:
    """(token, ct0, proxy, label) for a read-only client."""
    if os.path.exists("accounts.json"):
        import accounts
        a = accounts.load_accounts()[0]
        return a["token"], a["ct0"], a.get("proxy"), a["id"]
    from dotenv import load_dotenv
    load_dotenv()
    tok, ct0 = os.getenv("X_AUTH_TOKEN"), os.getenv("X_CT0")
    if not (tok and ct0):
        sys.exit("No accounts.json and no X_AUTH_TOKEN/X_CT0 in .env")
    return tok, ct0, None, "env"


def list_ids_from_state() -> list[str]:
    """Collect list IDs from any builder state file in the cwd."""
    ids: list[str] = []
    for path in glob.glob("*_state.json"):
        try:
            data = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            continue
        # rebuild/resume: {handle: list_id} or {"targets":[{list_id}]} etc.
        for v in _walk(data):
            if isinstance(v, dict) and v.get("list_id"):
                ids.append(str(v["list_id"]))
        if isinstance(data, dict):
            for v in data.values():
                if isinstance(v, str) and v.isdigit():
                    ids.append(v)
    return list(dict.fromkeys(ids))


def _walk(o):
    stack = [o]
    while stack:
        cur = stack.pop()
        yield cur
        if isinstance(cur, dict):
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


async def main():
    ids = sys.argv[1:] or list_ids_from_state()
    if not ids:
        sys.exit("No list IDs given and none found in *_state.json")

    tok, ct0, proxy, label = reader_credentials()
    c = XClient(tok, ct0, proxy=proxy, label=label)
    ok = 0
    try:
        await c.start()
        for lid in ids:
            try:
                meta = await c.get_list(lid)
                mc = meta.get("member_count")
                nm = re.sub(r"[^\x20-\x7e]", "", meta.get("name", ""))
                good = isinstance(mc, int) and mc > 0
                ok += good
                print(f"{'OK ' if good else 'LOW'} mc={mc} "
                      f"https://x.com/i/lists/{lid}  name={nm!r}")
            except XError as e:
                print(f"ERR list {lid}: {str(e)[:60]}")
            await asyncio.sleep(1.0)
    finally:
        await c.aclose()
    print(f"\nverified {ok}/{len(ids)} lists have members")


if __name__ == "__main__":
    asyncio.run(main())
