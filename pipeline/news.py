"""LATEST headline ticker: Dubai property, projects, economy and region headlines.

Feeds are listed in config/feeds.json (direct RSS, Google News RSS searches and
Bing News RSS searches). All feeds are fetched in parallel; a failing feed is
reported in `sources` and never stops the run.

A headline is kept only when it is relevant to a property office, contains
nothing from the exclude list (sport, celebrity, crime, casualties, adverts,
lifestyle, listicles...) and is recent enough for its feed and topic.
Near-identical headlines are merged, then topics are interleaved, newest first.

Only the headline, publisher, link and date are kept. Never article body text.

Run:  python -I news.py [--debug]   (--debug adds every dropped headline and why)
"""
from __future__ import annotations

import re
import threading
import time
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from common import (CONFIG, bing_news, clean, fetch, google_news, iso, load_json, norm_title,
                    now_dubai, parse_feed, strip_source_suffix)

FEEDS_FILE = CONFIG / "feeds.json"

# Ticker mix. Each round takes up to WEIGHTS[topic] items per topic, in ROUND_ORDER; the
# round is then sorted newest first. TOPIC_CAP caps a topic over the whole ticker.
ROUND_ORDER = ("property", "projects", "economy", "region", "oil", "shipping", "rates", "travel")
WEIGHTS = {"property": 2, "projects": 2, "economy": 1, "region": 1, "oil": 1, "shipping": 1, "rates": 1, "travel": 1}
TOPIC_CAP = {"property": 12, "projects": 10, "economy": 7, "region": 5, "oil": 4, "shipping": 4, "rates": 2, "travel": 4}
# Order used to work out the topic of a headline from its words: (keyword set, topic).
CLASSIFY_ORDER = (("build", "projects"), ("property", "property"), ("rates", "rates"), ("shipping", "shipping"),
                  ("oil", "oil"), ("projects", "projects"), ("geo", "region"), ("travel", "travel"),
                  ("economy", "economy"))
# Feeds set their own max_age_hours (72 h news, 14 days projects press). Rate decisions and
# the monthly UAE fuel-price announcement stay on the wall for up to 35 days.
MONTHLY_MAX_AGE_H = 35 * 24
GENERAL_MAX_AGE_H = 72
MIN_LEN, MAX_LEN = 22, 200


def _rx(ci: str, cs: str = "") -> list[re.Pattern]:
    """Whole-word patterns: `ci` is case-insensitive, `cs` (acronyms) case-sensitive."""
    out = [re.compile(r"\b(?:%s)\b" % ci, re.I)] if ci else []
    if cs:
        out.append(re.compile(r"\b(?:%s)\b" % cs))
    return out


