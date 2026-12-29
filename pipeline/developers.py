"""Developer announcements and project launches for the LATEST headline ticker.

Three channels per developer in config/developers.json:
  1. its own site, by method: rss, sitemap or html (last 30 days);
  2. its YouTube channel: the public feed, or the official API when the feed is refused (last 14 days);
  3. Google News, for the big developers whose sites block scripts (last 14 days).

collect() returns {"items": [...], "sources": [...], "generated_at": iso}.
A failing site never stops the run; its error is reported in "sources".
"""
from __future__ import annotations

import concurrent.futures as cf
import datetime as dt
import html as htmllib
import re
import time
import urllib.parse
from collections import Counter

from common import (CONFIG, DUBAI, SMALL, clean, fetch, find_date, google_news, iso, load_json, nice_case, norm_title,
                    now_dubai, parse_date, parse_feed, strip_source_suffix, youtube_channel)

WORKERS = 8
TIMEOUT = 12
SITE_DAYS = 30
VIDEO_DAYS = 14
NEWS_DAYS = 14
PER_DEV = 3
TOTAL = 30
DETAIL_PER_DEV = 3       # article pages fetched per developer, newest first
MAX_TEXT = 150

# Corrections to config/developers.json found while building this collector.
# The config file itself is left untouched.
OVERRIDES: dict[str, dict] = {
    # The config regex matched every external link (fonts, CDN, social). Use the press-release cards.
    "Binghatti": {"item_regex": r'href="(https://www\.binghatti\.com/en/pr/[^"]+)"'},
    # The config regex matched every external link on the page. Use the coverage cards only.
    "Select Group": {"item_regex": r'<a href="(https?://[^"]+)"[^>]*class="media_item-link'},
    # The blog sitemap has no <lastmod> and the posts are evergreen guides: nothing datable.
    # DAMAC is covered by YouTube and the Google News fallback instead.
    "DAMAC": {"method": "none"},
    # Project pages only, no news.
    "Zaya": {"method": "none"},
}

