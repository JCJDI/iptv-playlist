#!/usr/bin/env python3
"""Weekly auto-refresh for playlist.m3u.

- Pulls upstream channel lists (iptv-org shards).
- For every channel in playlist.m3u: if upstream has a newer URL for the
  same tvg-id, or the current URL stops responding, swap in a working
  upstream URL for the same channel.
- Only accepts clean sources: no raw-IP hosts, no operator PLTV relays,
  no RTMP, no tokenised URLs. Channels with no clean replacement stay
  as-is and are listed in report.md (never auto-deleted: a channel that
  fails from GitHub's overseas runners may still play fine at home).
"""
import re, sys, urllib.request, concurrent.futures
from datetime import datetime, timezone
from urllib.parse import urlparse

UPSTREAMS = [
    "https://iptv-org.github.io/iptv/countries/cn.m3u",
    "https://iptv-org.github.io/iptv/countries/hk.m3u",
    "https://iptv-org.github.io/iptv/countries/mo.m3u",
    "https://iptv-org.github.io/iptv/countries/tw.m3u",
    "https://iptv-org.github.io/iptv/categories/news.m3u",
    "https://iptv-org.github.io/iptv/categories/documentary.m3u",
    "https://iptv-org.github.io/iptv/categories/sports.m3u",
    "https://iptv-org.github.io/iptv/categories/movies.m3u",
    "https://iptv-org.github.io/iptv/categories/kids.m3u",
    "https://iptv-org.github.io/iptv/categories/music.m3u",
]
UA = {"User-Agent": "Mozilla/5.0 (compatible; playlist-updater/1.0)"}
IP_RE = re.compile(r"^\d{1,3}(\.\d{1,3}){3}$")

def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")

def parse(text):
    entries, cur = [], None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#EXTINF"):
            cur = line
        elif line and not line.startswith("#") and cur:
            entries.append((cur, line)); cur = None
    return entries

def tvg_id(extinf):
    m = re.search(r'tvg-id="([^"]*)"', extinf)
    return m.group(1) if m else ""

def clean(url):
    if not url.startswith("http"):
        return False
    host = urlparse(url).hostname or ""
    if IP_RE.match(host):
        return False
    low = url.lower()
    if "pl.tv" in low or "pldt" in low or "token=" in low or "auth=" in low:
        return False
    return True

def alive(url):
    try:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=10) as r:
            if r.status >= 400:
                return False
            head = r.read(2048).decode("utf-8", "ignore")
            return "#EXTM3U" in head or ".ts" in head or "mp4" in head.lower() or len(head) > 0
    except Exception:
        return False

SHARED_CDN = ("akamaized.net", "cloudfront.net")
HK_HOSTS = ("hoy.tv", "rthktv31-live.akamaized.net", "rthktv32-live.akamaized.net")
SG_HOSTS = ("d2e1asnsl7br7b.cloudfront.net", "getaj.net")
DIRECT_GROUPS = ("03 ", "04 ")
DIRECT_HOSTS = ("tdm.com.mo", "wanfudaluye.com", "wcetv.com", "cctvplus.com")

def rule_for(host):
    if host.endswith(SHARED_CDN):
        return f"DOMAIN,{host}"
    parts = host.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in ("com.cn", "com.mo", "com.tw", "com.hk"):
        suffix = ".".join(parts[-3:])
    else:
        suffix = ".".join(parts[-2:])
    return f"DOMAIN-SUFFIX,{suffix}"

def gen_rules(entries):
    buckets = {"iptv-direct.list": set(), "iptv-hk.list": set(),
               "iptv-sg.list": set(), "iptv-us.list": set()}
    for extinf, url in entries:
        host = urlparse(url).hostname or ""
        if not host:
            continue
        m = re.search(r'group-title="([^"]*)"', extinf)
        group = m.group(1) if m else ""
        if host.endswith(HK_HOSTS):
            bucket = "iptv-hk.list"
        elif host.endswith(SG_HOSTS):
            bucket = "iptv-sg.list"
        elif group.startswith(DIRECT_GROUPS) or host.endswith(DIRECT_HOSTS):
            bucket = "iptv-direct.list"
        else:
            bucket = "iptv-us.list"
        buckets[bucket].add(rule_for(host))
    for fname, rules in buckets.items():
        with open(fname, "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(rules)) + "\n")

def main():
    upstream = {}
    for src in UPSTREAMS:
        try:
            for extinf, url in parse(fetch(src)):
                tid = tvg_id(extinf)
                if tid and clean(url):
                    upstream.setdefault(tid, [])
                    if url not in upstream[tid]:
                        upstream[tid].append(url)
        except Exception as e:
            print(f"upstream failed {src}: {e}", file=sys.stderr)

    with open("playlist.m3u", encoding="utf-8") as f:
        mine = parse(f.read())

    def check(item):
        extinf, url = item
        return extinf, url, alive(url)
    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as ex:
        checked = list(ex.map(check, mine))

    out, replaced, dead = [], [], []
    for extinf, url, ok in checked:
        tid = tvg_id(extinf)
        name = extinf.rsplit(",", 1)[-1]
        candidates = [u for u in upstream.get(tid, []) if u != url]
        new_url = url
        if not ok and candidates:
            for cand in candidates[:4]:
                if alive(cand):
                    new_url = cand
                    replaced.append(f"{name}: 旧源失效，已换新源")
                    break
        elif ok and candidates and url not in upstream.get(tid, []):
            # upstream moved this channel to a new address; follow it if it works
            for cand in candidates[:2]:
                if alive(cand):
                    new_url = cand
                    replaced.append(f"{name}: 上游地址已更新，自动跟随")
                    break
        if new_url == url and not ok:
            dead.append(name)
        out.append((extinf, new_url))

    with open("playlist.m3u", "w", encoding="utf-8") as f:
        f.write("#EXTM3U\n")
        for extinf, url in out:
            f.write(extinf + "\n" + url + "\n")

    gen_rules(out)

    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    with open("report.md", "w", encoding="utf-8") as f:
        f.write(f"# 台单自动检测报告\n\n上次检测：{now}，共 {len(out)} 个台。\n\n")
        f.write("## 已自动换源\n\n" + ("\n".join(f"- {r}" for r in replaced) or "- 无") + "\n\n")
        f.write("## 检测时连不上（未删除，家里可能仍可看）\n\n"
                + ("\n".join(f"- {d}" for d in dead) or "- 无") + "\n")
    print(f"total={len(out)} replaced={len(replaced)} dead={len(dead)}")

if __name__ == "__main__":
    main()