KEYWORDS: dict[str, list[re.Pattern]] = {
    "houses": _rx(r"knight frank|savills|cbre|jll|valustrat|property monitor|cushman (?:&|and) wakefield"),      # research firms buyers read
    "property": _rx(
        r"propert(?:y|ies)|real[- ]estate|realty|off[- ]?plan|rents?|rental?s?|renting|tenants?|tenancy|landlords?|"
        r"mortgages?|home ?buyers?|homeowners?|homes|housing|house prices|home prices|apartments?|flats|villas?|"
        r"townhouses?|penthouses?|mansions?|freehold|leasehold|developers?|brokers?|brokerages?|residential|"
        r"residences|branded residences?|service charges?|land plots?|plots of land|land sales?|land subdivision|"
        r"land use|land registry|sq ?ft|square feet|per square foot|transactions|office space|office market|"
        r"office rents?|commercial space|warehouses?|logistics space|occupancy|rental yields?|yields|"
        r"emaar|damac|nakheel|sobha|aldar|meraas|azizi|binghatti|danube properties|ellington|omniyat|"
        r"select group|imtiaz|samana|arada|majid al futtaim|dubai holding|wasl|deyaar|union properties|"
        r"dubai properties|eagle hills|modon|bloom holding|reportage|palm jumeirah|palm jebel ali|dubai hills|"
        r"dubai marina|downtown dubai|business bay|jumeirah village|jvc|creek harbour|dubai south|land department|"
        r"ejari|property finder|bayut|savills|knight frank|cbre|jll|cavendish maxwell|valustrat",
        r"DLD|RERA|ADREC"),
    "projects": _rx(
        r"construction|contracts?|contractors?|tenders?|tendering|tendered|awarded|contract awards?|"
        r"infrastructure|metro|etihad rail|hafeet rail|railways?|rail|high-speed rail|blue line|gold line|"
        r"route 2020|tram|highways?|road projects?|road network|bridges?|tunnels?|interchange|masterplans?|"
        r"master[- ]plan|projects?|megaprojects?|giga-?projects?|mega-project|towers?|skyscrapers?|"
        r"groundbreaking|ground-breaking|foundation stone|handover|desalination|solar|power plant|"
        r"data cent(?:re|er)s?|al maktoum international|design-and-build|drainage|expansion|prequalif\w*|"
        r"pre-qualif\w*|bids?|bidders?|bidding|treatment plant|sewage|wastewater|substations?|pipelines?",
        r"RTA|DEWA|EPC|PPP"),
    # Construction words that make a headline a projects story even when it names a developer.
    "build": _rx(r"construction|contractors?|tenders?|tendered|tendering|awarded|prequalif\w*|main works|"
                 r"enabling works|design-and-build|(?:awards?|wins?|won|secures?|signs?)\b.{0,60}\bcontracts?",
                 r"EPC"),
    # Oil and shipping news that matters on its own, without a Gulf place name.
    "oil_macro": _rx(r"brent|crude|opec\+?|oil prices?|oil markets?|oil output|oil supply|oil exports?|"
                     r"barrels? a day|bpd|wti", r"OPEC|WTI"),
    "ship_macro": _rx(r"hormuz|red sea|suez|bab[- ]el[- ]mandeb|houthis?|tankers?|shipping lanes?|"
                      r"shipping routes?|war risk"),
    "rates": _rx(
        r"interest rates?|rate cuts?|rate hikes?|rate decision|rates? (?:cut|hike|hold|unchanged|steady)|"
        r"holds rates|cuts rates|raises rates|central bank|federal reserve|monetary policy|base rate|eibor|sofr|"
        r"powell|basis points?|bps|borrowing costs?|benchmark rate|overnight deposit",
        r"Fed|CBUAE|FOMC"),
    # US rates move the dirham peg, so Fed news is relevant without a Gulf place name.
    "fed": _rx(r"federal reserve|powell|fed rate|fed's|fed chair|fomc|us interest rates?", r"Fed|FOMC"),
    "oil": _rx(
        r"oil|crude|brent|wti|opec\+?|barrels?|petrol|diesel|gasoline|fuel|fuels|lng|natural gas|"
        r"gas prices|refiner(?:y|ies)|energy prices|oil prices|oilfields?|upstream|downstream",
        r"OPEC|WTI|LNG"),
    "fuel": _rx(
        r"fuel prices?|petrol prices?|diesel prices?|petrol|diesel|super 98|special 95|e-plus|fuel price committee|"
        r"fuel rates?|petrol rates?|price per litre|per litre"),
    "shipping": _rx(
        r"hormuz|shipping|ships?|tankers?|vessels?|freight|containers?|container ships?|maritime|seaborne|"
        r"red sea|suez|bab[- ]el[- ]mandeb|houthis?|ports?|jebel ali port|khalifa port|dp world|ad ports|"
        r"navy|naval|naval mines?|strait|shipowners?|war risk|marine traffic|chokepoint"),
    "travel": _rx(
        r"airports?|dxb|dwc|flights?|flying|airlines?|airways|aviation|passengers?|passenger traffic|flydubai|"
        r"emirates airline|emirates group|etihad airways|air arabia|tourism|tourists?|visitors?|hotels?|"
        r"hospitality|visas?|golden visa|residency|residence permits?|entry permits?|immigration|travel|"
        r"travellers?|travelers?|gdrfa|icp|overstay|work permits?|sponsorship|expats?|terminal",
        r"DXB|DWC|ICP|GDRFA"),
    "visa": _rx(
        r"visas?|golden visa|green visa|residency|residence permits?|entry permits?|immigration|overstay|"
        r"work permits?|sponsorship|passport|e-visa|visa-free|visa on arrival|gdrfa|icp",
        r"ICP|GDRFA"),
    "economy": _rx(
        r"econom(?:y|ic|ies|ists?)|gdp|inflation|growth|investments?|investors?|invest|fdi|ipos?|listings?|lists|"
        r"dfm|adx|stocks?|shares|equities|bourse|index|indices|markets?|banks?|banking|lenders?|loans?|credit|"
        r"trade|exports?|imports?|non-oil|pmi|budget|tax(?:es)?|vat|corporate tax|funds?|sovereign|wealth fund|"
        r"mubadala|adia|adq|icd|bonds?|sukuk|earnings|profits?|revenues?|dividends?|mergers?|acquisitions?|"
        r"acquires|stake|deals?|billion|bn|dirhams?|aed|valuation|startups?|fintech|business|businesses|"
        r"companies|company|firms?|jobs|employment|salaries|wages|population|consumer|retail|spending|"
        r"cost of living|prices|record|forecast|outlook|ratings?|moody's|fitch|imf|world bank|rights issue|"
        r"financing|funding|capital|customers|licen[cs]e|free zones?|insurance|pension|workforce|supply chain",
        r"GDP|IPO|IPOs|DFM|ADX|FDI|PMI|VAT|ADQ|ADIA|ICD|CPI|IMF"),
    "region": _rx(
        r"iran(?:ian)?|saudi|qatar(?:i)?|oman(?:i)?|kuwait(?:i)?|bahrain(?:i)?|israel(?:i)?|lebanon|syria|"
        r"iraq|yemen|egypt|turkey|türkiye|jordan|ceasefire|sanctions|nuclear|diplomacy|diplomatic|summit|"
        r"talks|mediation|minister|ministry|president|sheikh|crown prince|emir|king|government|cabinet|federal|"
        r"law|laws|decree|rules|regulat\w*|framework|policy|strategy|announces|launches|unveils|approves|"
        r"plans?|war|strikes?|missiles?|drone attacks?|drone strikes?|security|hostilities|conflict|tensions",
        r"GCC|MBZ|MBR"),
    # Geopolitics: decides the region topic before travel or economy.
    "geo": _rx(r"iran(?:ian)?|israel(?:i)?|gaza|lebanon|syria|yemen|houthis?|war|wars|strikes?|missiles?|"
               r"drone attacks?|drone strikes?|ceasefire|sanctions|mediation|troops|military|nuclear|blockade|"
               r"hostilities|conflict|tensions|diplomacy|diplomatic|summit|security council|truce"),
    # Gulf place names and household-name Gulf companies: they make a headline local.
    "gulf": _rx(
        r"dubai|abu dhabi|sharjah|ajman|ras al[- ]khaimah|fujairah|umm al[- ]quwain|emirat(?:i|is|es)|"
        r"gulf|saudis?|riyadh|jeddah|neom|qatar(?:i|is)?|doha|oman(?:i|is)?|muscat|kuwait(?:i|is)?|"
        r"bahrain(?:i|is)?|iran(?:ian|ians)?|tehran|hormuz|houthis?|red sea|"
        r"middle east|arab|al maryah|saadiyat|yas island|al reem|jumeirah|deira|al zorah|al marjan|"
        r"aed ?\d[\w.,]*|dhs? ?\d[\w.,]*|dirhams?|"
        r"expo city|dubai creek|khor fakkan|hatta|emirates nbd|mashreq|first abu dhabi bank|emaar|damac|nakheel|"
        r"aldar|sobha|mubadala|etisalat|dp world|ad ports|aramco|wio|tabby|careem|flydubai|etihad|khazna|"
        r"g42|masdar|taqa|dewa|mbr|mbz",
        r"UAE|GCC|KSA|MENA|RAK|DIFC|ADGM|DMCC|ADIB|ADCB|FAB|ENBD|DIB|ADNOC|ADQ|ADIA|ICD|PIF|DFM|ADX|RTA|DEWA|"
        r"CBUAE|DLD|RERA"),
}
# Places outside the Gulf: a local-scope feed needs a Gulf name too when one of these appears.
FOREIGN = _rx(
    r"india|indian|china|chinese|pakistan\w*|bangladesh\w*|sri lanka\w*|egypt\w*|nigeria\w*|kenya\w*|"
    r"ghana\w*|ethiopia\w*|eswatini|uganda\w*|tanzania\w*|south africa\w*|africa\w*|morocc\w*|britain|"
    r"british|london|europe\w*|german\w*|france|french|spain|italy|portugal|greece|cyprus|united states|"
    r"america\w*|canada|canadian|australia\w*|japan\w*|korea\w*|singapore\w*|hong kong|turkey|turkish|"
    r"russia\w*|ukrain\w*|brazil\w*|mexic\w*|vietnam\w*|indonesia\w*|malaysia\w*|thailand|philippine\w*",
    r"US|U\.S\.|UK|EU")
