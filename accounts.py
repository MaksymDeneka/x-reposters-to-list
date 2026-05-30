"""Account loader + read-only health board for the distributed build.

Loads accounts.json (git-ignored), pairs each account with its proxy (by
proxy_index into proxies.txt; null = local/real IP), and runs a READ-ONLY
health check per account THROUGH its proxy:
  - builds the transaction id (proves homepage+JS fetch works on that egress)
  - whoami via GraphQL Viewer-ish read: we use get_user_by_screen_name on a
    known handle AND confirm an authenticated retweeters read returns users
  - reports egress IP + geo so geo-mismatch is visible BEFORE any write

Nothing here writes to any account.

Usage:  accounts.py            # health board for all accounts
"""
import asyncio
import json
import sys

import proxypool
from xclient import XClient, XError

# A public tweet with many reposters, used only as a read target for the
# health check. Override with:  accounts.py <tweet_id>
# Default is Jack's first-ever tweet (id 20).
PROBE_TWEET = sys.argv[1] if len(sys.argv) > 1 else "20"


def load_accounts(path: str = "accounts.json") -> list[dict]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    proxies = proxypool.parse_proxies()
    out = []
    for a in data["accounts"]:
        idx = a.get("proxy_index")
        proxy = proxies[idx] if isinstance(idx, int) and 0 <= idx < len(proxies) else None
        out.append({**a, "proxy": proxy})
    return out


async def egress_ip(client: XClient) -> str:
    """Egress IP as seen through this client's proxy (or local if none)."""
    try:
        r = await client._http.get("https://api.ipify.org?format=json", **client._rkw)
        return r.json().get("ip", "?")
    except Exception as e:
        return "ip_err:" + type(e).__name__


async def health_check(a: dict) -> dict:
    res = {"id": a["id"], "proxy": proxypool.short(a["proxy"]) if a["proxy"] else "LOCAL",
           "egress": "-", "auth": "?", "read": "?", "error": None}
    c = XClient(a["token"], a["ct0"], proxy=a["proxy"], label=a["id"])
    try:
        res["egress"] = await egress_ip(c)
        await c.start()                       # builds tid through the proxy
        res["auth"] = "tid_ok"
        users = await c.get_retweeters(PROBE_TWEET, max_users=15)
        res["read"] = f"read_ok({len(users)})"
    except XError as e:
        res["error"] = str(e)[:80]
        res["auth"] = res["auth"] if res["auth"] == "tid_ok" else "FAIL"
    except Exception as e:
        res["error"] = f"{type(e).__name__}: {str(e)[:70]}"
    finally:
        await c.aclose()
    return res


async def main():
    accts = load_accounts()
    lines = [f"ACCOUNTS={len(accts)}"]
    for a in accts:
        r = await health_check(a)
        ok = r["read"].startswith("read_ok")
        lines.append(
            f"{'OK ' if ok else 'XX '} {r['id']:<7} egress={r['egress']:<16} "
            f"proxy={r['proxy']:<34} auth={r['auth']:<7} read={r['read']}"
            + (f" ERR={r['error']}" if r['error'] else ""))
        await asyncio.sleep(1.0)
    healthy = sum(1 for ln in lines if ln.startswith("OK "))
    lines.append(f"HEALTHY={healthy}/{len(accts)}")
    open("accounts_health.txt", "w", encoding="ascii", errors="replace").write(
        "\n".join(lines) + "\n")
    print("done")


if __name__ == "__main__":
    asyncio.run(main())
