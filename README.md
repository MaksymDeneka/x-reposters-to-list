# x-reposters-to-list

Turn the **reposters of a tweet** into an **X (Twitter) List**, ranked by follower count — from the command line.

Replaces the manual loop: Chrome-extension export → spreadsheet sort → copy handles → create list → paste + click "Add" a hundred times.

No paid API keys. It drives X's internal logged-in GraphQL API with your session cookies. The reposters endpoint returns each user **with their follower count**, which is what lets it sort by followers for free — the website UI and the official free API don't give you that.

> ⚠️ **Read [Ethics & ToS](#ethics--tos) before using.** This automates a logged-in account against X's internal API, which is against X's Terms of Service. Use accounts you can afford to lose.

---

## What it does

1. You pick a tweet (or a file of tweets).
2. It fetches everyone who reposted it, **with follower counts**.
3. Sorts by followers, keeps the top N.
4. Writes the full ranked list to a CSV (your data artifact, also used to curate).
5. Creates an X List.
6. Adds the top N accounts to it.

---

## Quick start (single account)

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt   # Windows
# .venv/bin/python      -m pip install -r requirements.txt    # macOS/Linux

cp .env.example .env        # then paste your auth_token + ct0 cookies
```

Get the two cookies from a logged-in `x.com` session: `F12 → Application → Cookies → https://x.com`, copy `auth_token` and `ct0` into `.env`.

```bash
# Safe preview — fetch + rank + CSV, changes nothing on your account
.venv/Scripts/python.exe main.py https://x.com/user/status/123 --dry-run

# Full run — create the list and add the top 100
.venv/Scripts/python.exe main.py https://x.com/user/status/123 --name "My list" --count 100

# Many tweets, one list each
.venv/Scripts/python.exe main.py --targets-file targets.txt --count 30

# Add from a CSV you exported/curated earlier
.venv/Scripts/python.exe main.py --from-csv output/reposters_123_....csv --name "Curated"
```

### Curating with the CSV
The CSV has a `selected` column (top-N pre-marked `yes`). With `--from-csv`, if **any** row is marked, only marked rows are added — curate by editing that one column, no row-deleting needed.

### main.py options
| Flag | Default | Meaning |
|------|---------|---------|
| `tweet` | — | Tweet URL or numeric ID (positional) |
| `--targets-file` | — | File of tweet URLs/IDs (one List per tweet) |
| `--name` | `Reposters <date>` | List name (single-tweet mode) |
| `--count` | `100` | How many top accounts to add |
| `--max-fetch` | `1000` | How many reposters to pull before ranking |
| `--private` | off | Make the list private |
| `--dry-run` | off | Fetch + CSV only; create/add nothing |
| `--from-csv` | — | Add members from a CSV instead of fetching |
| `--delay` | `2.5` | Seconds between each member add (be gentle) |

---

## Scaling: the distributed multi-account builder

X enforces two hard limits you'll hit when building many lists:

- **Per-account add throttle.** Add members too fast (we tripped it around ~90 adds in a few minutes) and X blocks *all* further adds on that account for hours — up to a day.
- **Owner-only adds.** Only a list's **owner** account can add members to it. You can't have helper accounts fill one account's list.

So bulk building is distributed: **one list per tweet, spread across several accounts**, each account owning and filling only a few lists, staying under its own quota — each account ideally on its own stable, geo-matched proxy IP so they aren't trivially linkable.

```bash
cp accounts.example.json accounts.json    # fill in token+ct0 per account
cp proxies.example.txt   proxies.txt      # one proxy per line (host:port:user:pass)

# health board — read-only; confirms each account authenticates through its proxy
.venv/Scripts/python.exe accounts.py

# build one list per target tweet, distributed across the accounts
.venv/Scripts/python.exe build.py targets.txt 30 8       # 30 members, 8s/add

# read the results back from the API
.venv/Scripts/python.exe verify_lists.py                 # reads *_state.json

# rebuild / top-up a single list (e.g. after an account was suspended)
.venv/Scripts/python.exe rebuild.py <tweet_url> <account_id> 30 8
```

`build.py` is **idempotent and resumable**: it records progress in `build_state.json`, never duplicates a list or member, retires an account that throttles or can't create lists, and you can just re-run it to continue.

- `accounts.json` — accounts + which proxy each uses (`proxy_index`; `null` = your real IP). Template: [accounts.example.json](accounts.example.json).
- `proxies.txt` — `host:port:user:pass` per line. Template: [proxies.example.txt](proxies.example.txt). Residential/mobile ≫ datacenter; keep each account on a stable, geo-matched IP.

---

## How it works (and why not plain twikit)

The obvious choice was [`twikit`](https://github.com/d60/twikit), but the current release is **broken against live x.com in two ways**:

1. **Transaction-id.** Every X GraphQL call needs an `X-Client-Transaction-Id` header, derived from a hash scraped off the homepage. twikit fetches the homepage with stale headers (401) and parses the script URL with an outdated regex (X changed its webpack chunk format) → `Couldn't get KEY_BYTE indices`, nothing works.
2. **Response parsing.** Even past that, its User model raises `KeyError` on X's current JSON shape.

[`xclient.py`](xclient.py) is a small resilient client that **reuses the parts of twikit that are still correct** — its GraphQL endpoint IDs, feature flags, and the transaction-id *crypto* — while doing the brittle parts itself:

- fetches the homepage with **[`curl_cffi`](https://github.com/yifeikong/curl_cffi)** impersonating Chrome's TLS/JA3 (plain Python TLS is a standing flag behind Cloudflare), and resolves the `ondemand.s` script via X's **current** webpack chunk map;
- builds the transaction-id with twikit's (correct) math;
- sends every request itself, with a per-client cookie jar + optional proxy, and parses responses defensively (tolerates X moving fields between `legacy`/`core`).

Endpoint IDs and feature flags are read from twikit at runtime, so `pip install -U twikit` usually keeps them fresh. If fetching breaks again, `XClient._build_transaction` is the first place to look.

**Files:** [main.py](main.py) single-account CLI · [xclient.py](xclient.py) the X client · [build.py](build.py) distributed builder · [accounts.py](accounts.py) account/proxy loader + health board · [proxypool.py](proxypool.py) proxy parsing/probe · [rebuild.py](rebuild.py) single-list rebuild · [verify_lists.py](verify_lists.py) read-back verifier · [test_offline.py](test_offline.py) offline tests.

---

## Tests

```bash
.venv/Scripts/python.exe test_offline.py
```

Covers the network-free logic: URL/ID parsing, follower sorting, CSV round-trip + curation filter, the GraphQL response/cursor parser, and targets-file reading (incl. UTF-16/BOM and empty-file handling).

---

## Known limits & gotchas

- **Reposter coverage is capped by X, not this tool.** X's Retweeters API serves only a limited window then stops paginating. For a tweet showing 322 reposts we retrieved 196 — and the Twitter-Exporter Chrome extension retrieved the *exact same 196*. The rest are deleted/suspended/protected accounts plus X's depth cap. No free tool can exceed it.
- **Member counts can land at N-1.** If a ranked reposter deactivated since capture, X silently no-ops that add. The builders backfill from further down the ranked CSV to reach a real N.
- **Fresh accounts are fragile.** Brand-new accounts may be unable to create lists at all (`"You cannot create lists"`), and accounts that immediately fire many adds from a new IP can get **suspended** (which deletes their lists). Warm accounts up; pace gently.
- **Lists can't change owner.** X has no ownership-transfer, so distributed lists stay spread across the building accounts (each is still publicly viewable by URL).

---

## Ethics & ToS

This project automates a logged-in X account through X's private/internal API. That is **against X's Terms of Service**, and the multi-account + proxy setup is explicitly the kind of thing platforms' anti-abuse systems target. Realistic consequences include rate-limiting, **account suspension** (we had accounts suspended during development), and loss of any lists they own.

It's published as a technical reference for working with X's internal API, transaction-id generation, and resilient HTTP clients. **Use it only with accounts and data you control and can afford to lose, and at your own risk.** Don't use it to harass, scrape people's data for abuse, or evade enforcement against bad behavior.

---

## Security

`.env`, `accounts.json`, `proxies.txt`, `cookies.json`, the `*_state.json` runtime files, and `output/` are all git-ignored — they hold live session cookies, proxy passwords, and collected data. Don't commit them. If a session leaks, log the account out (or rotate the cookies) to invalidate it.