SECTOR = ("property", "projects", "rates", "oil", "shipping")
SOFT = ("travel", "economy", "region")
LAUNCH = re.compile(r"\blaunch(?:es|ed|ing)?\b", re.I)

# Never on screen: sport, entertainment, crime, casualties, accidents, adverts, lifestyle, listicles, PR fluff.
EXCLUDE = [re.compile(p, re.I) for p in (
    r"\b(?:football|soccer|cricket|f1|formula (?:one|1|e)|grand prix|tennis|rugby|basketball|nba|nfl|ufc|mma|"
    r"boxing|boxer|wrestl\w*|olympics?|paralympics?|asian cup|world cup|gulf cup|premier league|champions league|"
    r"la liga|serie a|ipl|t20|odi|test match|tournament|championships?|league|striker|midfielder|goalkeeper|"
    r"coach|squad|fixtures?|kick-off|transfer window|fifa|uefa|afc|ronaldo|messi|al nassr|al hilal|cycling|"
    r"cyclists?|uae tour|marathon|jockey|horse racing|racecourse|dubai world cup|golf tournament|pga|"
    r"dp world tour|ryder cup|liv golf|esports|athletics|medals?|sevens)\b",
    r"\b(?:celebrit(?:y|ies)|actor|actress|singer|rapper|film|films|movie|movies|cinema|box office|bollywood|"
    r"hollywood|netflix|avengers|marvel|concert|album|music|song|songs|festival|grammys?|oscars?|emmys?|"
    r"kardashian|influencers?|red carpet|fashion week|beauty|makeup|skincare|wedding|divorce|affairs? with|"
    r"miss universe|reality show|tv show|episode|trailer|k-pop|bts|taylor swift|beyoncé|beyonce|"
    r"shah rukh|salman khan|royal family|birthday|drone show|fireworks)\b",
    r"\b(?:murder\w*|kill|kills|killed|killing|killer|dead|death|deaths|death toll|die|dies|died|dying|"
    r"stab|stabs|stabbed|stabbing|shot dead|shootings?|gunfire|gun attack|gunman|gunmen|rape|raped|rapist|assault\w*|robbery|robbed|"
    r"theft|thefts|thief|thieves|stolen|smuggl\w*|drugs?|narcotics|arrest\w*|detain\w*|jail\w*|prison\w*|"
    r"sentenced|sentence|convicted|court|courts|lawsuit|sues|sued|police|fraud\w*|scam\w*|con man|"
    r"terroris\w*|terror attack|extremis\w*|kidnap\w*|abduct\w*|hostages?|accident\w*|collision|"
    r"crash(?:es|ed)? (?:kills|in|on|at)|(?:car|plane|road|helicopter|bus|jet|boeing) crash|drown\w*|"
    r"suicide|abuse\w*|harass\w*|victims?|blackmail|brib\w*|executed|executions?|death penalty|beheaded|"
    r"massacre|genocide|injured|wounded|casualt\w*|bodies|funeral|blaze|fire breaks out|bombing|"
    r"suicide bomber|riot\w*|on trial|stands? trial|trial (?:of|over|for)|deport\w*|absconding|fugitive|"
    r"extradit\w*|anthrax|trapped|criminal|denied boarding|university|students?|schools?)\b",
    r"\b(?:horoscopes?|zodiac|astrology|recipes?|cooking|restaurants?|brunch|cafe|dining|foodies?|"
    r"lottery|raffle|big ticket|mahzooz|emirates draw|jackpot|prize draw|giveaway|wins dh|discount codes?|"
    r"huge discounts?|massive discounts?|big discounts?|discount offers?|promo codes?|coupons?|black friday|"
    r"white friday|cyber monday|singles day|shopping festival|best deals|deals of the|on sale|flash sale|"
    r"mega sale|free shipping|clearance sale|free membership|"
    r"how to|how-to|things to do|best places|where to|what's on|weekend guide|quiz|puzzle|crossword|wordle|"
    r"prayer times|weather|fog|rain alert|rain forecast|temperatures|obituary|passes away|in pictures|photos|"
    r"gallery|watch:|video:|podcast|newsletter|opinion|op-ed|editorial|letters to|review:|live:|live updates|"
    r"live blog|breakingviews|commentary|profile and biography|latest updates|latest news|stock price &|"
    r"stories in|trusted source|"
    r"sex|sexual|porn\w*|nude|dating|pets?|cats?|dogs?|zoo|selfie|viral|tiktok|instagram|"
    r"gulf of mexico|gulf of america|gulf coast|gulf of alaska|gulf war syndrome|"
    r"outbreak|vaccines?|virus|cancer|measles|diet|weight loss|fitness|yoga|skin|hair|hair-loss|perfume|"
    r"watches|jewellery|jewelry|supercars?|luxury cars?|car review|test drive|smartphones?|iphone|samsung galaxy|"
    r"gamers?|video games?|playstation|xbox|crypto|cryptocurrenc\w*|bitcoin|memecoin|nft|ramadan|eid|"
    r"speed limits?|speed buffer|parking fines?|traffic fines?|salik|number plates?|licen[cs]e plates?|"
    r"explains?|explained|need to know|should know|know your rights|everything you|forefront|to explore|"
    r"thought leadership|webinar|white ?paper|agentic|"
    r"market size, share|market report|forecast to 20\d\d|cagr)\b",
    # Award and recognition puff pieces ("X wins Best Y award", "Awards 2026").
    r"\b(?:wins|won|bags|scoops|receives|earns|clinches|named|honou?red|recogni[sz]ed)\b.{0,90}\b(?:awards?|"
    r"accolades?|honou?rs?|prizes?|recognition|certification|best (?:workplace|employer)|great place to work)\b|"
    r"\bawards? 20\d\d\b|\baward (?:ceremony|night|gala)\b|\bstar award\b",
    r"%\s*off\b|\bper ?cent off\b|\btop\s+\d+\b|^\s*\d+\s+(?:best|things|ways|places|reasons|tips|signs|"
    r"mistakes|habits|facts|of the)\b|\bbest\s+\d+\b|^\s*(?:watch|video|live|opinion|photos|quiz)\b|"
    r"\|\s*stock price\b|\blive\s*$|\blive (?:coverage|tracker|news)\b",
)]

