"""Build the wall's data: public/data/wall.json, also embedded in public/index.html.

All four collectors run at the same time:
  property    MotherDuck `najma` (DLD sales, Ejari leases, launch radar)   -> cards, story, deal, developers, tape
  news        RSS and news searches                                       -> LATEST
  developers  developer sites, YouTube channel feeds, news searches       -> LATEST
  markets     Yahoo Finance chart endpoint, currency API on GitHub        -> MARKETS
  lifestyle   Dubai life: Time Out, Visit Dubai and others (YouTube, RSS)  -> LATEST and TOP STORY
Then the TOP STORY schedule (pipeline/stories.py): DLD stories and news linked to our figures, one an hour.

A collector that fails keeps the wall running: its part comes from the previous snapshot.

    python -I pipeline/build_snapshot.py            # all tiers
    python -I pipeline/build_snapshot.py --tier 3   # what the Tier 3 package shows
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import OUT, ROOT, STATE, iso, load_json, now_dubai, save_json  # noqa: E402

PAGE = ROOT / "public" / "index.html"
SNAPSHOT = OUT / "wall.json"          # what the page reads
RAW = STATE / "last_good.json"       # each collector's last good output, never deployed
EMBED = re.compile(r'(<script id="snapshot" type="application/json">)(.*?)(</script>)', re.S)


def _property():
    import dld
    con = dld.connect()
    data = dld.build(con)
    try:
        data["projects"] = dld.new_projects(con)
    except Exception as e:  # launch radar is optional
        data["projects"], data["projects_error"] = [], f"{type(e).__name__}: {e}"
    # top-story material: figures the news stories link to, and the DLD stories themselves
    import stories
    try:
        data["week_stats"] = stories.week_stats(con, data["week"])
    except Exception as e:
        data["week_stats"], data["week_stats_error"] = None, f"{type(e).__name__}: {e}"
    try:
        import dld_stories
        data["story_candidates"] = dld_stories.candidates(con)
    except Exception as e:
        data["story_candidates"], data["story_candidates_error"] = [], f"{type(e).__name__}: {e}"
    return data


def _news():
    import news
    return news.collect()


def _developers():
    import developers
    return developers.collect()


def _markets():
    import markets
    return markets.collect()


def _lifestyle():
    import lifestyle
    return lifestyle.collect()


JOBS = {"property": _property, "news": _news, "developers": _developers, "markets": _markets, "lifestyle": _lifestyle}


def run_all() -> dict:
    out = {}
    with cf.ThreadPoolExecutor(max_workers=len(JOBS)) as pool:
        started = {name: time.time() for name in JOBS}
        futures = {pool.submit(fn): name for name, fn in JOBS.items()}
        for fut in cf.as_completed(futures):
            name = futures[fut]
            try:
                data = fut.result()
                if "items" in data and not data["items"]:   # every source failed: keep the last good items and their time
                    raise RuntimeError("no items from any source")
                out[name] = {"ok": True, "data": data, "error": None}
            except Exception as e:
                out[name] = {"ok": False, "data": None, "error": f"{type(e).__name__}: {e}"}
            out[name]["seconds"] = round(time.time() - started[name], 1)
            print(f"  {name:<11} {'ok ' if out[name]['ok'] else 'FAIL'} {out[name]['seconds']:>5}s"
                  + ("" if out[name]["ok"] else f"  {out[name]['error']}"), flush=True)
    return out


def youtube_scan(res: dict) -> dict:
    """How many YouTube channels answered this time, so a refresh with half of them missing does not pass as a normal one."""
    rows = {}                                  # by collector and name: the two lists hold different channels
    for x in ((res["developers"]["data"] or {}).get("sources") or []):
        if x.get("youtube_ok") is not None:
            rows["developers", x["name"]] = (x["youtube_ok"], x.get("youtube_backup"))
    for x in ((res["lifestyle"]["data"] or {}).get("sources") or []):
        if x.get("kind") == "youtube":
            rows["lifestyle", x["name"]] = (x["ok"], x.get("backup"))
    return {"channels": len(rows), "answered": sum(1 for ok, _ in rows.values() if ok), "by_backup": sum(1 for ok, b in rows.values() if ok and b),
            "missing": sorted(name for (_, name), (ok, _) in rows.items() if not ok)}


def interleave(*lists):
    out, longest = [], max((len(x) for x in lists), default=0)
    for i in range(longest):
        for x in lists:
            if i < len(x):
                out.append(x[i])
    return out


def refresh_times(res: dict, prev: dict, last: dict, now) -> dict:
    """When each collector last succeeded, for the "Refreshed 14:05" stamps. A collector that failed keeps its old time, so the
    page can say which section is out of date. `last` is the previous wall.json, for the first run after stamps were added."""
    known, status = prev.get("_updated") or {}, last.get("status") or {}
    out = {}
    for name, r in res.items():
        seen = known.get(name) or (last.get("generated_at") if (status.get(name) or {}).get("ok") else None)
        out[name] = iso(now) if r["ok"] else seen
    return out


def latest_band(news: list, devs: list, projects: list, tier: int, life: list | None = None) -> list:
    """Headlines for LATEST: news, developer news, DLD project registrations and Dubai life, mixed
    so that about one item in four is a reason to love living in Dubai."""
    topic_tier = {"property": 1, "projects": 1, "travel": 2, "economy": 3, "region": 3, "shipping": 3,
                  "oil": 3, "rates": 4, "global": 4}
    keep = [n for n in news if topic_tier.get(n.get("topic"), 3) <= tier]
    company = [{**d, "kind": d.get("kind", "developer")} for d in devs]
    seen, out = set(), []
    # Dubai life: the best stories, with room for a few videos (they score lower on tone but show the city)
    life = life or []
    videos = [x for x in life if x.get("via") == "youtube"][:4]
    life = interleave([x for x in life if x.get("via") != "youtube"][:15 - len(videos)], videos)
    life = [{**x, "kind": "life"} for x in life] if tier >= 2 else []
    for item in interleave(keep[0::2], life[0::2], keep[1::2], company, life[1::2], projects):
        key = re.sub(r"[^a-z0-9]+", " ", (item.get("text") or "").lower()).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append({"tag": (item.get("tag") or item.get("source") or "").upper()[:22], "text": item["text"],
                    "kind": item.get("kind") or item.get("topic") or "news", "date": item.get("date"),
                    "via": item.get("via"), "theme": item.get("theme"), "dev": item.get("dev"),
                    "url": item.get("url") if str(item.get("url", "")).startswith("https://") else None})
    return out[:60]


def markets_band(tape: list, markets: list, tier: int) -> list:
    """MARKETS: headline property totals first, then property segments mixed with prices.

    Prices marked "repeat" in config/markets.json come round again halfway through the rest, as one loop takes minutes."""
    prices = [m for m in markets if m.get("tier", 4) <= tier]
    again, others = [m for m in prices if m.get("repeat")], [m for m in prices if not m.get("repeat")]
    if again and others:
        half = len(others) // 2
        prices = again + others[:half] + again + others[half:]
    totals = [t for t in tape if "·" not in t["label"] or t["label"].startswith(("NEW LEASES", "RENEWALS"))]
    segments = [t for t in tape if t not in totals]
    mixed = []
    for i, price in enumerate(prices):         # the segments are shared out evenly between the prices
        mixed += segments[i * len(segments) // len(prices):(i + 1) * len(segments) // len(prices)] + [price]
    return totals + (mixed or segments)


def with_photo(story: dict | None) -> dict | None:
    """Attach the area's photo (from pipeline/area_photos.py) to the top story, if one is on file."""
    if not story:
        return story
    credits = load_json(ROOT / "public" / "img" / "areas" / "credits.json", {})
    info = credits.get(story.get("area") or "")
    if info and (ROOT / "public" / info["file"]).exists():
        return {**story, "photo": {"file": info["file"], "credit": info["credit"]}}
    return story