# Display name, ticker tag, how a headline names the developer, and per-developer filters.
#   alias:   regex that means "this headline names the developer"
#   query:   Google News search term (only for the fallback developers)
#   exclude: drop headlines matching this (other countries, unrelated namesakes)
#   need:    the headline must match this (group-wide sites that also post non-property news)
#   brand_only: keep only site posts that name the developer (blog-style sources)
META: dict[str, dict] = {
    "Emaar": {"tag": "EMAAR", "alias": r"\bEmaar\b", "query": '"Emaar"',
              "exclude": r"\bMisr\b|Egypt|Cairo|India|Gurugram|Pakistan|Lahore|Turk|Istanbul|\bNYE\b|New Year|"
                         r"fireworks|countdown|concert|festival|Dubai Fountain|Dar wa Emaar|Saudi"},
    "Binghatti": {"tag": "BINGHATTI", "alias": r"\bBinghatti\b"},
    "Azizi": {"tag": "AZIZI", "alias": r"\bAzizi\b", "query": '"Azizi Developments"', "exclude": r"Afghan|Kabul"},
    "Sobha": {"tag": "SOBHA", "alias": r"\bSobha\b", "query": '"Sobha Realty"',
              "exclude": r"Bengaluru|Bangalore|Kerala|Gurugram|Gurgaon|Pune|Chennai|Hyderabad|Kochi|\bNSE\b|\bBSE\b|"
                         r"Sobha Ltd|Sobha Limited|crore|\bRs\b"},
    "Danube": {"tag": "DANUBE", "alias": r"\bDanube\b"},
    "DAMAC": {"tag": "DAMAC", "alias": r"\bDAMAC\b", "query": '"DAMAC"',
              "exclude": r"\bDamac FC\b|Pro League|football|squad|\bvs\.?\b|live score|data cent|DAMAC Digital"},
    "Nakheel": {"tag": "NAKHEEL", "alias": r"\bNakheel\b"},
    "Meraas": {"tag": "MERAAS", "alias": r"\bMeraas\b", "query": '"Meraas"'},
    "Dubai Holding": {"tag": "DUBAI HOLDING", "alias": r"\bDubai Holding\b",
                      "need": r"propert|real estate|residen|homes|villas|apartments|townhouse|communit|palm|island|"
                              r"nakheel|meraas|launch|handover|plots|masterplan|tower"},
    "Dubai Properties": {"tag": "DUBAI PROPS", "alias": r"\bDubai Properties\b|\bDubai Holding Real Estate\b"},
    "Ellington": {"tag": "ELLINGTON", "alias": r"\bEllington\b"},
    "Select Group": {"tag": "SELECT", "alias": r"\bSelect Group\b"},
    "Imtiaz": {"tag": "IMTIAZ", "alias": r"\bImtiaz\b"},
    "Deyaar": {"tag": "DEYAAR", "alias": r"\bDeyaar\b"},
    "Majid Al Futtaim": {"tag": "MAF", "alias": r"\bMajid Al Futtaim\b|\bTilal Al Ghaf\b|\bGhaf Woods\b",
                         "need": r"tilal|ghaf|communit|residen|homes|villas|apartments|townhouse|real estate|propert"},
    "Reportage": {"tag": "REPORTAGE", "alias": r"\bReportage\b|\bCosmo Developments\b",
                  "need": r"dubai|meydan|jvc|town square|dubailand|arjan|al furjan|jumeirah|marina|business bay|"
                          r"sports city|motor city|majan|launch|unveil|handover|ips"},
    "Samana": {"tag": "SAMANA", "alias": r"\bSamana\b", "brand_only": True},
    "Object 1": {"tag": "OBJECT 1", "alias": r"\bObject ?1\b"},
    "Aldar": {"tag": "ALDAR", "alias": r"\bAldar\b", "need": r"\bdubai\b"},
    "Omniyat": {"tag": "OMNIYAT", "alias": r"\bOmniyat\b"},
    "Arada": {"tag": "ARADA", "alias": r"\bArada\b",
              "need": r"\bdubai\b|palm jumeirah|jumeirah|armani|business bay|downtown|marina|uae"},
    "Expo City Dubai": {"tag": "EXPO CITY", "alias": r"\bExpo City\b",
                        "need": r"propert|real estate|residen|homes|villas|apartments|townhouse|communit|launch|"
                                r"handover|sales|liveable|district"},
    "Dubai South Properties": {"tag": "DUBAI SOUTH", "alias": r"\bDubai South\b",
                               "need": r"propert|real estate|residen|homes|villas|apartments|townhouse|communit|"
                                       r"south bay|the pulse|plots|launch|handover"},
    "Wasl": {"tag": "WASL", "alias": r"\bwasl\b", "query": '"wasl"',
             "need": r"propert|real estate|residen|homes|villas|apartments|tower|communit|project|launch|handover",
             "exclude": r"\bAl Wasl (FC|Club)\b|football|league|coach|\bmatch\b|\bAFC\b"},
    "Meydan": {"tag": "MEYDAN", "alias": r"\bMeydan\b", "query": '"Meydan"',
               "need": r"residen|villas|homes|apartments|townhouse|tower|district|communit|project|launch|handover|"
                       r"sobha|propert|real estate|horizon|hartland|district one",
               "exclude": r"\brac(e|es|ing)\b|horse|world cup|jockey|carnival|free ?zone|licen[cs]e"},
    "Nshama": {"tag": "NSHAMA", "alias": r"\bNshama\b", "query": '"Nshama"'},
    "Iman Developers": {"tag": "IMAN", "alias": r"\bIman\b"},
    "Palma Holding": {"tag": "PALMA", "alias": r"\bPalma\b"},
    "Beyond Developments": {"tag": "BEYOND", "alias": r"\bBeyond Developments?\b|\bBEYOND\b",
                            "query": '"Beyond Developments"'},
    "Peninsula": {"tag": "H&H", "alias": r"\bH&H\b|\bPeninsula\b"},
    "Tiger Group": {"tag": "TIGER", "alias": r"\bTiger (Group|Properties)\b"},
    "Leos": {"tag": "LEOS", "alias": r"\bLeos\b"},
    "Taraf": {"tag": "TARAF", "alias": r"\bTaraf\b"},
    "Zaya": {"tag": "ZAYA", "alias": r"\bZaya\b"},
    "Eden Hills": {"tag": "H&H", "alias": r"\bEden Hills\b|\bH&H\b"},
    "Al Habtoor": {"tag": "AL HABTOOR", "alias": r"\bHabtoor\b"},
    "Arista": {"tag": "ARISTA", "alias": r"\bArista\b"},
    "London Gate": {"tag": "LONDON GATE", "alias": r"\bLondon Gate\b"},
    "Prestige One": {"tag": "PRESTIGE ONE", "alias": r"\bPrestige ?One\b", "brand_only": True},
    "Vincitore": {"tag": "VINCITORE", "alias": r"\bVincitore\b", "brand_only": True},
    "Grid": {"tag": "GRID", "alias": r"\bGRID\b|\bGrid (Developments?|Properties|Realty)\b",
             "query": '("Grid Developments" OR "Grid Properties" OR "Grid Realty")',
             "exclude": r"power grid|electric|smart grid"},
    "Riviera Vista": {"tag": "RIVIERA VISTA", "alias": r"\bRiviera Vista\b"},
    "Bloom Holding": {"tag": "BLOOM", "alias": r"\bBloom\b", "need": r"\bdubai\b"},
    "Union Properties": {"tag": "UNION PROPS", "alias": r"\bUnion Properties\b"},
}

NEWS_QUERY = '{q} (launch OR launches OR unveils OR announces OR handover) when:{d}d'

LAUNCH = re.compile(
    r"\b(launch(es|ed|ing)?|unveil(s|ed|ing)?|new (project|community|tower|phase|development|collection)|"
    r"phase|towers?|residences|sales? (open|opens|opening|launch)|EOI|expressions? of interest|"
    r"hand(s|ed)? ?over|handover|break(s)? ground|groundbreaking|sold out|sells out|sell-out|debut(s)?|"
    r"introduc(es|ing|ed)|first look|show (residence|home|villa)|masterplan|master community|"
    r"off-plan|pre-launch|coming soon)\b|\badds? .{0,40}\b(apartments|villas|homes|units|townhouses)\b", re.I)

# For videos, "tower" or "residences" alone is marketing; these mean an actual launch.
LAUNCH_VIDEO = re.compile(
    r"\b(launch(es|ed|ing)?|unveil(s|ed|ing)?|EOI|expressions? of interest|coming soon|introduc(es|ing)|"
    r"pre-launch|sales? (open|opens|now open)|now open|register (your )?interest|hand(s|ed)? ?over|handover|"
    r"break(s)? ground|groundbreaking|sold out|sells out|new (project|phase|tower|community)|phase \d)\b", re.I)