STOP = {"the", "a", "an", "of", "to", "in", "on", "for", "and", "or", "as", "at", "by", "with", "from", "is",
        "are", "be", "its", "it", "after", "over", "into", "amid", "says", "said", "say", "will", "new", "than",
        "this", "that", "up", "down", "more", "has", "have", "his", "her", "their", "s", "how", "why", "what"}


def _has(name: str, text: str) -> bool:
    return any(p.search(text) for p in KEYWORDS[name])


def _excluded(text: str) -> str | None:
    for p in EXCLUDE:
        m = p.search(text)
        if m:
            return m.group(0).strip()
    return None


def load_config() -> dict:
    return load_json(FEEDS_FILE, {"feeds": [], "publishers": {}, "blocked_publishers": [], "limits": {}})


def feed_url(feed: dict) -> str:
    if feed["type"] == "google":
        return google_news(feed["query"])
    if feed["type"] == "bing":
        return bing_news(feed["query"])
    return feed["url"]


# Google News answers slowly when hit by many requests at once: at most 6 in flight.
_HOST_SLOTS = {"google": threading.BoundedSemaphore(6), "bing": threading.BoundedSemaphore(2)}


def _get(url: str, timeout: float) -> str:
    """Fetch a feed; retry once on a rate limit, a server hiccup or a timeout."""
    for attempt in (1, 2):
        try:
            _status, _final, text = fetch(url, timeout=timeout,
                                          accept="application/rss+xml, application/xml, text/xml, */*")
            return text
        except urllib.error.HTTPError as e:
            if attempt == 1 and e.code in (429, 500, 502, 503, 504):
                time.sleep(1.5)
                continue
            raise
        except (TimeoutError, urllib.error.URLError) as e:
            if attempt == 1 and "timed out" in str(e):
                time.sleep(0.5)
                continue
            raise
    raise RuntimeError("unreachable")


