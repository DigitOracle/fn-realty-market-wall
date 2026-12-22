"""Photos for the top story: one landscape picture per Dubai area, saved with the page.

The hosted page cannot load pictures from other sites, so photos are fetched here, ahead of time,
into public/img/areas/<slug>.jpg with a credit line in public/img/areas/credits.json.

Source: Google Places API (New), Text Search then Place Photo, using the Maps Platform key in
GOOGLE_MAPS_API_KEY (process environment, or the Windows user variable of that name).
Areas: the most active areas of the last 90 days of DLD sales, by the popular names the wall shows.
Run monthly, or when a new area reaches the top story:

    python -I pipeline/area_photos.py            # fetch missing photos for the top 60 areas
    python -I pipeline/area_photos.py --refresh  # fetch them all again
    python -I pipeline/area_photos.py --only "Al Wasl" "Palm Jebel Ali"   # fetch just these, by the names the wall shows
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import ROOT, iso, load_json, now_dubai, save_json  # noqa: E402

IMG = ROOT / "public" / "img" / "areas"
CREDITS = IMG / "credits.json"
SEARCH = "https://places.googleapis.com/v1/places:searchText"
FIELDS = "places.id,places.displayName,places.types,places.photos.name,places.photos.widthPx,places.photos.heightPx,places.photos.authorAttributions"
# Places that make a better picture of an area than the area itself (landmark skylines).
QUERY_HINTS = {
    "Downtown Dubai": "Downtown Dubai Burj Khalifa", "Dubai Marina": "Dubai Marina skyline",
    "Palm Jumeirah": "Palm Jumeirah", "Business Bay": "Business Bay Dubai canal",
    "Creek Harbour": "Dubai Creek Harbour", "JLT": "Jumeirah Lakes Towers",
    "JVC": "Jumeirah Village Circle", "JVT": "Jumeirah Village Triangle",
    "Emirates Living": "Emirates Hills", "Al Wasl": "City Walk Dubai", "Barsha Heights": "Barsha Heights Tecom",
    "Dubai Hills": "Dubai Hills Estate", "MBR City": "Mohammed Bin Rashid City Dubai",
}


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def api_key() -> str:
    key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    if not key and sys.platform == "win32":  # set as a user variable after this process started
        try:
            key = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  "[Environment]::GetEnvironmentVariable('GOOGLE_MAPS_API_KEY','User')"],
                                 capture_output=True, text=True, timeout=20).stdout.strip()
        except Exception:
            key = ""
    if not key:
        sys.exit("GOOGLE_MAPS_API_KEY is not set")
    return key


def top_areas(limit: int) -> list[str]:
    import dld
    con = dld.connect()
    rows = con.execute("""
        SELECT AREA_EN, count(*) FROM main.lk_dld_transactions
        WHERE recorded_to IS NULL AND NOT coalesce(vanished, false) AND GROUP_EN = 'Sales'
          AND TRY_CAST(INSTANCE_DATE AS TIMESTAMP) >= current_date - 90
        GROUP BY 1 ORDER BY 2 DESC LIMIT ?""", [limit * 2]).fetchall()
    names: list[str] = []
    for raw, _ in rows:
        n = dld.area_name(raw)
        if n not in names:
            names.append(n)
    return names[:limit]


def best_photo(key: str, area: str) -> dict | None:
    body = json.dumps({"textQuery": f"{QUERY_HINTS.get(area, area)}, Dubai", "maxResultCount": 5,
                       "locationBias": {"circle": {"center": {"latitude": 25.15, "longitude": 55.25}, "radius": 50000}}})
    req = urllib.request.Request(SEARCH, data=body.encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Goog-Api-Key": key,
                                          "X-Goog-FieldMask": FIELDS})
    with urllib.request.urlopen(req, timeout=20) as r:
        places = json.load(r).get("places", [])
    # Prefer the area itself (neighbourhood, locality) over a shop or restaurant in it,
    # then the widest landscape photo among its first few.
    area_types = {"neighborhood", "sublocality", "sublocality_level_1", "locality", "political",
                  "tourist_attraction", "point_of_interest", "premise"}
    ranked = sorted(places, key=lambda p: -len(area_types & set(p.get("types", []))))
    for p in ranked:
        photos = [ph for ph in p.get("photos", [])[:8]
                  if ph.get("widthPx", 0) >= 1000 and ph.get("widthPx", 0) >= 1.3 * ph.get("heightPx", 1)]
        if photos:
            ph = max(photos, key=lambda x: x["widthPx"])
            authors = [a.get("displayName") for a in ph.get("authorAttributions", []) if a.get("displayName")]
            return {"photo": ph["name"], "place": p["displayName"]["text"], "credit": ", ".join(authors) or "Google Maps"}
    return None


def download(key: str, photo_name: str, dest: Path) -> None:
    url = f"https://places.googleapis.com/v1/{photo_name}/media?" + urllib.parse.urlencode({"maxWidthPx": 1280, "key": key})
    with urllib.request.urlopen(urllib.request.Request(url), timeout=30) as r:
        data = r.read()
    if data[:2] != b"\xff\xd8":
        raise ValueError("not a JPEG")
    dest.write_bytes(data)


def run(limit: int = 60, refresh: bool = False, only: list[str] | None = None) -> dict:
    key = api_key()
    IMG.mkdir(parents=True, exist_ok=True)
    credits = load_json(CREDITS, {})
    areas = only or [a for a in top_areas(limit) if refresh or not (IMG / f"{slug(a)}.jpg").exists()]

    def one(area: str):
        try:
            best = best_photo(key, area)
            if not best:
                return area, None, "no landscape photo"
            download(key, best["photo"], IMG / f"{slug(area)}.jpg")
            return area, {"file": f"img/areas/{slug(area)}.jpg", "place": best["place"],
                          "credit": f"Photo: {best['credit']} via Google Maps", "fetched": iso(now_dubai())}, None
        except urllib.error.HTTPError as e:
            return area, None, f"HTTP {e.code}"
        except Exception as e:
            return area, None, f"{type(e).__name__}: {e}"

    with cf.ThreadPoolExecutor(max_workers=6) as pool:
        for area, info, err in pool.map(one, areas):
            if info:
                credits[area] = info
            print(f"  {'ok  ' if info else 'FAIL'} {area:<32} {info['place'] if info else err}", flush=True)
    save_json(CREDITS, credits)
    return credits


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--only", nargs="+", metavar="AREA")
    a = ap.parse_args()
    c = run(a.limit, a.refresh, a.only)
    print(f"{len(c)} area photos in {IMG.relative_to(ROOT)}")