# Evergreen guides and listicles that blog-style sources mix in with their news.
GUIDE = re.compile(r"\b(guide|how to|tips|what to (check|know|expect)|why (you|invest|buy)|everything you need|"
                   r"things to know|reasons to|explained|checklist|faqs?|vs\.?|versus|where to invest|"
                   r"top \d+|best .{0,30} (to|in) (buy|invest|dubai))\b|\?\s*$", re.I)
# Headline verbs: used to prefer a slug that says what happened over a page title that only names a thing.
VERB = re.compile(r"\b(launch(es|ed)?|unveil(s|ed)?|hands? over|handed over|announc(es|ed)|signs?|signed|awards?|"
                  r"awarded|wins?|won|complet(es|ed)|opens?|opened|breaks? ground|adds?|partners?|sells? out|"
                  r"sold out|records?|marks?|introduc(es|ed)|reveals?|appoints?|acquires?|expands?|delivers?|"
                  r"begins?|starts?|commences?|celebrates?|secures?|named|receives?|achieves?|reports?|posts?)\b",
                  re.I)
# Share-price and index stories belong to the markets tape, not the developer ticker.
MARKET_NOISE = re.compile(r"\b(Mideast Stocks|stocks?|index|indices|bourse|share price|shares (rise|fall|gain|drop|"
                          r"jump|slip)|DFM|ADX|Tadawul|dividend)\b", re.I)
# A video only makes the ticker if it reads like news, not brand marketing.
NEWSY = re.compile(r"\b(update|progress|construction|handover|hand(s|ed)? over|milestone|awards?|wins?|record|sales|"
                   r"sold|complet(es|ed|ion)|announce[sd]?|signs?|signing|partner(s|ship)?|agreement|opens?|opening|"
                   r"inaugurat\w*|groundbreaking|topping[- ]out|keys|ceremony|press conference)\b", re.I)

EVERGREEN = {
    "about", "about-us", "contact", "contact-us", "careers", "career", "jobs", "projects", "our-projects",
    "communities", "privacy", "privacy-policy", "terms", "terms-and-conditions", "terms-of-use", "faq", "faqs",
    "sitemap", "login", "register", "search", "disclaimer", "cookie-policy", "investors", "investor-relations",
    "news", "press", "press-release", "press-releases", "media", "media-centre", "media-center", "media-centers",
    "blog", "blogs", "latest-news", "news-and-press", "industry-news", "newsroom", "media_center", "media-hub",
    "news-events", "news-media", "events", "en", "ar", "pr", "tag", "category", "author", "page",
}
GENERIC = re.compile(r"^(read more|know more|full story|learn more|view more|view all|more|details|discover more|"
                     r"explore|see more|continue reading|click here|download|watch|shorts?|reels?|teaser|trailer|"
                     r"coming soon|new|video|live|update|vlog|launch|launching soon)$", re.I)
STOP = {"the", "and", "for", "with", "its", "from", "into", "at", "of", "in", "on", "to", "a", "an", "by", "as",
        "dubai", "uae", "new", "has", "have", "will", "over", "after", "are", "is", "be", "that", "this"}
ACRONYMS = {"aed", "uae", "usd", "dld", "rera", "ceo", "cfo", "coo", "ips", "jvc", "jvt", "jlt", "dlrc", "difc",
            "ipo", "eoi", "esg", "mou", "fy", "h1", "h2", "q1", "q2", "q3", "q4", "9m", "adgm", "adcb", "ai",
            "mena", "gcc", "uk", "us", "nyc", "dxb", "rak", "fsra", "cnbc", "ipa"}
# Emoji, pictographs, dingbats, flags, variation selectors and joiners.
EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U00002B00-\U00002BFF\U00002300-\U000023FF"
                   "\U0001F1E6-\U0001F1FF\u200d\ufe0f\u20e3]")


# ---------------------------------------------------------------- config

def _display(brand: str) -> str:
    """'Majid Al Futtaim (communities)' -> 'Majid Al Futtaim'; 'Meydan / Sobha-Meydan' -> 'Meydan'."""
    return re.sub(r"\s*\(.*?\)", "", brand).split(" / ")[0].strip()


def _load() -> list[dict]:
    devs = []
    for raw in load_json(CONFIG / "developers.json", []):
        d = dict(raw)
        d["name"] = _display(d.get("brand") or "")
        if not d["name"]:
            continue
        d.update(OVERRIDES.get(d["name"], {}))
        meta = META.get(d["name"], {})
        d["tag"] = meta.get("tag") or d["name"].upper()[:14]
        d["alias"] = re.compile(meta.get("alias") or re.escape(d["name"]), re.I if d["name"] != "Grid" else 0)
        d["need"] = re.compile(meta["need"], re.I) if meta.get("need") else None
        d["exclude"] = re.compile(meta["exclude"], re.I) if meta.get("exclude") else None
        d["brand_only"] = bool(meta.get("brand_only"))
        d["query"] = meta.get("query")
        devs.append(d)
    return devs


# ---------------------------------------------------------------- text helpers

def _ascii_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    return sum(c.isascii() for c in letters) / len(letters) if letters else 0.0


def _tidy(text: str) -> str:
    text = clean(text)
    text = re.sub(r"^(press release|news|media release|announcement)\s*[:|-]\s*", "", text, flags=re.I)
    text = text.strip(" -|:\u2013\u2014\u00b7")
    if text.isupper() and len(text) > 12:
        text = nice_case(text)
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT].rsplit(" ", 1)[0].rstrip(",;:-") + "\u2026"
    return text