def fetch_feed(feed: dict, timeout: float) -> tuple[dict, list[dict], str | None]:
    """Return (feed, items, error). Never raises."""
    slot = _HOST_SLOTS.get(feed["type"])
    try:
        if slot:
            with slot:
                text = _get(feed_url(feed), timeout)
        else:
            text = _get(feed_url(feed), timeout)
        items = parse_feed(text)
        head = text[:3000].lower()
        if not items and "<rss" not in head and "<feed" not in head:
            return feed, [], "not a feed (%d bytes)" % len(text)
        return feed, items, None
    except urllib.error.HTTPError as e:
        return feed, [], "HTTP %s" % e.code
    except Exception as e:  # network, TLS, timeout, parse
        return feed, [], ("%s: %s" % (type(e).__name__, e))[:160]


# ---------------------------------------------------------------- headline clean-up

def real_link(link: str) -> str:
    """Bing wraps article links in a click tracker; return the article URL."""
    if "bing.com/news/apiclick" in link:
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(link).query)
        if q.get("url"):
            return q["url"][0]
    return link


def _key(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower().removeprefix("www."))


def known_publisher(source: str, publishers: dict) -> str | None:
    key = _key(source)
    for k in (key, key.removesuffix(".com"), key.removesuffix(".ae"), key.removeprefix("the ")):
        if k in publishers:
            return publishers[k]
    return None


