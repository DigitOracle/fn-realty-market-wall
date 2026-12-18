"""Pictures for the TOP STORY panel: topic photos, area photos and launch-video thumbnails.

The hosted page cannot load pictures from other sites, so every picture is saved under public/img/
ahead of time, and the dicts returned here carry file paths relative to public/ (the page loads
them relatively):

    topic_photo("port")          -> {"file": "img/topics/port.jpg", "credit": "Photo: ... via Google Maps"}
    area_photo("JVC")            -> {"file": "img/areas/jvc.jpg", "credit": ...}
    youtube_thumb(url, "Sobha")  -> {"file": "img/launches/<id>.jpg", "credit": "Image: Sobha on YouTube"}

topic_photo() and area_photo() never touch the network. youtube_thumb() downloads a thumbnail once
and then reuses the saved file; it returns None on any failure and never raises.

Topic photos were picked by eye from Google Places photos; the picks live in
config/topic_photos.json (query, place, photo index and author). To fetch them again without
re-curating (Google Places API, key in GOOGLE_MAPS_API_KEY, via area_photos.api_key()):

    python -I pipeline/media.py                 # refresh every topic photo
    python -I pipeline/media.py port oil        # refresh some topics
    python -I pipeline/media.py --missing       # fetch only topics with no saved file
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import CONFIG, ROOT, UA, iso, load_json, now_dubai  # noqa: E402

_PUBLIC = ROOT / "public"
_TOPIC_DIR = _PUBLIC / "img" / "topics"
_AREA_DIR = _PUBLIC / "img" / "areas"
_LAUNCH_DIR = _PUBLIC / "img" / "launches"
_TOPIC_CONFIG = CONFIG / "topic_photos.json"

__all__ = ["TOPICS", "topic_photo", "youtube_thumb", "area_photo"]

TOPICS = ["skyline", "airport-dxb", "airport-dwc", "port", "oil", "markets", "rates", "metro",
          "construction", "creek", "tourism", "road", "trade", "abudhabi"]
_FALLBACK = "skyline"

_YT_ID = re.compile(r"(?:youtube(?:-nocookie)?\.com/(?:watch\?(?:[^#]*&)?v=|shorts/|embed/|live/|v/)|youtu\.be/)"
                    r"([A-Za-z0-9_-]{11})(?![A-Za-z0-9_-])")
_lock = threading.Lock()


# ---------------------------------------------------------------- lookups (no network)

def _entry(credits: dict, key: str) -> dict | None:
    e = credits.get(key)
    if not isinstance(e, dict) or not e.get("file"):
        return None
    if not (_PUBLIC / e["file"]).is_file():
        return None
    return {"file": e["file"], "credit": e.get("credit") or ""}


def topic_photo(topic: str) -> dict | None:
    """{"file", "credit"} for a topic key; the skyline photo if that topic has none; else None."""
    credits = load_json(_TOPIC_DIR / "credits.json", {})
    if not isinstance(credits, dict):
        return None
    return _entry(credits, topic or "") or _entry(credits, _FALLBACK)


def area_photo(area: str) -> dict | None:
    """{"file", "credit"} for an area name as the wall shows it (for example "JVC"), else None."""
    credits = load_json(_AREA_DIR / "credits.json", {})
    if not isinstance(credits, dict) or not area:
        return None
    hit = _entry(credits, area)
    if hit:
        return hit
    low = area.strip().lower()
    for k in credits:
        if k.lower() == low:
            return _entry(credits, k)
    return None


# ---------------------------------------------------------------- YouTube thumbnails

def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    """(width, height) from a JPEG's SOF marker, standard library only."""
    if data[:2] != b"\xff\xd8":
        return None
    i, n = 2, len(data)
    while i + 9 < n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        seg = int.from_bytes(data[i + 2:i + 4], "big")
        if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
            h = int.from_bytes(data[i + 5:i + 7], "big")
            w = int.from_bytes(data[i + 7:i + 9], "big")
            return w, h
        i += 2 + seg
    return None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _save_credits(path: Path, key: str, value: dict) -> None:
    with _lock:
        credits = load_json(path, {})
        if not isinstance(credits, dict):
            credits = {}
        credits[key] = value
        _write_atomic(path, json.dumps(credits, ensure_ascii=False, indent=1).encode("utf-8"))


def _youtube_id(url: str) -> str | None:
    m = _YT_ID.search(url or "")
    return m.group(1) if m else None


def _get(url: str) -> bytes | None:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = r.read(5_000_000)
    except Exception:
        return None
    size = _jpeg_size(data)
    # Missing thumbnails come back as YouTube's grey 120x90 placeholder.
    if not size or size[0] <= 120 or size[1] <= 90:
        return None
    return data


def youtube_thumb(url: str, developer: str) -> dict | None:
    """{"file", "credit"} for a YouTube video's thumbnail, saved in public/img/launches/. Never raises."""
    try:
        vid = _youtube_id(url)
        if not vid:
            return None
        dest = _LAUNCH_DIR / f"{vid}.jpg"
        rel = f"img/launches/{vid}.jpg"
        cpath = _LAUNCH_DIR / "credits.json"
        dev = (developer or "").strip()
        credit = f"Image: {dev} on YouTube" if dev else "Image: YouTube"
        if dest.is_file() and dest.stat().st_size > 0:
            known = load_json(cpath, {}).get(vid) or {}
            if not known.get("credit"):
                _save_credits(cpath, vid, {"file": rel, "credit": credit, "fetched": iso(now_dubai())})
            return {"file": rel, "credit": known.get("credit") or credit}
        for name in ("maxresdefault.jpg", "hqdefault.jpg"):
            data = _get(f"https://i.ytimg.com/vi/{vid}/{name}")
            if data:
                _write_atomic(dest, data)
                _save_credits(cpath, vid, {"file": rel, "credit": credit, "fetched": iso(now_dubai())})
                return {"file": rel, "credit": credit}
        return None
    except Exception:
        return None