def _strip_site_suffix(title: str, dev: dict) -> str:
    """Drop ' | Site name' or ' - Brand' heads and tails from page titles."""
    sep = r"\s*\|\s*|\s+[-\u2013\u2014]\s+"
    for _ in range(3):
        tail = re.match(rf"^(.*\S)(?:{sep})([^|]{{1,70}})$", title)
        if tail and _is_brand_only(tail.group(2), dev):
            title = tail.group(1)
            continue
        head = re.match(rf"^([^|]{{1,70}}?)(?:{sep})(.*\S)$", title)
        if head and _is_brand_only(head.group(1), dev):
            title = head.group(2)
            continue
        break
    return title.strip()


def _is_brand_only(part: str, dev: dict) -> bool:
    words = set(norm_title(part).split()) - {"official", "properties", "property", "developments", "developers",
                                              "development", "realty", "group", "holding", "dubai", "uae", "llc",
                                              "channel", "real", "estate", "the", "en", "home", "news", "media",
                                              "centre", "center", "press", "release", "releases", "by", "pjsc"}
    core = set(norm_title(dev["name"]).split()) - {"properties", "developers", "developments", "holding", "group"}
    return not words or words <= core


def _slug_title(url: str) -> str:
    path = urllib.parse.urlparse(url).path.rstrip("/")
    slug = urllib.parse.unquote(path.rsplit("/", 1)[-1])
    slug = re.sub(r"\.(html?|aspx|php)$", "", slug)
    slug = re.sub(r"[-_](\d{1,6}|[0-9a-f]{8,})$", "", slug)       # trailing ids
    words = [w for w in re.split(r"[-_+]+", slug) if w]
    out = []
    for i, w in enumerate(words):
        lw = w.lower()
        if lw in ACRONYMS:
            out.append(lw.upper())
        elif re.fullmatch(r"dh\d+.*", lw):
            out.append("Dh" + lw[2:])
        elif i == 0:
            out.append(lw.capitalize())
        else:
            out.append(lw)
    text = " ".join(out)
    return text


def _recase(slug_title: str, page_title: str) -> str:
    """Give a slug headline the capitals used by the page title (Title Case pages stay Title Case)."""
    words = re.findall(r"[A-Za-z0-9][\w'\u2019&.-]*", page_title)
    caps = {re.sub(r"['\u2019]s$", "", w).lower(): re.sub(r"['\u2019]s$", "", w) for w in words}
    long = [w for w in words if len(w) >= 4]
    titlecase = bool(long) and sum(w[0].isupper() for w in long) / len(long) > 0.7
    out = []
    for i, w in enumerate(slug_title.split()):
        lw = w.lower()
        if w.isupper() and len(w) > 1:
            out.append(w)
        elif caps.get(lw, "")[:1].isupper():
            out.append(caps[lw])
        elif i == 0 or (titlecase and lw not in SMALL):
            out.append(lw.capitalize())
        else:
            out.append(lw)
    return " ".join(out)


def _slug_readable(title: str) -> bool:
    words = title.split()
    return len(words) >= 4 and sum(len(w) > 1 for w in words) >= 4 and not re.search(r"\d{5,}|[0-9a-f]{10,}", title)


def _url_date(url: str) -> tuple[dt.datetime | None, bool]:
    """Date carried in a URL. Returns (date, exact). Month-only paths give day 1 and exact=False."""
    m = re.search(r"/(20\d{2})[/-](\d{1,2})[/-](\d{1,2})(?:/|-|$)", url)
    if m:
        try:
            return dt.datetime(int(m[1]), int(m[2]), int(m[3]), 12, tzinfo=DUBAI), True
        except ValueError:
            pass
    m = re.search(r"/(20\d{2})/(\d{1,2})/", url)
    if m and 1 <= int(m[2]) <= 12:
        return dt.datetime(int(m[1]), int(m[2]), 1, 12, tzinfo=DUBAI), False
    return None, False


def _evergreen(url: str) -> bool:
    path = urllib.parse.urlparse(url).path.lower().rstrip("/")
    if not path:
        return True
    last = path.rsplit("/", 1)[-1]
    return last in EVERGREEN or bool(re.fullmatch(r"\d{1,3}|page|p\d+", last))


def kind_of(text: str) -> str:
    return "launch" if LAUNCH.search(text) else "developer"


def _relevant(text: str, url: str, dev: dict) -> bool:
    probe = f"{text} {_slug_title(url) if url else ''}"
    if dev["exclude"] and dev["exclude"].search(probe):
        return False
    if dev["need"] and not dev["need"].search(probe):
        return False
    if dev["brand_only"] and not dev["alias"].search(probe):
        return False
    return True


# ---------------------------------------------------------------- page parsing

def _meta(page: str, *names: str) -> str:
    for n in names:
        for rx in (rf'<meta[^>]+(?:property|name|itemprop)=["\']{re.escape(n)}["\'][^>]*content=["\']([^"\']+)',
                   rf'<meta[^>]+content=["\']([^"\']+)["\'][^>]*(?:property|name|itemprop)=["\']{re.escape(n)}["\']'):
            m = re.search(rx, page, re.I)
            if m:
                return htmllib.unescape(m.group(1)).strip()
    return ""


