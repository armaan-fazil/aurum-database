"""market_feed.py - builds Aurum's shared market feed (runs every 6 hours in GitHub Actions).

One run downloads every tradable item's price statistics from warframe.market ONCE and writes:
  out/full.json.gz    last 90 days of daily stats + last 48 hours, every item (for new installs / old copies)
  out/delta.json.gz   last 4 days of daily stats + last 48 hours (what a copy that synced recently needs)
  out/manifest.json   when it was made, sizes, item count (clients read this first)
Every copy of Aurum then downloads these files from the repo's "market-feed" release instead of asking
warframe.market itself ~3,700 times. Standard library only. Usage: python tools/market_feed.py [--platform pc]
"""
import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

V1 = "https://api.warframe.market/v1"
V2 = "https://api.warframe.market/v2"
UA = "Aurum-market-feed/1.0 (+https://github.com/armaan-fazil/aurum-database)"
FORMAT = 1
DELTA_DAYS = 4


class Api:
    def __init__(self, platform, rps):
        self.platform, self.gap, self.last = platform, 1.0 / rps, 0.0
        self.requests = 0

    def get(self, url, tries=6):
        hdr = {"User-Agent": UA, "Accept": "application/json", "Accept-Encoding": "gzip",
               "Platform": self.platform, "Language": "en", "Crossplay": "true"}
        delay = 2.0
        for _ in range(tries):
            w = self.gap - (time.time() - self.last)
            if w > 0:
                time.sleep(w)
            self.last = time.time()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=30) as r:
                    raw = r.read()
                    if (r.headers.get("Content-Encoding") or "").lower() == "gzip":
                        raw = gzip.decompress(raw)
                self.requests += 1
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (429, 500, 502, 503, 504, 509, 520, 522, 524):
                    ra = e.headers.get("Retry-After") if e.headers else None
                    time.sleep(float(ra) if ra and ra.replace(".", "", 1).isdigit() else delay)
                    delay = min(delay * 2, 60)
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError):
                time.sleep(delay)
                delay = min(delay * 2, 60)
        raise RuntimeError(f"giving up on {url}")


def items(api):
    j = api.get(f"{V2}/items") or {}
    out = []
    for it in j.get("data", []):
        i18n = (it.get("i18n") or {}).get("en", {})
        if it.get("slug"):
            out.append([it["slug"], i18n.get("name") or it["slug"].replace("_", " ").title(), it.get("tags") or [],
                        it.get("ducats"), it.get("maxRank"), 1 if it.get("vaulted") else 0,
                        i18n.get("thumb") or i18n.get("icon"), i18n.get("icon"), it.get("gameRef")])
    return out


def variant_of(e):          # must match wfm.variant_of
    parts = []
    if e.get("mod_rank") is not None:
        parts.append(f"rank {int(e['mod_rank'])}")
    if e.get("subtype"):
        parts.append(str(e["subtype"]))
    return ", ".join(parts)


def n(x):
    try:
        if x is None:
            return None
        f = float(x)
        return int(f) if f == int(f) else f
    except (TypeError, ValueError):
        return None


def pack(stats, base_day, base_hour, since_day):
    """One item's stats -> [variants, daily rows, hourly rows] with small day/hour offsets."""
    closed = (stats or {}).get("statistics_closed") or {}
    vs, vi = [], {}

    def v(e):
        k = variant_of(e)
        if k not in vi:
            vi[k] = len(vs)
            vs.append(k)
        return vi[k]
    daily, hourly = [], []
    for e in closed.get("90days") or []:
        d = datetime.strptime(e["datetime"][:10], "%Y-%m-%d").date()
        if since_day and d < since_day:
            continue
        daily.append([v(e), (d - base_day).days, int(e.get("volume") or 0), n(e.get("min_price")),
                      n(e.get("max_price")), n(e.get("open_price")), n(e.get("closed_price")),
                      n(e.get("avg_price")), n(e.get("wa_price")), n(e.get("median"))])
    for e in closed.get("48hours") or []:
        h = datetime.strptime(e["datetime"][:13], "%Y-%m-%dT%H")
        hourly.append([v(e), int((h - base_hour).total_seconds() // 3600), int(e.get("volume") or 0),
                       n(e.get("min_price")), n(e.get("max_price")), n(e.get("avg_price")), n(e.get("median"))])
    return [vs, daily, hourly]


def build(api, out_dir, limit=None, log=print):
    now = datetime.now(timezone.utc)
    base_day = (now - timedelta(days=100)).date()
    base_hour = (now - timedelta(hours=72)).replace(minute=0, second=0, microsecond=0, tzinfo=None)
    since = (now - timedelta(days=DELTA_DAYS)).date()
    ver = ((api.get(f"{V2}/versions") or {}).get("data") or {}).get("collections", {}).get("items")
    its = items(api)
    if len(its) < 1000:
        raise SystemExit(f"only {len(its)} items came back; not publishing a broken feed")
    todo = its[:limit] if limit else its
    full, delta, fails = {}, {}, 0
    t0 = time.time()
    for i, it in enumerate(todo, 1):
        try:
            s = api.get(f"{V1}/items/{it[0]}/statistics")
            s = (s or {}).get("payload", s)
            if s:
                full[it[0]] = pack(s, base_day, base_hour, None)
                delta[it[0]] = pack(s, base_day, base_hour, since)
        except Exception as e:  # noqa
            fails += 1
            log(f"! {it[0]}: {e}")
        if i % 250 == 0:
            log(f"{i}/{len(todo)}  {time.time() - t0:.0f}s")
    if fails > len(todo) * 0.05:
        raise SystemExit(f"{fails} items failed; not publishing")
    gen = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    head = {"format": FORMAT, "platform": api.platform, "generated": gen, "items_version": ver,
            "base_day": base_day.isoformat(), "base_hour": base_hour.strftime("%Y-%m-%dT%H")}
    os.makedirs(out_dir, exist_ok=True)
    sizes = {}
    for name, stats, extra in (("full", full, {}), ("delta", delta, {"since": since.isoformat()})):
        doc = dict(head, kind=name, items=its, stats=stats, **extra)
        raw = json.dumps(doc, separators=(",", ":")).encode()
        with open(os.path.join(out_dir, f"{name}.json.gz"), "wb") as f:
            f.write(gzip.compress(raw, 9))
        sizes[name] = os.path.getsize(os.path.join(out_dir, f"{name}.json.gz"))
    man = dict(head, items=len(its), with_stats=len(full), failed=fails, requests=api.requests,
               delta_since=since.isoformat(), sizes=sizes)
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(man, f, indent=1)
    log(f"done: {len(full)} items, {fails} failed, {api.requests} requests, {time.time() - t0:.0f}s, sizes {sizes}")
    return man


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--platform", default="pc")
    ap.add_argument("--rps", type=float, default=2.0)
    ap.add_argument("--out", default="out")
    ap.add_argument("--limit", type=int)
    a = ap.parse_args()
    build(Api(a.platform, a.rps), a.out, a.limit)
    sys.exit(0)