def publisher_tag(source: str, publishers: dict) -> str:
    """Short upper-case on-screen tag for a publisher name."""
    tag = known_publisher(source, publishers)
    if tag:
        return tag
    tag = re.sub(r"\.(com|net|org|ae|co\.uk|co|io|news)$", "", source.strip(), flags=re.I).upper()
    if len(tag) > 22:
        out = ""
        for w in tag.split():
            if len(out) + len(w) + 1 > 22:
                break
            out = (out + " " + w).strip()
        tag = out or tag[:22]
    return tag


def clean_headline(title: str, source: str, publishers: dict) -> str:
    """Headline verbatim, minus HTML entities, ' - Publisher' and trailing ' | Site'."""
    text = clean(title).replace("’", "'").replace("‘", "'").replace(" ", " ")
    if source:
        text = strip_source_suffix(text, source)
    names = set(publishers) | ({_key(source)} if source else set())
    for _ in range(2):
        m = re.match(r"^(.*\S)\s+([-|–—])\s+([^-|–—]{2,45})$", text)
        if not m:
            break
        tail = _key(m.group(3))
        if tail in names or tail.removeprefix("the ") in names or (m.group(2) == "|" and len(tail.split()) <= 4):
            text = m.group(1).strip()
        else:
            break
    return re.sub(r"\s+", " ", text).strip(" -|")


def tokens(text: str) -> set[str]:
    return {w for w in re.sub(r"[^a-z0-9]+", " ", text.lower()).split() if w not in STOP and len(w) > 1}


def is_dup(a: dict, b: dict) -> bool:
    if a["_norm"] == b["_norm"]:
        return True
    ta, tb = a["_tok"], b["_tok"]
    small = min(len(ta), len(tb))
    return small >= 4 and len(ta & tb) / small >= 0.7


def classify(text: str, fallback: str) -> str:
    for name, topic in CLASSIFY_ORDER:
        if _has(name, text):
            return topic
    return fallback