def _page_info(page: str, dev: dict) -> tuple[str, dt.datetime | None]:
    """Headline and published date of an article page."""
    title = _meta(page, "og:title", "twitter:title")
    if not title:
        m = re.search(r"<h1\b[^>]*>(.*?)</h1>", page, re.S | re.I) or re.search(r"<title[^>]*>(.*?)</title>", page,
                                                                                  re.S | re.I)
        title = clean(m.group(1)) if m else ""
    title = _strip_site_suffix(clean(title), dev)
    date = None
    raw = _meta(page, "article:published_time", "datePublished", "pubdate", "publish-date", "date", "dc.date")
    if not raw:
        m = re.search(r'"datePublished"\s*:\s*"([^"]+)"', page)
        raw = m.group(1) if m else ""
    if raw:
        date = parse_date(raw)
    if not date:
        m = re.search(r"<h1\b", page, re.I)
        body = page[m.start():m.start() + 60_000] if m else page[:200_000]
        tm = re.search(r'<time[^>]+datetime=["\']([^"\']+)', body, re.I)
        date = parse_date(tm.group(1)) if tm else None
        if not date:
            date = find_date(clean(re.sub(r"<(script|style)\b.*?</\1>", " ", body, flags=re.S | re.I))[:6000])
    return title, date


_A_START = re.compile(r"<a\s", re.I)
_A_END = re.compile(r"</a\s*>", re.I)


def _anchor(page: str, pos: int) -> tuple[str, int, int] | None:
    """The <a> element whose opening tag contains position pos: (opening tag, inner start, inner end)."""
    starts = [m.start() for m in _A_START.finditer(page, max(0, pos - 2000), pos + 1)]
    if not starts or page.find(">", starts[-1], pos) != -1:
        return None          # pos is not inside an <a ...> opening tag
    tag_end = page.find(">", pos)
    close = _A_END.search(page, tag_end, tag_end + 12_000) if tag_end > 0 else None
    if not close:
        return None
    return page[starts[-1]:tag_end + 1], tag_end + 1, close.start()


_HEAD = re.compile(r"<h[1-6]\b[^>]*>(.*?)</h[1-6]>"
                   r'|<(\w+)\b[^>]*class="[^"]*(?:title|heading|headline)[^"]*"[^>]*>(.*?)</\2>', re.S | re.I)
_TIME = re.compile(r'<time[^>]+datetime=["\']([^"\']+)', re.I)
_TEXT = re.compile(r">([^<>]{6,120})<")
_JUNK = re.compile(r"<(script|style|svg)\b.*?</\1>", re.S | re.I)


def _ok_title(t: str) -> bool:
    return 15 <= len(t) <= 260 and len(t.split()) >= 3 and not GENERIC.match(t)


def _headings(page: str, lo: int, hi: int) -> list[tuple[int, str]]:
    out = []
    for m in _HEAD.finditer(page, lo, hi):
        t = clean(m.group(1) if m.group(1) is not None else m.group(3))
        if _ok_title(t):
            out.append((m.start(), t))
    return out


def _dates(page: str, lo: int, hi: int) -> list[tuple[int, dt.datetime]]:
    out = []
    for m in _TIME.finditer(page, lo, hi):
        d = parse_date(m.group(1))
        if d:
            out.append((m.start(), d))
    for m in _TEXT.finditer(page, lo, hi):
        d = find_date(htmllib.unescape(m.group(1)))
        if d:
            out.append((m.start(), d))
    return out


def _overlap(slug: set[str], text: str) -> float:
    return len(slug & _tokens(text)) / len(slug) if slug else 0.0


def _html_items(page: str, base: str, dev: dict) -> list[dict]:
    """Headline links on a list page, each with the title and date of its own card."""
    rx = re.compile(dev.get("item_regex") or r'href="([^"]+)"', re.I | re.S)
    occ: dict[str, list[int]] = {}
    for m in rx.finditer(page):
        link = (m.group(1) if m.groups() else m.group(0)).strip()
        if link.startswith(("mailto:", "tel:", "#", "javascript:")):
            continue
        url = urllib.parse.urljoin(base, htmllib.unescape(link))
        occ.setdefault(url, []).append(m.start(1) if m.groups() else m.start())
    marks = sorted((p, u) for u, ps in occ.items() for p in ps)
    out = []
    for rank, (url, ps) in enumerate(occ.items()):
        if _evergreen(url) or "?" in url:
            continue
        first, last = ps[0], ps[-1]
        lo = max([p for p, u in marks if u != url and p < first], default=0)
        hi = min([p for p, u in marks if u != url and p > last], default=len(page))
        lo, hi = max(lo, first - 3000), min(hi, last + 3000)
        slug = _tokens(_slug_title(url))
        slug = slug if len(slug) >= 3 else set()

        # 1. The link itself: a heading inside it, its text, or its title attribute.
        cands: list[tuple[float, int, str]] = []
        for pos in ps:
            a = _anchor(page, pos)
            if not a:
                continue
            tag, i0, i1 = a
            for hp, ht in _headings(page, i0, i1)[:1]:
                cands.append((3, hp, ht))
            text = clean(_JUNK.sub(" ", page[i0:i1]))
            if _ok_title(text):
                cands.append((2, i0, text))
            m = re.search(r'\b(?:title|aria-label)="([^"]{15,260})"', tag)
            if m and _ok_title(clean(m.group(1))):
                cands.append((1, pos, clean(m.group(1))))
        side = "link"
        if cands and (not slug or max(_overlap(slug, c[2]) for c in cands) >= 0.3):
            _, tpos, title = max(cands, key=lambda c: (_overlap(slug, c[2]), c[0]))
        else:
            # 2. A heading in the card around the link: the best match for the URL slug, then real <hN>
            #    headings over class="...title" ones, then the nearest (after the link slightly preferred).
            opts = [("before", p, t) for p, t in _headings(page, lo, first)]
            opts += [("after", p, t) for p, t in _headings(page, last, hi)]

            def rank_opt(o: tuple[str, int, str]) -> tuple:
                is_h = bool(re.match(r"<h[1-6]", page[o[1]:o[1] + 3], re.I))
                dist = (first - o[1]) * 1.5 if o[0] == "before" else o[1] - last
                return (_overlap(slug, o[2]) if slug else 0, is_h, -dist)
            side, tpos, title = max(opts, key=rank_opt) if opts else ("link", first, "")

        # Date: the one closest to the headline, on the headline's side of the link.
        dlo, dhi = {"before": (lo, last + 300), "after": (first, hi)}.get(side, (lo, hi))
        found = _dates(page, dlo, dhi)
        date = min(found, key=lambda d: abs(d[0] - tpos))[1] if found else None
        url_date, url_exact = _url_date(url)
        exact = True
        if url_date and (url_exact or not date):      # a full date in the URL beats anything read off the page
            date, exact = url_date, url_exact
        out.append({"url": url, "title": title, "date": date, "exact": exact, "rank": rank})
    return out