def with_area_photos(leaders: dict | None) -> dict | None:
    """Attach the photo on file to each of the top areas; the page draws a map pin for an area without one."""
    if not leaders:
        return leaders
    import media
    return {**leaders, "areas": [{**a, "photo": media.area_photo(a["name"])} for a in leaders["areas"]]}


def build(tier: int = 4) -> dict:
    t0 = time.time()
    prev, last = load_json(RAW, {}), load_json(SNAPSHOT, {})
    print("collecting, in parallel:", ", ".join(JOBS), flush=True)
    res = run_all()

    def part(name):
        return res[name]["data"] if res[name]["ok"] else prev.get(name)

    prop = part("property") or {}
    news = (part("news") or {}).get("items", [])
    devs = (part("developers") or {}).get("items", [])
    mkts = (part("markets") or {}).get("items", [])
    life = (part("lifestyle") or {}).get("items", [])

    import stories
    now = now_dubai()
    updated = refresh_times(res, prev, last, now)
    try:
        news_c = stories.news_candidates(news, devs, mkts, prop.get("week_stats"), prop.get("week"), now)
        news_c += stories.life_candidates(life, prop.get("week_stats"), prop.get("week"), now)
        top = stories.build_top(prop.get("story_candidates") or [], news_c, now, prop.get("as_of"))
        top_error = None
    except Exception as e:           # the page falls back to the single DLD story
        top, top_error = None, f"{type(e).__name__}: {e}"
        print("  top stories FAILED:", top_error, flush=True)
    try:
        reach = stories.build_reach()
    except Exception as e:           # keep the last good ones
        reach = last.get("reach") or []
        print("  extra stories FAILED:", f"{type(e).__name__}: {e}", flush=True)

    snap = {
        "generated_at": iso(now),
        "tier": tier,
        "as_of": prop.get("as_of"),
        "weekday": prop.get("weekday"),
        "latest_loaded": prop.get("latest_loaded"),
        "cards": prop.get("cards"),
        "history": prop.get("history"),         # sales by day and month; the page adds newer days from deals.json
        "story": with_photo(prop.get("story")),
        "top": top,
        "reach": reach,
        "top_areas": prop.get("top_areas"),
        "deal": prop.get("deal"),
        "developers": prop.get("developers"),   # one day; the page shows "leaders", a wall opened before 22 Dec still reads this
        "leaders": with_area_photos(prop.get("leaders")),
        "week": prop.get("week"),
        "latest": latest_band(news, devs, prop.get("projects") or [], tier, life),
        "markets": markets_band(prop.get("tape") or [], mkts, tier),
        "status": {name: {"ok": r["ok"], "seconds": r["seconds"], "error": r["error"],
                          "from_previous": not r["ok"] and bool(prev.get(name)), "updated_at": updated[name]}
                   for name, r in res.items()},
        "youtube_scan": youtube_scan(res),
        "build_seconds": round(time.time() - t0, 1),
    }
    y = snap["youtube_scan"]
    print(f"  YouTube: {y['answered']} of {y['channels']} channels answered, {y['by_backup']} of them through the backup", flush=True)
    if y["missing"]:                 # shown as a yellow note on the refresh's page on GitHub
        print("::warning title=YouTube::No answer from " + ", ".join(y["missing"]), flush=True)
    updated["top"] = refresh_times({"top": {"ok": bool(top)}}, prev, last, now)["top"]
    snap["status"]["top"] = {"ok": bool(top), "error": top_error or prop.get("story_candidates_error"),
                             "stories": (top or {}).get("pool", 0), "updated_at": updated["top"]}
    try:                             # developer logos, from public/img/logos (fetched on this PC by pipeline/logos.py)
        import logos
        logos.attach(snap)
    except Exception as e:           # no logos: the page shows initials
        print("  logos FAILED:", f"{type(e).__name__}: {e}", flush=True)
    try:                             # Sharjah keeps only two days of sales, so every one seen goes into pipeline/state
        import sharjah
        print(f"  Sharjah: {sharjah.keep()} new sales kept", flush=True)
    except Exception as e:
        print("  Sharjah log FAILED:", f"{type(e).__name__}: {e}", flush=True)
    # Keep each collector's last good output so a failed run can fall back to it.
    save_json(RAW, {**prev, **{name: r["data"] for name, r in res.items() if r["ok"]}, "_updated": updated})
    save_json(SNAPSHOT, snap)
    embed(snap)
    return snap


def embed(snap: dict) -> None:
    """Put the snapshot inside index.html, so the page works with no network at all."""
    if not PAGE.exists():
        return
    html = PAGE.read_text(encoding="utf-8")
    payload = json.dumps(snap, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    new, n = EMBED.subn(lambda m: m.group(1) + payload + m.group(3), html, count=1)
    if n:
        PAGE.write_text(new, encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--tier", type=int, default=4, choices=[1, 2, 3, 4])
    args = ap.parse_args()
    s = build(args.tier)
    print(f"done in {s['build_seconds']}s: DLD day {s['as_of']}, {len(s['latest'])} headlines, "
          f"{len(s['markets'])} market lines, {(s['top'] or {}).get('pool', 0)} top stories "
          f"({(s['top'] or {}).get('today', 0)} slots today) -> {SNAPSHOT.relative_to(ROOT)}")
