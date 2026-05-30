"""xclient - a tiny, resilient X (Twitter) GraphQL client.

WHY THIS EXISTS
    twikit 2.3.3 (latest) is broken against the current x.com in TWO places:
      1. transaction-id: it scrapes the homepage with stale headers (401) and an
         outdated regex, so it can't build the required X-Client-Transaction-Id.
      2. response parsing: its User/timeline models raise KeyError on X's
         current JSON shape.
    BUT twikit's *request spec* (GraphQL endpoint IDs + feature flags) and its
    *transaction-id crypto* are correct. So this module:
      - borrows the endpoint IDs + feature dicts from twikit at runtime
        (so `pip install -U twikit` keeps them fresh),
      - borrows twikit's ClientTransaction math but feeds it a homepage we fetch
        correctly (browser headers) and parse with the current webpack format,
      - does its own HTTP + JSON parsing (robust to X's model changes).

    Verified end-to-end against the live site on 2026-05-29.

PUBLIC API (all async)
    c = XClient(auth_token, ct0); await c.start()
    await c.get_retweeters(tweet_id)            -> list[dict]   (id, screen_name, followers_count, ...)
    await c.create_list(name, desc, is_private) -> list_id:str
    await c.add_list_member(list_id, user_id)   -> None         (raises XError on failure)
    await c.get_user_by_screen_name(handle)     -> dict
    await c.get_list_members(list_id)           -> list[dict]   (for verification)
    await c.aclose()
"""
from __future__ import annotations

import asyncio
import re
import time
from urllib.parse import urlparse

import bs4
from curl_cffi.requests import AsyncSession

import twikit.client.gql as _g
import twikit.x_client_transaction.transaction as _tx

# curl_cffi impersonation target: gives us a real Chrome TLS/JA3 + HTTP2
# fingerprint (httpx's Python TLS is a standing flag behind Cloudflare).
IMPERSONATE = "chrome120"

# Public web-app bearer (twikit constant); the literal %3D is intentional.
BEARER = ("AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs"
          "%3D1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")
# Keep the UA consistent with the impersonated TLS (Chrome 120).
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
BROWSER_NAV = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none", "Upgrade-Insecure-Requests": "1",
}


class XError(Exception):
    """A failed X API call. `.status` is the HTTP status (or None)."""
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class RateLimited(XError):
    def __init__(self, reset_epoch=None):
        super().__init__("rate limited", status=429)
        self.reset_epoch = reset_epoch


# --------------------------------------------------------------------------- #
# request spec borrowed from twikit (kept fresh by `pip install -U twikit`)
# --------------------------------------------------------------------------- #
def _endpoint(name: str) -> str:
    return getattr(_g.Endpoint, name)


def _query_id(endpoint_url: str) -> str:
    # ".../graphql/<queryId>/OperationName" -> "<queryId>"
    return endpoint_url.split("/graphql/", 1)[1].split("/", 1)[0]


FEATURES = _g.FEATURES
LIST_FEATURES = _g.LIST_FEATURES
USER_FEATURES = getattr(_g, "USER_FEATURES", {})


# --------------------------------------------------------------------------- #
# JSON walking (robust to X moving fields between `legacy` and `core`)
# --------------------------------------------------------------------------- #
def _walk(obj):
    """Yield every dict in a nested JSON structure."""
    stack = [obj]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            yield cur
            stack.extend(cur.values())
        elif isinstance(cur, list):
            stack.extend(cur)


def _user_from_result(result: dict) -> dict | None:
    """Turn a GraphQL User `result` object into a flat dict, or None."""
    if result.get("__typename") not in (None, "User"):
        return None
    rest_id = result.get("rest_id")
    if not rest_id:
        return None
    legacy = result.get("legacy", {}) or {}
    core = result.get("core", {}) or {}
    screen_name = legacy.get("screen_name") or core.get("screen_name")
    name = legacy.get("name") or core.get("name")
    if not screen_name:
        return None
    return {
        "id": str(rest_id),
        "screen_name": screen_name,
        "name": name or "",
        "followers_count": legacy.get("followers_count",
                                      legacy.get("normal_followers_count", 0)) or 0,
        "following_count": legacy.get("friends_count", 0) or 0,
        "statuses_count": legacy.get("statuses_count", 0) or 0,
        "listed_count": legacy.get("listed_count", 0) or 0,
        "verified": bool(legacy.get("verified", False)),
        "is_blue_verified": bool(result.get("is_blue_verified", False)),
    }