def relevant(text: str, feed: dict) -> str | None:
    """None if the headline belongs on the wall, else the reason it does not.

    scope "local" (feed is mostly Gulf, e.g. MEED, ME construction press, Zawya UAE search): sector words
        alone count, unless the headline names a place outside the Gulf and no Gulf place.
    must [sets]: topic searches; the headline must match one of the sets (plus the Gulf if gulf: true).
    strict: needs a Gulf place name plus a business word, or oil-market/Gulf-shipping words.
    default: as strict, and US Fed news also counts (the dirham is pegged to the dollar).
    """
    gulf = _has("gulf", text)
    business = any(_has(t, text) for t in SECTOR + SOFT) or bool(LAUNCH.search(text))
    musts = feed.get("must") or []
    if musts:
        if not any(_has(m, text) for m in musts):
            return "off-topic for %s" % "/".join(musts)
        if feed.get("gulf") and not gulf:
            return "no Gulf place name"
        return None
    if feed.get("scope") == "local":
        if gulf and business:
            return None
        if any(_has(t, text) for t in SECTOR):
            return "foreign, no Gulf name" if any(p.search(text) for p in FOREIGN) else None
        return "not business"
    if gulf and business:
        return None
    if _has("oil_macro", text) or _has("ship_macro", text):
        return None
    if feed.get("strict"):
        return "strict: no Gulf business angle"
    if _has("fed", text):
        return None
    return "not relevant here"


# ---------------------------------------------------------------- main