# ---------------------------------------------------------------- refresh topic photos (Places API)

def _landscape(ph: dict) -> bool:
    w, h = ph.get("widthPx", 0), ph.get("heightPx", 0) or 1
    return w >= 1000 and w >= 1.3 * h


def _authors(ph: dict) -> str:
    return ", ".join(a.get("displayName", "") for a in ph.get("authorAttributions", []) if a.get("displayName"))


def _search(ap, key: str, query: str, lat: float, lng: float) -> list[dict]:
    body = json.dumps({"textQuery": query, "maxResultCount": 5,
                       "locationBias": {"circle": {"center": {"latitude": lat, "longitude": lng}, "radius": 50000}}})
    req = urllib.request.Request(ap.SEARCH, data=body.encode(), method="POST",
                                 headers={"Content-Type": "application/json", "X-Goog-Api-Key": key,
                                          "X-Goog-FieldMask": ap.FIELDS})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r).get("places", [])


def _pick(places: list[dict], cfg: dict) -> tuple[dict | None, dict | None, str]:
    """The curated place and photo: same place (id, then name) and same author. No new choices."""
    place = next((p for p in places if p.get("id") == cfg.get("place_id")), None) or \
        next((p for p in places if p.get("displayName", {}).get("text") == cfg.get("place")), None)
    if not place:
        return None, None, "place not in search results"
    photos = place.get("photos", [])
    want, idx = cfg.get("author") or "", cfg.get("photo_index") or 0
    by_author = [(i, ph) for i, ph in enumerate(photos) if _authors(ph) == want and _landscape(ph)]
    size = cfg.get("size")
    if size:
        exact = [(i, ph) for i, ph in by_author if [ph.get("widthPx"), ph.get("heightPx")] == list(size)]
        by_author = exact or by_author
    if by_author:
        i, ph = min(by_author, key=lambda t: abs(t[0] - idx))
        return place, ph, ""
    return place, None, f"photo by {want or '?'} no longer listed"


def _refresh(topics: list[str] | None = None, missing_only: bool = False) -> dict:
    import area_photos as ap  # Places key and request shapes live there

    config = load_json(_TOPIC_CONFIG, {})
    cpath = _TOPIC_DIR / "credits.json"
    names = [t for t in (topics or list(config)) if t]
    key = ap.api_key()
    _TOPIC_DIR.mkdir(parents=True, exist_ok=True)

    def scrub(msg: str) -> str:
        return msg.replace(key, "<key>") if key else msg

    for t in names:
        cfg = config.get(t)
        dest = _TOPIC_DIR / f"{t}.jpg"
        if not cfg:
            print(f"  skip {t:<12} not in {_TOPIC_CONFIG.name}", flush=True)
            continue
        if cfg.get("photo_index") is None or not cfg.get("query"):
            print(f"  skip {t:<12} no curated photo (falls back to {_FALLBACK})", flush=True)
            continue
        if missing_only and dest.is_file():
            print(f"  have {t:<12} {cfg.get('place')}", flush=True)
            continue
        try:
            lat, lng = cfg.get("location") or (25.15, 55.25)
            place, ph, why = _pick(_search(ap, key, cfg["query"], lat, lng), cfg)
            if not ph:
                state = "kept current file" if dest.is_file() else "no file"
                print(f"  KEEP {t:<12} {why}; {state}", flush=True)
                continue
            tmp = dest.with_name(f".{dest.name}.tmp")
            ap.download(key, ph["name"], tmp)
            os.replace(tmp, dest)
            place_name = place["displayName"]["text"]
            _save_credits(cpath, t, {"file": f"img/topics/{t}.jpg", "place": place_name,
                                     "credit": f"Photo: {_authors(ph) or 'Google Maps'} via Google Maps",
                                     "fetched": iso(now_dubai())})
            print(f"  ok   {t:<12} {place_name} · {_authors(ph)}", flush=True)
        except urllib.error.HTTPError as e:
            print(f"  FAIL {t:<12} HTTP {e.code}", flush=True)
        except Exception as e:
            print(f"  FAIL {t:<12} {scrub(type(e).__name__ + ': ' + str(e))[:160]}", flush=True)
    return load_json(cpath, {})


if __name__ == "__main__":
    import argparse

    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Refresh the TOP STORY topic photos from config/topic_photos.json")
    parser.add_argument("topics", nargs="*", help=f"topic keys (default: all). Known: {', '.join(TOPICS)}")
    parser.add_argument("--missing", action="store_true", help="only fetch topics with no saved file")
    args = parser.parse_args()
    unknown = [t for t in args.topics if t not in TOPICS]
    if unknown:
        parser.error(f"unknown topic(s): {', '.join(unknown)}")
    credits = _refresh(args.topics or None, args.missing)
    print(f"{len(credits)} topic photos in {_TOPIC_DIR.relative_to(ROOT)}")
