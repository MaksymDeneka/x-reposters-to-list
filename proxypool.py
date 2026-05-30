"""Proxy pool for the multi-account build.

Proxy file format (one per line, git-ignored):  host:port:user:pass
Exposes parse_proxies() -> ["http://user:pass@host:port", ...] and a CLI that
probes each endpoint for its egress IP + geo (read-only, via curl_cffi Chrome TLS).
"""
import sys


def parse_line(line: str) -> str | None:
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    parts = line.split(":", 3)          # host:port:user:pass (pass may contain ':')
    if len(parts) != 4:
        return None
    host, port, user, pwd = parts
    return f"http://{user}:{pwd}@{host}:{port}"


def parse_proxies(path: str = "proxies.txt") -> list[str]:
    with open(path, encoding="utf-8") as f:
        out = [parse_line(ln) for ln in f]
    return [p for p in out if p]


def short(proxy_url: str) -> str:
    """A safe label (host:port only, no creds) for logging."""
    tail = proxy_url.split("@", 1)[-1]
    return tail


async def _probe():
    import asyncio
    from curl_cffi.requests import AsyncSession

    proxies = parse_proxies(sys.argv[1] if len(sys.argv) > 1 else "proxies.txt")
    lines = [f"COUNT={len(proxies)}"]

    async def egress(s, px):
        try:
            r = await s.get("https://ipinfo.io/json",
                            proxies={"http": px, "https": px}, timeout=30)
            j = r.json()
            return j.get("ip", "?"), j.get("country", "?"), j.get("region", "?")
        except Exception as e:
            return "ERR:" + type(e).__name__, "-", "-"

    async with AsyncSession(impersonate="chrome120") as s:
        seen = {}
        for i, px in enumerate(proxies):
            ip, cc, region = await egress(s, px)
            import re
            region = re.sub(r"[^\x20-\x7e]", "", region)
            dup = " DUP" if ip in seen and not ip.startswith("ERR") else ""
            seen[ip] = seen.get(ip, 0) + 1
            lines.append(f"{i+1:>2} {short(px):<34} ip={ip:<16} {cc}/{region}{dup}")
        uniq = len([k for k in seen if not k.startswith("ERR")])
        errs = len([k for k in seen if k.startswith("ERR")])
        lines.append(f"DISTINCT_OK_IPS={uniq} ERRORS={errs}")

    open("proxy_pool_report.txt", "w", encoding="ascii", errors="replace").write(
        "\n".join(lines) + "\n")
    print("done")


if __name__ == "__main__":
    import asyncio
    asyncio.run(_probe())
