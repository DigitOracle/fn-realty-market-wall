"""Shared helpers: polite HTTP, RSS parsing, dates, text clean-up."""
from __future__ import annotations

import datetime as dt
import email.utils
import html
import json
import os
import re
import ssl
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "pipeline" / "config"
STATE = ROOT / "pipeline" / "state"
OUT = ROOT / "public" / "data"

# Honest, generic client name. No personal or client details go to outside services.
UA = "Mozilla/5.0 (compatible; MarketWall/0.1; headline collector)"
UA_TOKEN = "MarketWall"
DUBAI = dt.timezone(dt.timedelta(hours=4))
_ctx = ssl.create_default_context()


def now_dubai() -> dt.datetime:
    return dt.datetime.now(DUBAI)


def fetch(url: str, timeout: float = 12, limit: int = 1_500_000, accept: str = "*/*") -> tuple[int, str, str]:
    """GET a URL; return (status, final_url, text). Raises on network errors."""
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
        raw = r.read(limit)
        charset = r.headers.get_content_charset() or "utf-8"
        return r.status, r.geturl(), raw.decode(charset, "ignore")


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str), encoding="utf-8")


def clean(text: str | None) -> str:
    if not text:
        return ""
    text = re.sub(r"<!\[CDATA\[|\]\]>", "", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(html.unescape(text))
    return re.sub(r"\s+", " ", text).strip()


def parse_date(value: str | None) -> dt.datetime | None:
    """RFC 822 (RSS), ISO 8601 (Atom, sitemaps) or common page dates."""
    if not value:
        return None
    value = value.strip()
    try:
        d = email.utils.parsedate_to_datetime(value)
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except Exception:
        pass
    try:
        d = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=DUBAI)
    except Exception:
        pass
    return find_date(value)


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DATE_PATTERNS = [
    (re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), "ymd"),
    (re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?,?\s+(\d{4})\b", re.I), "dmy"),
    (re.compile(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(\d{4})\b", re.I), "mdy"),
    (re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b"), "d/m/y"),
]


def find_date(text: str) -> dt.datetime | None:
    for rx, kind in _DATE_PATTERNS:
        m = rx.search(text)
        if not m:
            continue
        try:
            if kind == "ymd":
                y, mo, d = int(m[1]), int(m[2]), int(m[3])
            elif kind == "dmy":
                d, mo, y = int(m[1]), _MONTHS[m[2][:3].lower()], int(m[3])
            elif kind == "mdy":
                mo, d, y = _MONTHS[m[1][:3].lower()], int(m[2]), int(m[3])
            else:
                d, mo, y = int(m[1]), int(m[2]), int(m[3])
            if 2015 <= y <= 2035:
                return dt.datetime(y, mo, d, 12, tzinfo=DUBAI)
        except (ValueError, KeyError):
            continue
    return None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def parse_feed(text: str) -> list[dict]:
    """Parse RSS or Atom into [{title, link, date, source, summary}]."""
    items: list[dict] = []
    try:
        root = ET.fromstring(text.encode("utf-8", "ignore"))
    except ET.ParseError:
        return _parse_feed_regex(text)
    for node in root.iter():
        if _local(node.tag) not in ("item", "entry"):
            continue
        rec = {"title": "", "link": "", "date": None, "source": "", "summary": ""}
        for ch in node:
            name = _local(ch.tag)
            if name == "title":
                rec["title"] = clean(ch.text)
            elif name == "link":
                rec["link"] = (ch.text or ch.get("href") or "").strip() or rec["link"]
            elif name in ("pubdate", "published", "updated", "date") and not rec["date"]:
                rec["date"] = parse_date(ch.text)
            elif name == "source":
                rec["source"] = clean(ch.text)
            elif name in ("description", "summary") and not rec["summary"]:
                rec["summary"] = clean(ch.text)[:600]
            elif name == "group" and not rec["summary"]:          # YouTube: media:group/media:description
                rec["summary"] = next((clean(g.text)[:600] for g in ch if _local(g.tag) == "description"), "")
        if rec["title"]:
            items.append(rec)
    return items


def _parse_feed_regex(text: str) -> list[dict]:
    out = []
    for block in re.findall(r"<item\b.*?</item>|<entry\b.*?</entry>", text, re.S | re.I):
        def tag(t):
            m = re.search(rf"<{t}\b[^>]*>(.*?)</{t}>", block, re.S | re.I)
            return m.group(1) if m else ""
        link = clean(tag("link")) or (re.search(r'<link[^>]+href="([^"]+)"', block) or [None, ""])[1]
        out.append({"title": clean(tag("title")), "link": link,
                    "date": parse_date(clean(tag("pubDate")) or clean(tag("published")) or clean(tag("updated"))),
                    "source": clean(tag("source")), "summary": clean(tag("description"))[:600]})
    return [o for o in out if o["title"]]


def youtube_api(channel_id: str, timeout: float = 12) -> list[dict]:
    """A channel's newest videos from YouTube's official API, in the same form as parse_feed().
    Costs 1 of the 10,000 units a day. The key goes in a header, so it can never show up in an error or a log."""
    key = os.environ.get("YOUTUBE_API_KEY", "").strip()
    if not key:
        raise RuntimeError("YOUTUBE_API_KEY is not set")
    url = "https://www.googleapis.com/youtube/v3/playlistItems?" + urllib.parse.urlencode(
        {"part": "snippet,contentDetails", "maxResults": 15, "playlistId": "UU" + channel_id[2:]})   # UU... = the channel's uploads
    req = urllib.request.Request(url, headers={"User-Agent": UA, "X-Goog-Api-Key": key})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx) as r:
        data = json.loads(r.read().decode("utf-8", "ignore"))
    out = []
    for it in data.get("items") or []:
        sn, cd = it.get("snippet") or {}, it.get("contentDetails") or {}
        vid, title = cd.get("videoId"), clean(sn.get("title"))
        if not vid or not cd.get("videoPublishedAt") or not title:      # private and deleted videos have no publish date
            continue
        out.append({"title": title, "link": "https://www.youtube.com/watch?v=" + vid, "date": parse_date(cd["videoPublishedAt"]),
                    "source": "", "summary": clean(sn.get("description"))[:600]})
    return out


def youtube_channel(channel_id: str, timeout: float = 12, left=lambda: 60.0) -> tuple[list[dict], bool]:
    """A channel's newest videos: (videos, True when they came from the backup).
    The public feed comes first. YouTube sometimes refuses it for part of the channels (27 to 29 Dec 2026: HTTP 503), so then the
    official API is asked, and then the feed once more. `left` gives the seconds left; the second try needs 8 of them."""
    def feed() -> list[dict]:
        text = fetch(f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}", timeout=max(3.0, min(timeout, left() - 1)))[2]
        items = parse_feed(text)
        if not items and "<feed" not in text[:3000].lower():
            raise RuntimeError("not a feed (%d bytes)" % len(text))
        for it in items:                       # one form of link from both routes: the wall names its stories by the link
            it["link"] = re.sub(r"youtube\.com/shorts/([\w-]{11}).*", r"youtube.com/watch?v=\1", it["link"])
        return items

    def short(e: Exception) -> str:
        return "HTTP %s" % e.code if hasattr(e, "code") else ("%s: %s" % (type(e).__name__, e))[:90]
    try:
        return feed(), False
    except Exception as e:  # noqa: BLE001 - refused, timed out or unreadable: use the backup
        first = short(e)
    try:
        return youtube_api(channel_id, max(3.0, min(timeout, left() - 1))), True
    except Exception as e:  # noqa: BLE001
        second = short(e)
    if left() > 8:
        time.sleep(1.5)
        try:
            return feed(), False
        except Exception:  # noqa: BLE001
            pass
    raise RuntimeError(f"feed {first}; backup {second}")


def google_news(query: str) -> str:
    return "https://news.google.com/rss/search?" + urllib.parse.urlencode(
        {"q": query, "hl": "en-AE", "gl": "AE", "ceid": "AE:en"})


def bing_news(query: str) -> str:
    return "https://www.bing.com/news/search?" + urllib.parse.urlencode({"q": query, "format": "rss"})


def strip_source_suffix(title: str, source: str) -> str:
    """Google News titles end with ' - Source'. Drop it when it matches the source."""
    if source and title.endswith(" - " + source):
        return title[: -len(source) - 3].strip()
    m = re.match(r"^(.*\S)\s+[-|]\s+([^-|]{2,40})$", title)
    if m and source and m.group(2).strip().lower() == source.lower():
        return m.group(1)
    return title


def norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()[:90]


def iso(d: dt.datetime | None) -> str | None:
    return d.astimezone(DUBAI).isoformat(timespec="minutes") if d else None


SMALL = {"and", "of", "the", "at", "in", "on", "by", "for", "to", "a"}


def nice_case(name: str) -> str:
    """Title-case names stored in capitals, keeping short acronyms."""
    if not name:
        return name
    name = re.sub(r"\s+", " ", name).strip()
    if not name.isupper():
        return name
    words = []
    for i, w in enumerate(name.split(" ")):
        lw = w.lower()
        if i and lw in SMALL:
            words.append(lw)
        elif len(w) <= 3 and w.isalpha() and w not in {"AL", "THE", "BAY", "SEA", "OAK"}:
            words.append(w)  # JVC, DIP, JBR, MAF
        else:
            words.append(lw.capitalize())
    return " ".join(words)