def _sitemap_items(text: str, dev: dict) -> tuple[list[dict], list[str]]:
    """(url entries, child sitemaps if this is an index)."""
    rx = re.compile(dev["item_regex"]) if dev.get("item_regex") else None
    if "<sitemapindex" in text[:3000]:
        kids = re.findall(r"<loc>\s*(.*?)\s*</loc>", text, re.S)
        return [], [htmllib.unescape(k) for k in kids]
    out = []
    for i, block in enumerate(re.findall(r"<url>(.*?)</url>", text, re.S | re.I)):
        loc = re.search(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", block, re.S)
        if not loc:
            continue
        url = htmllib.unescape(loc.group(1).strip())
        if rx and not rx.search(url):
            continue
        if _evergreen(url):
            continue
        lm = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", block, re.S)
        news = re.search(r"<news:publication_date>\s*(.*?)\s*</news:publication_date>", block, re.S)
        date, exact = _url_date(url)
        if not date and news:
            date, exact = parse_date(news.group(1)), True
        if not date and lm:
            date, exact = parse_date(lm.group(1)), False      # lastmod: may be a later edit
        out.append({"url": url, "title": _slug_title(url), "date": date, "exact": exact, "rank": i})
    return out, []


# ---------------------------------------------------------------- channels

def _err(e: Exception) -> str:
    code = getattr(e, "code", None)
    if code:
        return f"HTTP {code}"
    reason = getattr(e, "reason", None)
    msg = str(reason or e) or type(e).__name__
    return f"{type(e).__name__}: {msg}"[:90]


def _site(dev: dict, now: dt.datetime) -> dict:
    """List page/feed/sitemap -> candidate items (some still need an article fetch)."""
    method, url = dev.get("method"), dev.get("url")
    res = {"ok": None, "error": None, "items": [], "detail": []}
    if method not in ("rss", "sitemap", "html") or not url or dev.get("robots_disallows"):
        return res
    try:
        _, final, text = fetch(url, timeout=TIMEOUT)
        if method == "sitemap":
            items, kids = _sitemap_items(text, dev)
            if kids:   # sitemap index: read the newest news-like child (Yoast numbers them)
                pick = [k for k in kids if re.search(r"news|press|media|post", k, re.I)] or kids
                pick.sort(key=lambda k: [int(n) for n in re.findall(r"\d+", k)] or [0])
                _, final, text = fetch(pick[-1], timeout=TIMEOUT)
                items, _ = _sitemap_items(text, dev)
        elif method == "rss":
            items = [{"url": r["link"], "title": r["title"], "date": r["date"], "exact": True, "rank": i}
                     for i, r in enumerate(parse_feed(text))]
        else:
            items = _html_items(text, final, dev)
        res["ok"] = True
    except Exception as e:  # noqa: BLE001 - a broken site must never stop the run
        res["ok"], res["error"] = False, "site: " + _err(e)
        return res

    cutoff = now - dt.timedelta(days=SITE_DAYS)
    dated = [it for it in items if it["date"] and it["date"] >= cutoff]
    undated = [it for it in items if not it["date"]]
    # Developer filters run on the list-level title (or slug) here, and on the final headline again later.
    dated = [it for it in dated if _relevant(it["title"], it["url"], dev)]
    dated.sort(key=lambda it: it["date"], reverse=True)
    detail: list[dict] = []
    ready: list[dict] = []
    for it in dated:
        readable = bool(it["title"]) and _slug_readable(it["title"])
        if method == "sitemap" or not it["exact"] or not readable:
            if len(detail) < DETAIL_PER_DEV and "?" not in it["url"]:
                detail.append(it)
        else:
            ready.append(it)
    if not dated and undated and method != "rss":
        # No dates on the list: the first links in page/sitemap order are usually the newest.
        for it in sorted(undated, key=lambda x: x["rank"]):
            if len(detail) >= DETAIL_PER_DEV:
                break
            if "?" not in it["url"] and _relevant(it["title"] or "", it["url"], dev):
                detail.append(it)
    res["items"], res["detail"] = ready, detail
    return res


def _detail(it: dict, dev: dict) -> dict:
    """Fetch one article page for its real headline and publish date."""
    try:
        _, _, page = fetch(it["url"], timeout=TIMEOUT, limit=800_000)
    except Exception:  # noqa: BLE001
        page = ""
    title, date = _page_info(page, dev) if page else ("", None)
    slug = _slug_title(it["url"])
    if not title or len(title) < 15 or _is_brand_only(title, dev):
        title = it["title"] if it["title"] and _slug_readable(it["title"]) else slug
    elif _slug_readable(slug) and VERB.search(slug) and not VERB.search(title):
        # "The Grounds, Aldar's Largest Dubai Masterplan" vs slug "aldar-launches-the-grounds-...": take the slug.
        tt, st = _tokens(title), _tokens(slug)
        if tt and len(st) > len(tt) and len(tt & st) / len(tt) >= 0.7:
            title = _recase(slug, title)
    # URL and list-page dates are trusted; lastmod and month-only dates give way to the article's own date.
    final = date if date and (not it["exact"] or not it["date"]) else (it["date"] or date)
    return {**it, "title": title, "date": final}


def _clean_video(title: str, dev: dict) -> str:
    edge = " -\u2013\u2014:,."
    t = EMOJI.sub(" ", title)
    t = re.sub(r"#[\w\u0600-\u06ff]+", " ", t)                  # hashtags, #shorts included
    m = re.search(r"\s+I\s+([^|]{2,40})$", t)                  # "Coming soon. I DAMAC Properties"
    if m and _is_brand_only(m.group(1), dev):
        t = t[:m.start()]
    parts = [p.strip(edge) for p in re.split(r"[|\uff5c]|\s[-\u2013\u2014]\s", t)]
    parts = [p for p in parts if p and not _is_brand_only(p, dev)]
    t = " \u2013 ".join(parts)
    return _tidy(re.sub(r"\s+", " ", t).strip(edge))


def _youtube(dev: dict, now: dt.datetime) -> dict:
    cid = dev.get("youtube_channel_id")
    res = {"ok": None, "error": None, "items": [], "backup": False}
    if not cid:
        return res
    try:
        videos, res["backup"] = youtube_channel(cid, timeout=TIMEOUT)
        res["ok"] = True
    except Exception as e:  # noqa: BLE001
        res["ok"], res["error"] = False, "youtube: " + _err(e)
        return res
    cutoff = now - dt.timedelta(days=VIDEO_DAYS)
    for r in videos:
        if not r["date"] or r["date"] < cutoff:
            continue
        t = _clean_video(r["title"], dev)
        if len(t) < 12 or len(t.split()) < 3 or GENERIC.match(t) or _ascii_share(t) < 0.6:
            continue
        # Only videos that read like news, and that pass the developer's own filters.
        if not (LAUNCH_VIDEO.search(t) or NEWSY.search(t)) or GUIDE.search(t) or not _relevant(t, "", dev):
            continue
        res["items"].append({"url": r["link"], "title": t, "date": r["date"], "via": "youtube", "summary": r["summary"]})
    return res


def _gnews(dev: dict, now: dt.datetime) -> dict:
    res = {"ok": None, "error": None, "items": []}
    if not dev["query"]:
        return res
    try:
        _, _, text = fetch(google_news(NEWS_QUERY.format(q=dev["query"], d=NEWS_DAYS)), timeout=TIMEOUT)
        res["ok"] = True
    except Exception as e:  # noqa: BLE001
        res["ok"], res["error"] = False, "google_news: " + _err(e)
        return res
    cutoff = now - dt.timedelta(days=NEWS_DAYS)
    for r in parse_feed(text):
        source = r["source"] or ""
        t = _tidy(strip_source_suffix(r["title"], source))
        if source.startswith("http"):           # some publishers come through as a bare URL
            source = urllib.parse.urlparse(source).netloc.removeprefix("www.")
        if not r["date"] or r["date"] < cutoff or not dev["alias"].search(t):
            continue
        if dev["exclude"] and dev["exclude"].search(t):
            continue
        if (dev["need"] and not dev["need"].search(t)) or MARKET_NOISE.search(t):
            continue
        res["items"].append({"url": r["link"], "title": t, "date": r["date"],
                             "via": "google_news:" + (source or "unknown")})
    return res


def _gnews_all(devs: list[dict], now: dt.datetime) -> dict[str, dict]:
    out = {}
    for i, d in enumerate(devs):
        if i:
            time.sleep(0.7)
        out[d["name"]] = _gnews(d, now)
    return out


# ---------------------------------------------------------------- selection

def _tokens(text: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9]+", " ", text.lower()).split() if len(w) > 2 and w not in STOP}


def _dup(a: set[str], b: set[str], same_dev: bool = False) -> bool:
    """~0.7 token overlap; 0.5 (with 4+ shared words) for two headlines about the same developer."""
    if not a or not b:
        return False
    small, shared = min(len(a), len(b)), len(a & b)
    return small >= 3 and (shared / small >= 0.7 or (same_dev and shared >= 4 and shared / small >= 0.5))


def _dedupe(items: list[dict], devs: dict[str, dict]) -> list[dict]:
    """Across channels and developers. Official site first, then Google News, then YouTube."""
    prio = {"site": 0, "google_news": 1, "youtube": 2}
    items = sorted(items, key=lambda it: (prio[it["via"].split(":")[0]], -it["_ts"]))
    kept: list[dict] = []
    for it in items:
        toks = _tokens(it["text"])
        clash = next((k for k in kept if norm_title(k["text"]) == norm_title(it["text"])
                      or _dup(k["_tok"], toks, k["source"] == it["source"])), None)
        if clash is None:
            it["_tok"] = toks
            kept.append(it)
        elif clash["source"] != it["source"]:
            # Same story from two developers (e.g. Nakheel and Dubai Holding): keep the one the headline names.
            named_new = devs[it["source"]]["alias"].search(it["text"])
            named_old = devs[clash["source"]]["alias"].search(clash["text"])
            if named_new and not named_old and prio[it["via"].split(":")[0]] <= prio[clash["via"].split(":")[0]]:
                it["_tok"] = toks
                kept[kept.index(clash)] = it
    return kept


def _no_repeats(items: list[dict]) -> list[dict]:
    """Newest first, but never the same developer twice in a row (when the mix allows it)."""
    pool, out = list(items), []
    while pool:
        last = out[-1]["tag"] if out else None
        top, n = Counter(it["tag"] for it in pool).most_common(1)[0]
        if top != last and n > len(pool) // 2:
            pick = next(it for it in pool if it["tag"] == top)     # place it now or a repeat becomes forced
        else:
            pick = next((it for it in pool if it["tag"] != last), pool[0])
        pool.remove(pick)
        out.append(pick)
    return out


# ---------------------------------------------------------------- main

def collect() -> dict:
    now = now_dubai()
    devs = _load()
    by_name = {d["name"]: d for d in devs}
    site: dict[str, dict] = {}
    tube: dict[str, dict] = {}
    news: dict[str, dict] = {}

    with cf.ThreadPoolExecutor(WORKERS) as ex:
        futs = {}
        for d in devs:
            futs[ex.submit(_site, d, now)] = ("site", d["name"])
            futs[ex.submit(_youtube, d, now)] = ("yt", d["name"])
        # Google News queries run one after another in a single worker, to stay polite (it rate-limits bursts).
        futs[ex.submit(_gnews_all, [d for d in devs if d["query"]], now)] = ("gn", "*")
        for f in cf.as_completed(futs):
            kind, name = futs[f]
            try:
                r = f.result()
            except Exception as e:  # noqa: BLE001
                r = {"ok": False, "error": f"{kind}: {_err(e)}", "items": [], "detail": []}
            if kind == "gn":       # one result per developer, or one error for the whole task
                news.update({d["name"]: r for d in devs if d["query"]} if "ok" in r else r)
            else:
                {"site": site, "yt": tube}[kind][name] = r

        # Article pages: titles and real publish dates for the newest few per developer.
        dfuts = {ex.submit(_detail, it, by_name[name]): name
                 for name, r in site.items() for it in r.get("detail", [])}
        for f in cf.as_completed(dfuts):
            name = dfuts[f]
            try:
                it = f.result()
            except Exception:  # noqa: BLE001
                it = None
            if it:
                site[name]["items"].append(it)

    cutoff = now - dt.timedelta(days=SITE_DAYS)
    pool: list[dict] = []
    for d in devs:
        name = d["name"]
        for it in site.get(name, {}).get("items", []):
            text = _tidy(it["title"])
            if not it["date"] or not cutoff <= it["date"] <= now + dt.timedelta(days=2) or len(text) < 12:
                continue
            if GUIDE.search(text) or not _relevant(text, it["url"], d):
                continue
            pool.append({"tag": d["tag"], "text": text, "source": name, "dev": name, "via": "site", "url": it["url"],
                         "date": iso(it["date"]), "kind": kind_of(text), "_ts": it["date"].timestamp()})
        for it in tube.get(name, {}).get("items", []) + news.get(name, {}).get("items", []):
            pool.append({"tag": d["tag"], "text": it["title"], "source": name, "dev": name, "via": it["via"], "url": it["url"],
                         "summary": it.get("summary") or "", "date": iso(it["date"]), "kind": kind_of(it["title"]), "_ts": it["date"].timestamp()})

    kept = _dedupe(pool, by_name)
    # Per developer: launches first, then newest; at most PER_DEV items, and at most one video.
    per: dict[str, list[dict]] = {}
    for it in sorted(kept, key=lambda x: (x["kind"] != "launch", -x["_ts"])):
        lst = per.setdefault(it["source"], [])
        if len(lst) < PER_DEV and not (it["via"] == "youtube" and any(x["via"] == "youtube" for x in lst)):
            lst.append(it)
    # Fill TOTAL round by round (every developer's best item before anyone's second), newest first per round.
    chosen: list[dict] = []
    for rnd in range(PER_DEV):
        layer = sorted((lst[rnd] for lst in per.values() if len(lst) > rnd), key=lambda x: -x["_ts"])
        chosen += layer[:TOTAL - len(chosen)]
    chosen.sort(key=lambda x: -x["_ts"])
    final = _no_repeats(chosen)
    for it in final:
        it.pop("_ts", None)
        it.pop("_tok", None)

    counts: dict[str, int] = {}
    for it in final:
        counts[it["source"]] = counts.get(it["source"], 0) + 1
    sources = []
    for d in devs:
        name = d["name"]
        s, y, g = site.get(name, {}), tube.get(name, {}), news.get(name, {})
        errors = [e for e in (s.get("error"), y.get("error"), g.get("error")) if e]
        sources.append({"name": name, "site_ok": s.get("ok"), "youtube_ok": y.get("ok"), "youtube_backup": bool(y.get("backup")),
                        "items": counts.get(name, 0), "error": "; ".join(errors) or None})
    return {"items": final, "sources": sources, "generated_at": iso(now)}


if __name__ == "__main__":
    import json
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(collect(), ensure_ascii=False, indent=1))