def collect(debug: bool = False) -> dict:
    cfg = load_config()
    limits = cfg.get("limits", {})
    total = int(limits.get("total", 40))
    per_pub = int(limits.get("per_publisher", 6))
    workers = int(limits.get("workers", 12))
    timeout = float(limits.get("timeout", 12))
    publishers = {_key(k): v for k, v in cfg.get("publishers", {}).items()}
    blocked = {_key(b) for b in cfg.get("blocked_publishers", [])}
    feeds = cfg.get("feeds", [])
    now = now_dubai()

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(feeds) or 1))) as pool:
        results = list(pool.map(lambda f: fetch_feed(f, timeout), feeds))

    sources: dict[str, dict] = {}
    candidates: list[dict] = []
    dropped: list[dict] = []
    for feed, raw, error in results:
        sources[feed["id"]] = {"name": feed.get("name", feed["id"]), "ok": error is None,
                               "items": len(raw), "kept": 0, "error": error}
        last_date = None
        max_age = float(feed.get("max_age_hours", GENERAL_MAX_AGE_H))
        for pos, rec in enumerate(raw):
            item_source = re.sub(r"\s+(?:on|via)\s+(?:MSN|Yahoo)\b.*$", "", rec.get("source") or "", flags=re.I)
            text = clean_headline(rec.get("title", ""), item_source, publishers)
            date = rec.get("date")

            def drop(reason: str) -> None:
                if debug:
                    dropped.append({"feed": feed["id"], "text": text, "source": item_source,
                                    "reason": reason, "date": iso(date)})

            if feed["type"] != "rss":
                if _key(item_source) in blocked:
                    drop("blocked publisher")
                    continue
                if feed.get("trusted_only") and not known_publisher(item_source, publishers):
                    drop("unlisted publisher")
                    continue
            if not (MIN_LEN <= len(text) <= MAX_LEN):
                drop("length")
                continue
            bad = _excluded(text)
            if bad:
                drop("exclude: %s" % bad)
                continue
            why = relevant(text, feed)
            if why:
                drop(why)
                continue
            if date is None:
                if feed["type"] == "rss" and feed.get("ordered") and last_date is not None:
                    date = last_date
                else:
                    drop("no date")
                    continue
            date = min(date.astimezone(now.tzinfo), now)
            last_date = date

            topic = feed["topic"] if feed.get("fixed") else classify(text, feed["topic"])
            limit = max_age
            if topic == "rates" or _has("fuel", text):  # monthly events
                limit = max(limit, MONTHLY_MAX_AGE_H)
            age_h = (now - date).total_seconds() / 3600
            if age_h > limit:
                drop("old (%.0f h)" % age_h)
                continue

            if feed.get("tag"):
                tag, source = feed["tag"], (item_source or feed.get("name", feed["tag"]))
            else:
                tag, source = publisher_tag(item_source or "News", publishers), item_source or "News"
            if feed["type"] == "rss":
                source = feed.get("publisher") or feed.get("name", tag)
            candidates.append({
                "tag": tag, "text": text, "source": source, "url": real_link(rec.get("link") or ""),
                "date": date, "topic": topic,
                "summary": rec.get("summary") or "", "_feed": feed["id"], "_prio": int(feed.get("priority", 3)), "_pos": pos,
                "_stale": age_h / max(limit, 1.0),  # 0 = just out, 1 = about to expire
                "_norm": norm_title(text), "_tok": tokens(text),
            })

    # Dedupe: preferred feeds first, then newest.
    candidates.sort(key=lambda c: (c["_prio"], -c["date"].timestamp(), c["_pos"]))
    unique: list[dict] = []
    per_feed: dict[str, int] = {}
    caps = {f["id"]: int(f["max_keep"]) for f in feeds if f.get("max_keep")}
    for c in candidates:
        twin = next((u for u in unique if is_dup(u, c)), None)
        if twin is not None:
            if debug:
                dropped.append({"feed": c["_feed"], "text": c["text"], "source": c["source"],
                                "reason": "dup of %s: %s" % (twin["_feed"], twin["text"]), "date": iso(c["date"])})
            continue
        if per_feed.get(c["_feed"], 0) >= caps.get(c["_feed"], 10**6):
            if debug:
                dropped.append({"feed": c["_feed"], "text": c["text"], "source": c["source"],
                                "reason": "feed cap", "date": iso(c["date"])})
            continue
        per_feed[c["_feed"]] = per_feed.get(c["_feed"], 0) + 1
        unique.append(c)

    # Interleave topics. Within a topic, freshest relative to its own time window first
    # (so the monthly fuel-price item can compete with hourly oil news); each round newest first.
    # Feeds with min_keep (the monthly fuel price, the latest rate decision) go to the front of their topic.
    pinned_left = {f["id"]: int(f["min_keep"]) for f in feeds if f.get("min_keep")}
    for c in sorted(unique, key=lambda c: -c["date"].timestamp()):
        c["_pin"] = 0
        if pinned_left.get(c["_feed"], 0) > 0:
            c["_pin"], pinned_left[c["_feed"]] = -1, pinned_left[c["_feed"]] - 1
    by_topic: dict[str, list[dict]] = {}
    for c in sorted(unique, key=lambda c: (c["_pin"], c["_stale"], -c["date"].timestamp())):
        by_topic.setdefault(c["topic"], []).append(c)
    order = list(ROUND_ORDER) + [t for t in by_topic if t not in ROUND_ORDER]
    used_topic: dict[str, int] = {}
    used_pub: dict[str, int] = {}
    chosen: list[dict] = []
    while len(chosen) < total and any(by_topic.values()):
        round_items: list[dict] = []
        for topic in order:
            queue = by_topic.get(topic) or []
            take = WEIGHTS.get(topic, 1)
            while take and queue and used_topic.get(topic, 0) < TOPIC_CAP.get(topic, 4):
                c = queue.pop(0)
                if used_pub.get(c["tag"], 0) >= per_pub:
                    continue
                used_pub[c["tag"]] = used_pub.get(c["tag"], 0) + 1
                used_topic[topic] = used_topic.get(topic, 0) + 1
                round_items.append(c)
                take -= 1
            if used_topic.get(topic, 0) >= TOPIC_CAP.get(topic, 4):
                by_topic[topic] = []
        if not round_items:
            break
        round_items.sort(key=lambda c: -c["date"].timestamp())
        chosen.extend(round_items[: total - len(chosen)])

    for c in chosen:
        sources[c["_feed"]]["kept"] += 1
    out = {
        "items": [{"tag": c["tag"], "text": c["text"], "source": c["source"], "url": c["url"],
                   "date": iso(c["date"]), "topic": c["topic"], "summary": c["summary"]} for c in chosen],
        "sources": list(sources.values()),
        "generated_at": iso(now),
    }
    if debug:
        out["dropped"] = dropped
    return out


if __name__ == "__main__":
    import json
    import sys

    print(json.dumps(collect(debug="--debug" in sys.argv), ensure_ascii=False, indent=1))