def _extract_users(data: dict) -> list[dict]:
    """Collect unique users from any timeline-shaped GraphQL response."""
    out, seen = [], set()
    for d in _walk(data):
        res = d.get("user_results")
        result = res.get("result") if isinstance(res, dict) else None
        if isinstance(result, dict):
            u = _user_from_result(result)
            if u and u["id"] not in seen:
                seen.add(u["id"])
                out.append(u)
    return out


def _extract_bottom_cursor(data: dict) -> str | None:
    for d in _walk(data):
        if d.get("cursorType") == "Bottom" and d.get("value"):
            return d["value"]
        # some shapes: entryId 'cursor-bottom-...', content.value
        eid = d.get("entryId", "")
        if isinstance(eid, str) and eid.startswith("cursor-bottom"):
            content = d.get("content", {})
            if isinstance(content, dict) and content.get("value"):
                return content["value"]
    return None


def _errors(data) -> str | None:
    if isinstance(data, dict) and data.get("errors"):
        try:
            return "; ".join(e.get("message", "?") for e in data["errors"])[:200]
        except Exception:
            return str(data["errors"])[:200]
    return None


# --------------------------------------------------------------------------- #
# the client
# --------------------------------------------------------------------------- #
class XClient:
    def __init__(self, auth_token: str, ct0: str, language: str = "en",
                 proxy: str | None = None, label: str | None = None):
        self._auth_token = auth_token
        self._ct0 = ct0
        self._language = language
        self._proxy = proxy
        self.label = label or "main"
        # per-request kwargs: pin this client's egress to its proxy (if any)
        self._rkw = ({"proxies": {"http": proxy, "https": proxy}} if proxy else {})
        self._http: AsyncSession | None = None
        self._ct: _tx.ClientTransaction | None = None

    @property
    def _cookies(self) -> dict:
        return {"auth_token": self._auth_token, "ct0": self._ct0}

    async def start(self) -> None:
        # curl_cffi gives us a real Chrome TLS/JA3; proxy is applied per-request.
        self._http = AsyncSession(impersonate=IMPERSONATE, timeout=30.0)
        await self._build_transaction()

    async def aclose(self) -> None:
        if self._http:
            try:
                await self._http.close()
            except Exception:
                pass

    # ---- transaction id (twikit crypto + our correct homepage fetch) -------
    async def _web_get(self, url: str) -> str:
        """GET a web (non-API) URL through the proxy, retrying transient
        proxy/TLS CONNECT blips that residential proxies throw on first try."""
        last = None
        for attempt in range(4):
            try:
                r = await self._http.get(url, headers=BROWSER_NAV,
                                         allow_redirects=True, **self._rkw)
                return r.text
            except Exception as e:
                last = e
                await asyncio.sleep(1.5 * (attempt + 1))
        raise XError(f"proxy/connection error fetching {url}: {type(last).__name__}")

    async def _build_transaction(self) -> None:
        # Fetch the homepage + ondemand JS through THIS client's proxy so the
        # transaction id is computed from the same egress the API calls use.
        html = await self._web_get("https://x.com")
        soup = bs4.BeautifulSoup(html, "lxml")
        m_id = re.search(r'(\d+):"ondemand\.s"', html)
        if not m_id:
            raise XError("could not locate ondemand.s chunk id on homepage")
        cid = m_id.group(1)
        m_hash = re.search(rf'(?<!\d){re.escape(cid)}:"([0-9a-f]{{4,20}})"', html)
        if not m_hash:
            raise XError("could not locate ondemand.s content hash on homepage")
        js_url = ("https://abs.twimg.com/responsive-web/client-web/"
                  f"ondemand.s.{m_hash.group(1)}a.js")
        js = await self._web_get(js_url)

        indices = [int(m.group(2)) for m in _tx.INDICES_REGEX.finditer(js)]
        if len(indices) < 2:
            raise XError("could not extract KEY_BYTE indices from ondemand.s.js")

        ct = _tx.ClientTransaction()
        ct.home_page_response = soup
        ct.DEFAULT_ROW_INDEX = indices[0]
        ct.DEFAULT_KEY_BYTES_INDICES = indices[1:]
        ct.key = ct.get_key(soup)
        ct.key_bytes = ct.get_key_bytes(ct.key)
        ct.animation_key = ct.get_animation_key(ct.key_bytes, soup)
        self._ct = ct

    def _tid(self, method: str, url: str) -> str:
        path = urlparse(url).path
        return self._ct.generate_transaction_id(method=method, path=path)

    def _headers(self, method: str, url: str, json_body: bool) -> dict:
        h = {
            "Authorization": f"Bearer {BEARER}",
            "x-csrf-token": self._ct0,
            "x-twitter-auth-type": "OAuth2Session",
            "x-twitter-active-user": "yes",
            "x-twitter-client-language": self._language,
            "X-Client-Transaction-Id": self._tid(method, url),
            "User-Agent": UA,
            "Referer": "https://x.com/",
            "Origin": "https://x.com",
            "Accept": "*/*",
        }
        if json_body:
            h["content-type"] = "application/json"
        return h

    # ---- core request helpers ---------------------------------------------
    @staticmethod
    def _check(resp):
        if resp.status_code == 429:
            reset = resp.headers.get("x-rate-limit-reset")
            raise RateLimited(int(reset) if reset and reset.isdigit() else None)
        try:
            data = resp.json()
        except Exception:  # curl_cffi raises its own JSON error type, not ValueError
            data = None
        if resp.status_code >= 400:
            msg = _errors(data) or re.sub(r"[^\x20-\x7e]", "", resp.text)[:160]
            raise XError(f"HTTP {resp.status_code}: {msg}", status=resp.status_code)
        # GraphQL can return HTTP 200 with an `errors` array. Treat errors as
        # fatal ONLY when there is no usable `data` payload: X attaches cosmetic
        # partial errors (e.g. a strato DecodeException) to otherwise-successful
        # list mutations, and those must not abort an operation that worked.
        err = _errors(data)
        has_payload = isinstance(data, dict) and data.get("data")
        if err and not has_payload:
            raise XError(err, status=resp.status_code)
        return data

    async def _send(self, method: str, endpoint: str, *, params=None, json_body=None):
        """One HTTP call with transient-proxy-error retry.

        Residential proxies intermittently fail the CONNECT/TLS handshake on the
        first try (curl 35/56); the same request then succeeds. We retry ONLY
        these connection-level errors, never an actual HTTP response (so we don't
        re-send a mutation that already reached X)."""
        is_post = method == "POST"
        last = None
        for attempt in range(4):
            try:
                if is_post:
                    resp = await self._http.post(
                        endpoint, json=json_body,
                        headers=self._headers("POST", endpoint, True),
                        cookies=self._cookies, **self._rkw)
                else:
                    resp = await self._http.get(
                        endpoint, params=params,
                        headers=self._headers("GET", endpoint, False),
                        cookies=self._cookies, **self._rkw)
                return self._check(resp)
            except (XError, RateLimited):
                raise  # a real HTTP response — never retry blindly
            except Exception as e:  # connection/proxy/TLS layer
                last = e
                await asyncio.sleep(1.5 * (attempt + 1))
        raise XError(f"proxy/connection error after retries: {type(last).__name__}: "
                     f"{re.sub(chr(92)+'W', ' ', str(last))[:120]}")

    async def _gql_get(self, endpoint: str, variables: dict, features: dict) -> dict:
        import json
        params = {
            "variables": json.dumps(variables, separators=(",", ":")),
            "features": json.dumps(features, separators=(",", ":")),
        }
        return await self._send("GET", endpoint, params=params)

    async def _gql_post(self, endpoint: str, variables: dict, features: dict) -> dict:
        body = {
            "variables": variables,
            "features": features,
            "queryId": _query_id(endpoint),
        }
        return await self._send("POST", endpoint, json_body=body)

    # ---- public operations ------------------------------------------------
    async def get_retweeters(self, tweet_id: str, max_users: int = 1000,
                             page_delay: float = 1.0, on_page=None) -> list[dict]:
        """Return reposters of a tweet (each with follower_count). Paginates."""
        endpoint = _endpoint("RETWEETERS")
        users: dict[str, dict] = {}
        cursor = None
        empty_streak = 0  # consecutive pages that added nobody new
        while True:
            variables = {"tweetId": tweet_id, "count": 100,
                         "includePromotedContent": True}
            if cursor:
                variables["cursor"] = cursor
            data = await self._with_retry(self._gql_get, endpoint, variables, FEATURES)
            page = _extract_users(data)
            new = 0
            for u in page:
                if u["id"] not in users:
                    users[u["id"]] = u
                    new += 1
            if on_page:
                on_page(len(users), new)

            prev_cursor = cursor
            cursor = _extract_bottom_cursor(data)

            if len(users) >= max_users:
                break
            if not cursor or cursor == prev_cursor:
                break  # no further page (cursor absent or not advancing)
            # X serves reposters in pages that can be sparse near the tail; allow
            # a couple of empty pages before giving up rather than stopping at the
            # first one (that was the bug that capped us at a single page).
            empty_streak = empty_streak + 1 if new == 0 else 0
            if empty_streak >= 3:
                break
            await asyncio.sleep(page_delay)
        return list(users.values())

    async def create_list(self, name: str, description: str = "",
                          is_private: bool = False) -> str:
        endpoint = _endpoint("CREATE_LIST")
        variables = {"isPrivate": is_private, "name": name, "description": description}
        data = await self._with_retry(self._gql_post, endpoint, variables, LIST_FEATURES)
        # X returns the new list at data.data.list (its __typename may be absent).
        node = ((data or {}).get("data") or {}).get("list") or {}
        lid = node.get("id_str") or node.get("rest_id")
        if lid:
            return str(lid)
        # fallbacks: a typed List node, else any id_str present
        for d in _walk(data):
            if d.get("__typename") == "List" and (d.get("id_str") or d.get("rest_id")):
                return str(d.get("id_str") or d.get("rest_id"))
        for d in _walk(data):
            if d.get("id_str"):
                return str(d["id_str"])
        raise XError("created list but could not find its id in the response")

    async def add_list_member(self, list_id: str, user_id: str) -> None:
        endpoint = _endpoint("LIST_ADD_MEMBER")
        variables = {"listId": list_id, "userId": user_id}
        await self._with_retry(self._gql_post, endpoint, variables, LIST_FEATURES)

    async def get_list(self, list_id: str) -> dict:
        """Read a list's metadata (name, description, member_count) for verification."""
        endpoint = _endpoint("LIST_BY_REST_ID")
        variables = {"listId": list_id}
        data = await self._with_retry(self._gql_get, endpoint, variables, LIST_FEATURES)
        for d in _walk(data):
            if str(d.get("id_str")) == str(list_id) and "name" in d:
                return {"id": str(list_id), "name": d.get("name", ""),
                        "description": d.get("description", ""),
                        "member_count": d.get("member_count")}
        for d in _walk(data):
            if d.get("__typename") == "List" and d.get("id_str"):
                return {"id": str(d["id_str"]), "name": d.get("name", ""),
                        "description": d.get("description", ""),
                        "member_count": d.get("member_count")}
        raise XError(f"list {list_id} not found")

    async def get_user_by_screen_name(self, screen_name: str) -> dict:
        endpoint = _endpoint("USER_BY_SCREEN_NAME")
        variables = {"screen_name": screen_name, "withSafetyModeUserFields": True}
        data = await self._with_retry(self._gql_get, endpoint, variables,
                                      USER_FEATURES or FEATURES)
        for d in _walk(data):
            if d.get("__typename") == "User" and d.get("rest_id"):
                u = _user_from_result(d)
                if u:
                    return u
        raise XError(f"user @{screen_name} not found")

    async def get_list_members(self, list_id: str, max_users: int = 100) -> list[dict]:
        endpoint = _endpoint("LIST_MEMBERS")
        users: dict[str, dict] = {}
        cursor = None
        while True:
            variables = {"listId": list_id, "count": 100}
            if cursor:
                variables["cursor"] = cursor
            # twikit's _list_users uses FEATURES (not LIST_FEATURES) for this read
            data = await self._with_retry(self._gql_get, endpoint, variables, FEATURES)
            page = _extract_users(data)
            new = sum(1 for u in page if u["id"] not in users)
            for u in page:
                users[u["id"]] = u
            cursor = _extract_bottom_cursor(data)
            if new == 0 or not cursor or len(users) >= max_users:
                break
            await asyncio.sleep(0.8)
        return list(users.values())

    # ---- rate-limit-aware retry -------------------------------------------
    async def _with_retry(self, fn, *args):
        while True:
            try:
                return await fn(*args)
            except RateLimited as e:
                wait = 60
                if e.reset_epoch:
                    wait = max(5, e.reset_epoch - int(time.time()) + 3)
                print(f"    ! rate limited; waiting {wait}s", flush=True)
                await asyncio.sleep(wait)
